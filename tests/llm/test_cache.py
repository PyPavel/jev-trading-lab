from __future__ import annotations

import os
from pathlib import Path

import pytest

from jev_trading_lab.llm.cache import (
    CacheCorruptionError,
    CachedResponse,
    CacheKeyInputs,
    CacheSecurityError,
    ReplayCache,
    build_cache_key,
)

ASOF_US = 1_760_000_000_000_000


def _sample_entry(raw_output: str = '{"ok": true}\n') -> CachedResponse:
    return CachedResponse.from_raw(
        model="mock-llm",
        model_version="2026-12-01",
        prompt_hash="a" * 64,
        input_hash="b" * 64,
        schema_version="signal.v1",
        raw_output=raw_output,
        recorded_ts_us=ASOF_US,
        cost_micros=250_000,
    )


def test_cache_key_is_canonical_sha256_of_all_five_inputs() -> None:
    base = CacheKeyInputs(
        model="mock-llm",
        model_version="v1",
        prompt_hash="p-hash",
        input_hash="i-hash",
        schema_version="signal.v1",
    )
    key = base.cache_key()
    assert len(key) == 64
    assert all(ch in "0123456789abcdef" for ch in key)
    assert key == build_cache_key(
        model="mock-llm",
        model_version="v1",
        prompt_hash="p-hash",
        input_hash="i-hash",
        schema_version="signal.v1",
    )

    for override in (
        {"model": "other-llm"},
        {"model_version": "v2"},
        {"prompt_hash": "p-hash-2"},
        {"input_hash": "i-hash-2"},
        {"schema_version": "signal.v2"},
    ):
        kwargs = {
            "model": "mock-llm",
            "model_version": "v1",
            "prompt_hash": "p-hash",
            "input_hash": "i-hash",
            "schema_version": "signal.v1",
            **override,
        }
        assert build_cache_key(**kwargs) != key


def test_in_memory_cache_hit_miss_byte_identical_replay_and_bypass() -> None:
    cache = ReplayCache()
    raw = '{\n  "symbol": "AAPL",\n  "rationale": "Line 1\\n\\tLine 2  "\n}\n'
    entry = _sample_entry(raw_output=raw)

    assert cache.get(entry.cache_key) is None
    assert cache.contains(entry.cache_key) is False

    cache.put(entry)
    assert cache.size == 1
    assert cache.contains(entry.cache_key) is True

    replayed = cache.get(entry.cache_key)
    assert replayed == entry
    assert replayed is not None
    assert replayed.raw_output.encode("utf-8") == raw.encode("utf-8")

    # Explicit bypass_cache=True skips cache read
    assert cache.get(entry.cache_key, bypass_cache=True) is None


def test_disk_backed_cache_persists_atomically_with_byte_identical_replay(
    tmp_path: Path,
) -> None:
    cache_dir = tmp_path / "llm_cache"
    raw = '{"symbol":"MSFT","side":"BUY","rationale":"exact\\tbytes\\npreserved"}'
    entry = _sample_entry(raw_output=raw)

    writer = ReplayCache(cache_dir=cache_dir)
    writer.put(entry)

    shard_dir = cache_dir / entry.cache_key[:2]
    target_file = shard_dir / f"{entry.cache_key}.json"
    assert target_file.is_file()
    assert list(shard_dir.glob(".tmp-*")) == []
    assert (target_file.stat().st_mode & 0o777) == 0o600

    # Reload in a brand-new ReplayCache instance from disk
    reader = ReplayCache(cache_dir=cache_dir)
    assert reader.size == 0
    loaded = reader.get(entry.cache_key)
    assert loaded == entry
    assert loaded is not None
    assert loaded.raw_output.encode("utf-8") == raw.encode("utf-8")
    assert reader.size == 1

    # Bypass skips both memory and disk reads
    assert reader.get(entry.cache_key, bypass_cache=True) is None


def test_disk_cache_rejects_corrupted_or_tampered_entry(tmp_path: Path) -> None:
    cache_dir = tmp_path / "llm_cache"
    entry = _sample_entry(raw_output='{"symbol":"AAPL"}')

    writer = ReplayCache(cache_dir=cache_dir)
    writer.put(entry)

    target_file = cache_dir / entry.cache_key[:2] / f"{entry.cache_key}.json"
    original = target_file.read_text(encoding="utf-8")
    # Tamper with raw_output while keeping old sha256
    target_file.write_text(original.replace("AAPL", "MSFT"), encoding="utf-8")

    reader = ReplayCache(cache_dir=cache_dir)
    with pytest.raises(CacheCorruptionError):
        reader.get(entry.cache_key)

    # Invalid JSON on disk also fails closed
    target_file.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(CacheCorruptionError):
        reader.get(entry.cache_key)


def test_disk_cache_rejects_symlinks_on_root_shard_and_entry(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    symlink_root = tmp_path / "symlink_root"
    symlink_root.symlink_to(real_dir, target_is_directory=True)

    with pytest.raises(CacheSecurityError):
        ReplayCache(cache_dir=symlink_root)

    # Symlink shard directory rejected
    cache_dir = tmp_path / "safe_cache"
    cache = ReplayCache(cache_dir=cache_dir)
    entry = _sample_entry()
    outside_shard = tmp_path / "outside_shard"
    outside_shard.mkdir()
    (cache_dir / entry.cache_key[:2]).symlink_to(
        outside_shard, target_is_directory=True
    )

    with pytest.raises(CacheSecurityError):
        cache.put(entry)
    with pytest.raises(CacheSecurityError):
        cache.get(entry.cache_key)

    # Symlink entry file rejected on both read and write
    cache_dir2 = tmp_path / "safe_cache_2"
    cache2 = ReplayCache(cache_dir=cache_dir2)
    shard2 = cache_dir2 / entry.cache_key[:2]
    shard2.mkdir(mode=0o700)
    outside_file = tmp_path / "outside.json"
    outside_file.write_text("{}", encoding="utf-8")
    (shard2 / f"{entry.cache_key}.json").symlink_to(outside_file)

    with pytest.raises(CacheSecurityError):
        cache2.put(entry)
    with pytest.raises(CacheSecurityError):
        cache2.get(entry.cache_key)


def test_cache_validates_key_format_and_strict_types() -> None:
    cache = ReplayCache()
    for bad_key in ("../etc/passwd", "not-a-sha", "A" * 64, ""):
        with pytest.raises(ValueError):
            cache.get(bad_key)

    entry = _sample_entry()
    with pytest.raises(TypeError):
        cache.get(entry.cache_key, bypass_cache=1)  # type: ignore[arg-type]

    with pytest.raises(TypeError):
        CachedResponse.from_raw(
            model="m",
            model_version="v1",
            prompt_hash="p",
            input_hash="i",
            schema_version="s",
            raw_output="{}",
            recorded_ts_us=ASOF_US,
            cost_micros=1.5,  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError):
        CachedResponse.from_raw(
            model="m",
            model_version="v1",
            prompt_hash="p",
            input_hash="i",
            schema_version="s",
            raw_output="{}",
            recorded_ts_us=ASOF_US,
            cost_micros=True,
        )
    assert os.fspath(Path("ok")) == "ok"
