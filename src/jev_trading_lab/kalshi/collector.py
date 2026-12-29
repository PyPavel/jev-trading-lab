"""Collect Kalshi demo markets and quotes into append-only storage.

``ts_utc`` is taken from Kalshi ``updated_time``, timezone-aware UTC, and never
later than write time. Naive or missing timestamps are rejected; pagination
gaps are never filled. A book side is absent when its ``*_size_fp`` is zero.
Market metadata is exposed in the Q8 forward-log shape (``market_id``,
``event_id``, ``open_time``, ``close_time``, ``one_sided``).
"""

from __future__ import annotations

import errno
import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

from jev_trading_lab.core.ids import canonical_json_bytes
from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.exporter import COLLECTOR_REASONS, MetricsExporter
from jev_trading_lab.kalshi.client import (
    ALLOWED_MARKET_STATUS,
    MAX_MARKETS_LIMIT,
    KalshiAuthError,
    KalshiDemoClient,
    KalshiHttpError,
    KalshiTimeoutError,
)

_EVENT_MARKET_BUDGET: Final = 2_000
_SERIES_MARKET_BUDGET: Final = 20_000
_MAX_PAGE_CAP: Final = 200
_VENUE: Final = "kalshi"


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    ticker: str
    event_ticker: str
    event_id: str
    bid: Decimal | None
    ask: Decimal | None
    mid: Decimal | None
    ts_utc: datetime
    open_time: datetime
    close_time: datetime
    one_sided: bool


@dataclass(frozen=True, slots=True)
class MarketsPage:
    markets: tuple[MarketSnapshot, ...]
    cursor: str


class SnapshotStoreError(OSError):
    """Raised fail-closed when snapshot storage violates file safety."""


def parse_utc(value: object, *, name: str) -> datetime:
    if value is None or value == "":
        raise ValueError(f"{name} timestamp is missing")
    if type(value) is not str:
        raise ValueError(f"{name} timestamp must be text")
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise ValueError(f"{name} timestamp is invalid") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"{name} timestamp must be timezone-aware UTC")
    if parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{name} timestamp must be UTC")
    aware = parsed.astimezone(UTC)
    datetime_to_utc_us(aware)
    return aware


def _require_write_time(write_time: datetime) -> datetime:
    if type(write_time) is not datetime:
        raise ValueError("write_time must be a timezone-aware datetime")
    if write_time.tzinfo is None or write_time.utcoffset() is None:
        raise ValueError("write_time must be timezone-aware UTC")
    if write_time.utcoffset() != timedelta(0):
        raise ValueError("write_time must be UTC")
    return write_time.astimezone(UTC)


def _price(value: object, *, name: str) -> Decimal | None:
    if value is None:
        return None
    if type(value) is not str:
        raise ValueError(f"{name} must be a decimal string")
    text = value.strip()
    if text == "":
        return None
    try:
        parsed = Decimal(text)
    except InvalidOperation as error:
        raise ValueError(f"{name} must be a decimal string") from error
    if not parsed.is_finite() or parsed < 0 or parsed > 1:
        raise ValueError(f"{name} must be a finite Decimal in [0, 1]")
    return parsed


def _size(value: object, *, name: str) -> Decimal:
    if type(value) is not str or value.strip() == "":
        raise ValueError(f"{name} must be a decimal string")
    try:
        parsed = Decimal(value.strip())
    except InvalidOperation as error:
        raise ValueError(f"{name} must be a decimal string") from error
    if not parsed.is_finite() or parsed < 0:
        raise ValueError(f"{name} must be a finite Decimal >= 0")
    return parsed


def _book_side(
    price_raw: object, size_raw: object, *, price_name: str, size_name: str
) -> Decimal | None:
    size = _size(size_raw, name=size_name)
    if size == 0:
        return None
    price = _price(price_raw, name=price_name)
    if price is None:
        raise ValueError(f"{price_name} is missing for a live book side")
    return price


