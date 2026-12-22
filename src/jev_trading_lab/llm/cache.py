"""Content-addressed replay cache for LLM signal responses (P3-3).

Keys every cached response by the canonical SHA-256 digest of:
``(model, model_version, prompt_hash, input_hash, schema_version)``.

Supports pure in-memory caching as well as optional disk-backed persistence
with atomic temp-file replacement, fsync, strict SHA-256 integrity verification,
and ``O_NOFOLLOW`` symlink rejection. Explicit ``bypass_cache=True`` skips
cache reads so callers (such as G6 stability reruns) invoke transport fresh.

Replay cache hits return the exact raw response without invoking transport,
without billing budget spend, and without incrementing ``trader_llm_calls_total``.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from jev_trading_lab.core.ids import (
    CanonicalValue,
    canonical_hash,
    canonical_json_bytes,
)
from jev_trading_lab.core.time import validate_utc_us
from jev_trading_lab.risk.contracts import MAX_INT64

_SHA256_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{64}\Z")
_ENTRY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "cache_key",
        "cost_micros",
        "input_hash",
        "model",
        "model_version",
        "prompt_hash",
        "raw_output",
        "raw_output_sha256",
        "recorded_ts_us",
        "schema_version",
    }
)


class CacheSecurityError(OSError):
    """Raised fail-closed when a cache path violates symlink or file-type safety."""


class CacheCorruptionError(ValueError):
    """Raised fail-closed when a persisted cache entry fails integrity checks."""


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} must not contain control characters or NUL bytes")
    if value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    if value != value.strip():
        raise ValueError(f"{name} must not have leading or trailing whitespace")
    return value


def _require_sha256(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if _SHA256_RE.fullmatch(value) is None:
        raise ValueError(f"{name} must be a 64-character lowercase hex SHA-256")
    return value


def _require_nonneg_int(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if not 0 <= value <= MAX_INT64:
        raise ValueError(f"{name} must be between 0 and {MAX_INT64}")
    return value


def _require_positive_utc_us(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    validated = validate_utc_us(value)
    if validated <= 0:
        raise ValueError(f"{name} must be > 0")
    return validated


def _reject_json_constant(token: str) -> object:
    raise ValueError(f"non-finite JSON constant is forbidden: {token!r}")


def _reject_duplicate_json_keys(
    pairs: list[tuple[str, object]],
) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


@dataclass(frozen=True, slots=True)
class CacheKeyInputs:
    """Canonical tuple of inputs defining a replay cache identity."""

    model: str
    model_version: str
    prompt_hash: str
    input_hash: str
    schema_version: str

    def __post_init__(self) -> None:
        _require_nonempty_str(self.model, name="model")
        _require_nonempty_str(self.model_version, name="model_version")
        _require_nonempty_str(self.prompt_hash, name="prompt_hash")
        _require_nonempty_str(self.input_hash, name="input_hash")
        _require_nonempty_str(self.schema_version, name="schema_version")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "input_hash": self.input_hash,
            "model": self.model,
            "model_version": self.model_version,
            "prompt_hash": self.prompt_hash,
            "schema_version": self.schema_version,
        }

    def cache_key(self) -> str:
        """Return the namespace-separated canonical SHA-256 replay cache key."""
        return canonical_hash("llm_replay_cache_key", self.to_canonical())


def build_cache_key(
    *,
    model: str,
    model_version: str,
    prompt_hash: str,
    input_hash: str,
    schema_version: str,
) -> str:
    """Compute the canonical SHA-256 replay cache key."""
    return CacheKeyInputs(
        model=model,
        model_version=model_version,
        prompt_hash=prompt_hash,
        input_hash=input_hash,
        schema_version=schema_version,
    ).cache_key()


@dataclass(frozen=True, slots=True)
class CachedResponse:
    """Immutable content-addressed replay cache entry preserving exact raw bytes."""

    cache_key: str
    model: str
    model_version: str
    prompt_hash: str
    input_hash: str
    schema_version: str
    raw_output: str
    raw_output_sha256: str
    recorded_ts_us: int
    cost_micros: int

    def __post_init__(self) -> None:
        key = _require_sha256(self.cache_key, name="cache_key")
        expected_key = build_cache_key(
            model=self.model,
            model_version=self.model_version,
            prompt_hash=self.prompt_hash,
            input_hash=self.input_hash,
            schema_version=self.schema_version,
        )
        if key != expected_key:
            raise CacheCorruptionError(
                "cache_key does not match canonical hash of key inputs"
            )
        if type(self.raw_output) is not str:
            raise TypeError("raw_output must be a str")
        digest = _require_sha256(self.raw_output_sha256, name="raw_output_sha256")
        actual_digest = hashlib.sha256(self.raw_output.encode("utf-8")).hexdigest()
        if digest != actual_digest:
            raise CacheCorruptionError(
                "raw_output_sha256 does not match raw_output bytes"
            )
        _require_positive_utc_us(self.recorded_ts_us, name="recorded_ts_us")
        _require_nonneg_int(self.cost_micros, name="cost_micros")

    @classmethod
    def from_raw(
        cls,
        *,
        model: str,
        model_version: str,
        prompt_hash: str,
        input_hash: str,
        schema_version: str,
        raw_output: str,
        recorded_ts_us: int,
        cost_micros: int = 0,
    ) -> CachedResponse:
        """Construct a verified :class:`CachedResponse` from raw transport text."""
        if type(raw_output) is not str:
            raise TypeError("raw_output must be a str")
        key = build_cache_key(
            model=model,
            model_version=model_version,
            prompt_hash=prompt_hash,
            input_hash=input_hash,
            schema_version=schema_version,
        )
        digest = hashlib.sha256(raw_output.encode("utf-8")).hexdigest()
        return cls(
            cache_key=key,
            model=model,
            model_version=model_version,
            prompt_hash=prompt_hash,
            input_hash=input_hash,
            schema_version=schema_version,
            raw_output=raw_output,
            raw_output_sha256=digest,
            recorded_ts_us=recorded_ts_us,
            cost_micros=cost_micros,
        )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "cache_key": self.cache_key,
            "cost_micros": self.cost_micros,
            "input_hash": self.input_hash,
            "model": self.model,
            "model_version": self.model_version,
            "prompt_hash": self.prompt_hash,
            "raw_output": self.raw_output,
            "raw_output_sha256": self.raw_output_sha256,
            "recorded_ts_us": self.recorded_ts_us,
            "schema_version": self.schema_version,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("llm_cached_response", self.to_canonical())

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> CachedResponse:
        """Parse and verify a :class:`CachedResponse` from a strict mapping."""
        if not isinstance(data, Mapping):
            raise CacheCorruptionError("cache entry must be a JSON object")
        keys = set(data.keys())
        if keys != _ENTRY_FIELDS:
            raise CacheCorruptionError("cache entry fields do not match schema")
        try:
            return cls(
                cache_key=data["cache_key"],  # type: ignore[arg-type]
                model=data["model"],  # type: ignore[arg-type]
                model_version=data["model_version"],  # type: ignore[arg-type]
                prompt_hash=data["prompt_hash"],  # type: ignore[arg-type]
                input_hash=data["input_hash"],  # type: ignore[arg-type]
                schema_version=data["schema_version"],  # type: ignore[arg-type]
                raw_output=data["raw_output"],  # type: ignore[arg-type]
                raw_output_sha256=data["raw_output_sha256"],  # type: ignore[arg-type]
                recorded_ts_us=data["recorded_ts_us"],  # type: ignore[arg-type]
                cost_micros=data["cost_micros"],  # type: ignore[arg-type]
            )
        except (TypeError, ValueError) as error:
            raise CacheCorruptionError(f"invalid cache entry: {error}") from error


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    offset = 0
    while offset < len(view):
        try:
            written = os.write(fd, view[offset:])
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError(errno.EIO, "cache write made no progress")
        offset += written


def _open_dir_nofollow(path: Path, *, dir_fd: int | None = None) -> int:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        if dir_fd is None:
            fd = os.open(path, flags)
        else:
            fd = os.open(str(path), flags, dir_fd=dir_fd)
    except FileNotFoundError:
        raise
    except OSError as error:
        raise CacheSecurityError(
            f"cache directory cannot be opened safely (symlink or non-dir): {path}"
        ) from error
    metadata = os.fstat(fd)
    if not stat.S_ISDIR(metadata.st_mode):
        os.close(fd)
        raise CacheSecurityError(f"cache path is not a directory: {path}")
    return fd


def _ensure_safe_dir(root: Path) -> Path:
    if root.exists() or root.is_symlink():
        try:
            meta = os.lstat(root)
        except OSError as error:
            raise CacheSecurityError("cache_dir cannot be inspected") from error
        if stat.S_ISLNK(meta.st_mode):
            raise CacheSecurityError("cache_dir must not be a symlink")
        if not stat.S_ISDIR(meta.st_mode):
            raise CacheSecurityError("cache_dir must be a directory")
    else:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd = _open_dir_nofollow(root)
    os.close(fd)
    return root


class ReplayCache:
    """In-memory and optional file-backed content-addressed replay cache.

    Cache hits replay the exact stored response without invoking any transport
    and do **not** increment ``trader_llm_calls_total``.
    """

    def __init__(self, *, cache_dir: str | os.PathLike[str] | None = None) -> None:
        self._entries: dict[str, CachedResponse] = {}
        self._cache_dir: Path | None = None
        if cache_dir is not None:
            if not isinstance(cache_dir, (str, os.PathLike)):
                raise TypeError("cache_dir must be a path-like object or None")
            self._cache_dir = _ensure_safe_dir(Path(cache_dir))

    @property
    def cache_dir(self) -> Path | None:
        """Return the configured disk directory, or ``None`` if in-memory only."""
        return self._cache_dir

    @property
    def size(self) -> int:
        """Return the number of entries currently cached in memory."""
        return len(self._entries)

    def _open_root_fd(self) -> int:
        assert self._cache_dir is not None
        return _open_dir_nofollow(self._cache_dir)

    def _open_shard_fd(self, shard: str, *, create: bool) -> int | None:
        root_fd = self._open_root_fd()
        try:
            if create:
                try:
                    os.mkdir(shard, 0o700, dir_fd=root_fd)
                    os.fsync(root_fd)
                except FileExistsError:
                    pass
            try:
                return _open_dir_nofollow(Path(shard), dir_fd=root_fd)
            except FileNotFoundError:
                return None
        finally:
            os.close(root_fd)

    def _write_disk_entry(self, entry: CachedResponse) -> None:
        shard = entry.cache_key[:2]
        target_name = f"{entry.cache_key}.json"
        payload = canonical_json_bytes(entry.to_canonical()) + b"\n"
        shard_fd = self._open_shard_fd(shard, create=True)
        assert shard_fd is not None
        tmp_name = f".tmp-{secrets.token_hex(16)}"
        tmp_fd = -1
        temp_owned = False
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            tmp_fd = os.open(tmp_name, flags, 0o600, dir_fd=shard_fd)
            temp_owned = True
            _write_all(tmp_fd, payload)
            os.fsync(tmp_fd)
            os.close(tmp_fd)
            tmp_fd = -1

            try:
                existing = os.lstat(target_name, dir_fd=shard_fd)
            except FileNotFoundError:
                pass
            else:
                if stat.S_ISLNK(existing.st_mode) or not stat.S_ISREG(existing.st_mode):
                    raise CacheSecurityError(
                        "cache target entry is a symlink or non-regular file"
                    )

            os.replace(tmp_name, target_name, src_dir_fd=shard_fd, dst_dir_fd=shard_fd)
            temp_owned = False
            os.fsync(shard_fd)
        except BaseException:
            if tmp_fd >= 0:
                os.close(tmp_fd)
            if temp_owned:
                try:
                    os.unlink(tmp_name, dir_fd=shard_fd)
                except FileNotFoundError:
                    pass
            raise
        finally:
            os.close(shard_fd)

    def _read_disk_entry(self, cache_key: str) -> CachedResponse | None:
        shard = cache_key[:2]
        target_name = f"{cache_key}.json"
        shard_fd = self._open_shard_fd(shard, create=False)
        if shard_fd is None:
            return None
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(target_name, flags, dir_fd=shard_fd)
            except FileNotFoundError:
                return None
            except OSError as error:
                raise CacheSecurityError(
                    "cache entry cannot be opened safely (symlink or permission error)"
                ) from error
            try:
                metadata = os.fstat(fd)
                if not stat.S_ISREG(metadata.st_mode):
                    raise CacheSecurityError("cache entry is not a regular file")
                chunks: list[bytes] = []
                while True:
                    chunk = os.read(fd, 65_536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                raw_bytes = b"".join(chunks)
            finally:
                os.close(fd)
        finally:
            os.close(shard_fd)

        try:
            text = raw_bytes.decode("utf-8")
            parsed = json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_reject_duplicate_json_keys,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise CacheCorruptionError(f"corrupt cache JSON: {error}") from error

        entry = CachedResponse.from_dict(parsed)
        if entry.cache_key != cache_key:
            raise CacheCorruptionError("cache entry key mismatch")
        return entry

    def get(
        self,
        cache_key: str,
        *,
        bypass_cache: bool = False,
    ) -> CachedResponse | None:
        """Fetch a cached response by key, or ``None`` on miss / bypass."""
        if type(bypass_cache) is not bool:
            raise TypeError("bypass_cache must be a bool")
        validated_key = _require_sha256(cache_key, name="cache_key")
        if bypass_cache:
            return None
        in_memory = self._entries.get(validated_key)
        if in_memory is not None:
            return in_memory
        if self._cache_dir is None:
            return None
        disk_entry = self._read_disk_entry(validated_key)
        if disk_entry is not None:
            self._entries[validated_key] = disk_entry
        return disk_entry

    def put(self, entry: CachedResponse) -> None:
        """Store a verified :class:`CachedResponse` in memory and optional disk."""
        if not isinstance(entry, CachedResponse):
            raise TypeError("entry must be a CachedResponse")
        if self._cache_dir is not None:
            self._write_disk_entry(entry)
        self._entries[entry.cache_key] = entry

    def contains(self, cache_key: str) -> bool:
        """Return whether ``cache_key`` exists in memory or on disk."""
        return self.get(cache_key, bypass_cache=False) is not None