def _nonempty(value: object, *, name: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def parse_market(raw: object, *, write_time: datetime) -> MarketSnapshot:
    write_time = _require_write_time(write_time)
    if not isinstance(raw, dict):
        raise ValueError("market row must be an object")
    ticker = _nonempty(raw.get("ticker"), name="ticker")
    event_ticker = _nonempty(raw.get("event_ticker"), name="event_ticker")
    open_time = parse_utc(raw.get("open_time"), name="open_time")
    close_time = parse_utc(raw.get("close_time"), name="close_time")
    if close_time < open_time:
        raise ValueError("close_time must not precede open_time")
    # ts_utc is the market updated_time, not the local write clock.
    ts_utc = parse_utc(raw.get("updated_time"), name="updated_time")
    if ts_utc > write_time:
        raise ValueError("ts_utc must not be later than write time")
    bid = _book_side(
        raw.get("yes_bid_dollars"),
        raw.get("yes_bid_size_fp"),
        price_name="bid",
        size_name="yes_bid_size_fp",
    )
    ask = _book_side(
        raw.get("yes_ask_dollars"),
        raw.get("yes_ask_size_fp"),
        price_name="ask",
        size_name="yes_ask_size_fp",
    )
    if bid is not None and ask is not None and bid > ask:
        raise ValueError("crossed book is rejected")
    one_sided = bid is None or ask is None
    mid = None if one_sided or bid is None or ask is None else (bid + ask) / Decimal(2)
    return MarketSnapshot(
        ticker=ticker,
        event_ticker=event_ticker,
        event_id=event_ticker,
        bid=bid,
        ask=ask,
        mid=mid,
        ts_utc=ts_utc,
        open_time=open_time,
        close_time=close_time,
        one_sided=one_sided,
    )


def parse_markets_page(payload: object, *, write_time: datetime) -> MarketsPage:
    write_time = _require_write_time(write_time)
    if not isinstance(payload, dict):
        raise ValueError("markets payload must be an object")
    rows = payload.get("markets")
    if not isinstance(rows, list):
        raise ValueError("markets payload must contain a markets list")
    cursor_raw = payload.get("cursor", "")
    if cursor_raw is None:
        cursor = ""
    elif type(cursor_raw) is not str:
        raise ValueError("cursor must be a string")
    else:
        cursor = cursor_raw
    markets = tuple(parse_market(row, write_time=write_time) for row in rows)
    return MarketsPage(markets=markets, cursor=cursor)


def q8_fields(snapshot: MarketSnapshot) -> dict[str, object]:
    """Return forward-log/Q8 metadata for a collected Kalshi snapshot."""
    return {
        "market_id": snapshot.ticker,
        "event_id": snapshot.event_id,
        "open_time": snapshot.open_time,
        "close_time": snapshot.close_time,
        "one_sided": snapshot.one_sided,
    }


def snapshot_record(snapshot: MarketSnapshot) -> dict[str, object]:
    return {
        "ticker": snapshot.ticker,
        "event_ticker": snapshot.event_ticker,
        "event_id": snapshot.event_id,
        "market_id": snapshot.ticker,
        "bid": None if snapshot.bid is None else format(snapshot.bid, "f"),
        "ask": None if snapshot.ask is None else format(snapshot.ask, "f"),
        "mid": None if snapshot.mid is None else format(snapshot.mid, "f"),
        "ts_utc": snapshot.ts_utc.isoformat().replace("+00:00", "Z"),
        "open_time": snapshot.open_time.isoformat().replace("+00:00", "Z"),
        "close_time": snapshot.close_time.isoformat().replace("+00:00", "Z"),
        "one_sided": snapshot.one_sided,
    }


class SnapshotStore:
    """Append-only JSONL writer using ``O_APPEND | O_NOFOLLOW`` and fsync."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        log_path = Path(path)
        parent = log_path.parent
        if parent.exists() or parent.is_symlink():
            meta = os.lstat(parent)
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISDIR(meta.st_mode):
                raise SnapshotStoreError(
                    f"snapshot parent must be a real directory: {parent}"
                )
        else:
            parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if log_path.exists() or log_path.is_symlink():
            meta = os.lstat(log_path)
            if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
                raise SnapshotStoreError(
                    f"snapshot store must be a regular file: {log_path}"
                )
        flags = (
            os.O_WRONLY
            | os.O_APPEND
            | os.O_CREAT
            | os.O_NONBLOCK
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        try:
            fd = os.open(log_path, flags, 0o600)
        except OSError as error:
            raise SnapshotStoreError(
                f"snapshot store cannot be opened safely: {log_path}"
            ) from error
        try:
            fd_meta = os.fstat(fd)
        except OSError as error:
            os.close(fd)
            raise SnapshotStoreError(
                f"snapshot store cannot be inspected safely: {log_path}"
            ) from error
        if (
            not stat.S_ISREG(fd_meta.st_mode)
            or fd_meta.st_uid != os.geteuid()
            or stat.S_IMODE(fd_meta.st_mode) & 0o077
            or fd_meta.st_nlink != 1
        ):
            os.close(fd)
            raise SnapshotStoreError(
                f"snapshot store must be a private owner-only regular file: {log_path}"
            )
        self._path = log_path
        self._fd: int | None = fd

    @property
    def path(self) -> Path:
        return self._path

    def append(self, snapshot: MarketSnapshot) -> dict[str, object]:
        if self._fd is None:
            raise RuntimeError("SnapshotStore is closed")
        record = snapshot_record(snapshot)
        line = canonical_json_bytes(record) + b"\n"
        _write_all(self._fd, line)
        os.fsync(self._fd)
        return record

    def close(self) -> None:
        if self._fd is None:
            return
        try:
            os.fsync(self._fd)
        finally:
            os.close(self._fd)
            self._fd = None

    def __enter__(self) -> SnapshotStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def read_snapshots(path: str | os.PathLike[str]) -> tuple[dict[str, object], ...]:
    log_path = Path(path)
    if not log_path.exists():
        return ()
    meta = os.lstat(log_path)
    if stat.S_ISLNK(meta.st_mode) or not stat.S_ISREG(meta.st_mode):
        raise SnapshotStoreError(f"snapshot store must be a regular file: {log_path}")
    flags = (
        os.O_RDONLY
        | os.O_NONBLOCK
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    try:
        fd = os.open(log_path, flags)
    except OSError as error:
        raise SnapshotStoreError(
            f"snapshot store cannot be opened safely: {log_path}"
        ) from error
    try:
        fd_meta = os.fstat(fd)
        if not stat.S_ISREG(fd_meta.st_mode):
            raise SnapshotStoreError(
                f"snapshot store must be a regular file: {log_path}"
            )
        records: list[dict[str, object]] = []
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            for line_number, raw in enumerate(stream, start=1):
                if not raw.endswith(b"\n"):
                    raise ValueError(f"snapshot line {line_number} is truncated")
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError(f"snapshot line {line_number} must be an object")
                records.append(parsed)
        return tuple(records)
    finally:
        if fd >= 0:
            os.close(fd)


def collect_markets(
    client: KalshiDemoClient,
    *,
    store_path: str | os.PathLike[str],
    write_time: datetime,
    exporter: MetricsExporter | None = None,
    status: str = "open",
    limit: int = 1000,
    series_ticker: str | None = None,
    event_ticker: str | None = None,
    mve_filter: str = "exclude",
) -> tuple[MarketSnapshot, ...]:
    write_time = _require_write_time(write_time)
    series = None if series_ticker is None else series_ticker.strip()
    event = None if event_ticker is None else event_ticker.strip()
    if not series and not event:
        raise ValueError("series_ticker or event_ticker is required")
    if status not in ALLOWED_MARKET_STATUS:
        raise ValueError("status is not an allowed Kalshi market filter")
    if (
        type(limit) is not int
        or isinstance(limit, bool)
        or not (1 <= limit <= MAX_MARKETS_LIMIT)
    ):
        raise ValueError("limit must be an integer from 1 to 1000")
    page_cap = _page_cap(series_ticker=series, event_ticker=event, limit=limit)
    collected: list[MarketSnapshot] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    try:
        for _page in range(page_cap):
            payload = client.get_markets(
                cursor=cursor,
                limit=limit,
                status=status,
                series_ticker=series or None,
                event_ticker=event or None,
                mve_filter=mve_filter,
            )
            page = parse_markets_page(payload, write_time=write_time)
            collected.extend(page.markets)
            if page.cursor == "":
                break
            if page.cursor in seen_cursors:
                raise ValueError("pagination cursor repeated")
            seen_cursors.add(page.cursor)
            cursor = page.cursor
        else:
            raise ValueError("pagination exceeded the bounded page limit")
    except KalshiTimeoutError:
        _record_error(exporter, "timeout")
        raise
    except KalshiAuthError:
        _record_error(exporter, "http_4xx")
        raise
    except KalshiHttpError as error:
        reason = error.reason if error.reason in COLLECTOR_REASONS else "http_5xx"
        _record_error(exporter, reason)
        raise
    except (ValueError, TypeError, json.JSONDecodeError):
        _record_error(exporter, "parse")
        raise
    with SnapshotStore(store_path) as store:
        for snapshot in collected:
            store.append(snapshot)
    if exporter is not None:
        exporter.set_collector_success(_VENUE, int(write_time.timestamp()))
    return tuple(collected)


def _page_cap(
    *, series_ticker: str | None, event_ticker: str | None, limit: int
) -> int:
    budget = (
        _EVENT_MARKET_BUDGET
        if event_ticker and not series_ticker
        else _SERIES_MARKET_BUDGET
    )
    return min(_MAX_PAGE_CAP, max(1, (budget + limit - 1) // limit))


def _record_error(exporter: MetricsExporter | None, reason: str) -> None:
    if exporter is None:
        return
    if reason not in COLLECTOR_REASONS:
        reason = "parse"
    exporter.add_collector_error(_VENUE, reason)


def _write_all(fd: int, payload: bytes) -> None:
    view = memoryview(payload)
    offset = 0
    while offset < len(view):
        try:
            written = os.write(fd, view[offset:])
        except InterruptedError:
            continue
        if written <= 0:
            raise OSError(errno.EIO, "snapshot write made no progress")
        offset += written
