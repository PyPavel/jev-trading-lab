"""Strict Point-In-Time (PIT) market data gateway (P3-1: R1, R2, R5, R9).

Enforces fail-closed causality across all bar, event-record, and universe
queries:

- Every datum carries an exact UTC microsecond ``available_ts``:
  ``available_ts = max(event_ts, published_ts)`` when ``published_ts`` is
  present, else ``event_ts`` (for daily bars, ``bar_ts_close`` by default).
- Naive or non-UTC ``datetime`` objects are rejected fail-closed.
- Any request referencing a timestamp strictly greater than the current
  ``asof_ts`` or the gateway's hard ``max_asof_ts`` ceiling raises
  :class:`LookAheadViolationError` (a ``ValueError`` subclass) — never
  clamped and never silently returning empty results.
- Clocks are strictly injected (``Callable[[], datetime]``, R9); wall-clock
  ``datetime.now()`` is never called.
- Only raw unadjusted bars (``price_adjustment == "raw"`` and
  ``adjusted is False``) are accepted.
- Strategies receive an immutable :class:`MarketSnapshot` containing only
  data with ``available_ts <= asof_ts`` and as-of universe membership
  (dated list/delist intervals so delisted symbols remain visible up to
  delisting, R5).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final

from jev_trading_lab.core.ids import CanonicalValue
from jev_trading_lab.core.time import (
    datetime_to_utc_us,
    utc_us_to_datetime,
    validate_utc_us,
)
from jev_trading_lab.ledger import (
    FrozenPayloadValue,
    MarketBar,
    PriceAdjustment,
    validate_raw_bars,
)

Clock = Callable[[], datetime]
TimestampInput = datetime | int

_RAW_ADJUSTMENT: Final[PriceAdjustment] = "raw"


class LookAheadViolationError(ValueError):
    """Raised fail-closed when a query requests data beyond ``asof_ts`` or ceiling."""


def _is_pit_visible(available_ts: int, asof_ts: int) -> bool:
    return available_ts <= asof_ts


def _validate_pit_visibility(available_ts: int, asof_ts: int) -> None:
    if not _is_pit_visible(available_ts, asof_ts):
        raise LookAheadViolationError(
            f"look-ahead violation: datum available_ts={available_ts} exceeds "
            f"asof_ts={asof_ts}"
        )


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value.strip() == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string without NUL bytes")
    return value


def _freeze_value(value: object) -> FrozenPayloadValue:
    if type(value) is int:
        if not -(2**63) <= value <= 2**63 - 1:
            raise ValueError("canonical int must fit signed 64-bit range")
        return value
    if value is None or type(value) is bool or type(value) is str:
        return value
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_value(item) for item in value)
    if isinstance(value, Mapping):
        frozen: dict[str, FrozenPayloadValue] = {}
        for key, item in sorted(value.items()):
            if type(key) is not str:
                raise TypeError("record payload keys must be str")
            frozen[key] = _freeze_value(item)
        return MappingProxyType(frozen)
    raise TypeError(
        "record payload values must be None, bool, built-in int, str, "
        "list, tuple, or mapping (floats are forbidden)"
    )


def _thaw_value(value: FrozenPayloadValue) -> CanonicalValue:
    if isinstance(value, tuple):
        return [_thaw_value(item) for item in value]
    if isinstance(value, Mapping):
        return {key: _thaw_value(item) for key, item in value.items()}
    return value


def to_utc_us(value: object, *, name: str = "timestamp") -> int:
    """Convert a UTC-aware ``datetime`` or UTC microsecond ``int`` to ``int`` us.

    Rejects naive datetimes, non-UTC datetimes, booleans, floats, and strings
    fail-closed.
    """
    if type(value) is datetime:
        return datetime_to_utc_us(value)
    if type(value) is int:
        return validate_utc_us(value)
    raise TypeError(
        f"{name} must be a UTC-aware datetime or built-in int UTC microseconds"
    )


def compute_available_ts(
    event_ts: TimestampInput,
    published_ts: TimestampInput | None = None,
) -> int:
    """Return ``max(event_ts, published_ts)`` in UTC microseconds (R1, R2)."""
    event_us = to_utc_us(event_ts, name="event_ts")
    if published_ts is None:
        return event_us
    published_us = to_utc_us(published_ts, name="published_ts")
    return event_us if event_us >= published_us else published_us


def make_raw_bar(
    *,
    instrument_id: str,
    bar_ts_open: TimestampInput,
    bar_ts_close: TimestampInput,
    open_micros: int,
    high_micros: int,
    low_micros: int,
    close_micros: int,
    volume_units: int | None = None,
    published_ts: TimestampInput | None = None,
    price_adjustment: PriceAdjustment = _RAW_ADJUSTMENT,
    adjusted: bool = False,
) -> MarketBar:
    """Construct a raw-only :class:`MarketBar` with PIT ``available_ts``.

    ``available_ts`` is computed as ``max(bar_ts_close, published_ts)`` when
    ``published_ts`` is provided, otherwise ``bar_ts_close``.
    """
    open_us = to_utc_us(bar_ts_open, name="bar_ts_open")
    close_us = to_utc_us(bar_ts_close, name="bar_ts_close")
    available_us = compute_available_ts(close_us, published_ts)
    return MarketBar(
        instrument_id=instrument_id,
        bar_ts_open=open_us,
        bar_ts_close=close_us,
        available_ts=available_us,
        open_micros=open_micros,
        high_micros=high_micros,
        low_micros=low_micros,
        close_micros=close_micros,
        volume_units=volume_units,
        price_adjustment=price_adjustment,
        adjusted=adjusted,
    )


def fixed_clock(asof_ts: TimestampInput) -> Clock:
    """Return a deterministic injected clock pinned to a single UTC timestamp."""
    pinned_us = to_utc_us(asof_ts, name="asof_ts")
    pinned_dt = utc_us_to_datetime(pinned_us)

    def _now() -> datetime:
        return pinned_dt

    return _now


@dataclass(frozen=True, slots=True)
class PITRecord:
    """Immutable point-in-time record enforcing ``available_ts = max(event, pub)``."""

    instrument_id: str
    record_type: str
    event_ts: int
    published_ts: int | None = None
    available_ts: int | None = None
    payload: Mapping[str, FrozenPayloadValue] = MappingProxyType({})

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_nonempty_str(self.record_type, name="record_type")
        event_us = to_utc_us(self.event_ts, name="event_ts")
        published_us = (
            None
            if self.published_ts is None
            else to_utc_us(self.published_ts, name="published_ts")
        )
        expected_avail = compute_available_ts(event_us, published_us)
        if self.available_ts is None:
            resolved_avail = expected_avail
        else:
            resolved_avail = to_utc_us(self.available_ts, name="available_ts")
            if resolved_avail != expected_avail:
                raise ValueError(
                    "PITRecord.available_ts must equal max(event_ts, published_ts)"
                )
        if not isinstance(self.payload, Mapping):
            raise TypeError("payload must be a mapping")
        frozen_payload = _freeze_value(self.payload)
        if not isinstance(frozen_payload, Mapping):
            raise TypeError("payload must be a mapping")
        object.__setattr__(self, "event_ts", event_us)
        object.__setattr__(self, "published_ts", published_us)
        object.__setattr__(self, "available_ts", resolved_avail)
        object.__setattr__(self, "payload", frozen_payload)

    @property
    def effective_available_ts(self) -> int:
        assert self.available_ts is not None
        return self.available_ts

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "available_ts": self.effective_available_ts,
            "event_ts": self.event_ts,
            "instrument_id": self.instrument_id,
            "payload": _thaw_value(self.payload),
            "published_ts": self.published_ts,
            "record_type": self.record_type,
        }


@dataclass(frozen=True, slots=True)
class UniverseMember:
    """Dated listing/delisting interval for as-of universe membership (R5).

    A symbol is active at ``asof_ts`` iff ``listed_ts <= asof_ts`` and
    (``delisted_ts is None`` or ``asof_ts <= delisted_ts``), keeping delisted
    symbols visible up to and including their delisting timestamp.
    """

    instrument_id: str
    listed_ts: int
    delisted_ts: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        listed_us = to_utc_us(self.listed_ts, name="listed_ts")
        delisted_us = (
            None
            if self.delisted_ts is None
            else to_utc_us(self.delisted_ts, name="delisted_ts")
        )
        if delisted_us is not None and delisted_us < listed_us:
            raise ValueError("delisted_ts must be >= listed_ts")
        object.__setattr__(self, "listed_ts", listed_us)
        object.__setattr__(self, "delisted_ts", delisted_us)

    def is_active(self, asof_ts: TimestampInput) -> bool:
        ts_us = to_utc_us(asof_ts, name="asof_ts")
        if ts_us < self.listed_ts:
            return False
        if self.delisted_ts is not None and ts_us > self.delisted_ts:
            return False
        return True

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "delisted_ts": self.delisted_ts,
            "instrument_id": self.instrument_id,
            "listed_ts": self.listed_ts,
        }


@dataclass(frozen=True, slots=True)
class MarketSnapshot:
    """Immutable point-in-time market view passed to strategies at ``asof_ts``.

    Contains strictly ``<= asof_ts`` raw bars, PIT records, and as-of active
    universe membership. Holds no reference to the backing gateway or future
    bars.
    """

    asof_ts: int
    universe: tuple[str, ...]
    bars_by_symbol: Mapping[str, tuple[MarketBar, ...]]
    latest_bars: Mapping[str, MarketBar]
    records_by_symbol: Mapping[str, tuple[PITRecord, ...]]

    def __post_init__(self) -> None:
        asof_us = to_utc_us(self.asof_ts, name="asof_ts")
        if isinstance(self.universe, (str, bytes)) or not isinstance(
            self.universe, tuple
        ):
            raise TypeError("universe must be a tuple of instrument ids")
        normalized_universe = tuple(
            sorted({_require_nonempty_str(sym, name="symbol") for sym in self.universe})
        )
        frozen_bars: dict[str, tuple[MarketBar, ...]] = {}
        for sym in sorted(self.bars_by_symbol):
            _require_nonempty_str(sym, name="symbol")
            raw = validate_raw_bars(self.bars_by_symbol[sym])
            for bar in raw:
                if bar.instrument_id != sym:
                    raise ValueError(
                        f"bar instrument_id {bar.instrument_id!r} != key {sym!r}"
                    )
                _validate_pit_visibility(bar.available_ts, asof_us)
            frozen_bars[sym] = raw

        frozen_latest: dict[str, MarketBar] = {}
        for sym in sorted(self.latest_bars):
            _require_nonempty_str(sym, name="symbol")
            bar = self.latest_bars[sym]
            validate_raw_bars((bar,))
            if bar.instrument_id != sym:
                raise ValueError(
                    f"latest bar instrument_id {bar.instrument_id!r} != key {sym!r}"
                )
            _validate_pit_visibility(bar.available_ts, asof_us)
            frozen_latest[sym] = bar

        frozen_records: dict[str, tuple[PITRecord, ...]] = {}
        for sym in sorted(self.records_by_symbol):
            _require_nonempty_str(sym, name="symbol")
            recs = tuple(self.records_by_symbol[sym])
            for rec in recs:
                if not isinstance(rec, PITRecord):
                    raise TypeError("records_by_symbol values must contain PITRecord")
                if rec.instrument_id != sym:
                    raise ValueError(
                        f"record instrument_id {rec.instrument_id!r} != key {sym!r}"
                    )
                _validate_pit_visibility(rec.effective_available_ts, asof_us)
            frozen_records[sym] = recs

        object.__setattr__(self, "asof_ts", asof_us)
        object.__setattr__(self, "universe", normalized_universe)
        object.__setattr__(self, "bars_by_symbol", MappingProxyType(frozen_bars))
        object.__setattr__(self, "latest_bars", MappingProxyType(frozen_latest))
        object.__setattr__(self, "records_by_symbol", MappingProxyType(frozen_records))

    @property
    def asof_dt(self) -> datetime:
        """Return ``asof_ts`` as a UTC-aware ``datetime``."""
        return utc_us_to_datetime(self.asof_ts)

    def is_in_universe(self, symbol: str) -> bool:
        """Return whether ``symbol`` is an active universe member at ``asof_ts``."""
        _require_nonempty_str(symbol, name="symbol")
        return symbol in self.universe

    def get_bars(
        self,
        symbol: str,
        *,
        lookback: int | None = None,
    ) -> tuple[MarketBar, ...]:
        """Return historical raw bars ``<= asof_ts`` for ``symbol``."""
        _require_nonempty_str(symbol, name="symbol")
        bars = self.bars_by_symbol.get(symbol, ())
        if lookback is None:
            return bars
        if type(lookback) is not int or lookback < 1:
            raise ValueError("lookback must be a positive integer")
        return bars[-lookback:]

    def get_latest_bar(self, symbol: str) -> MarketBar | None:
        """Return the most recent bar ``<= asof_ts`` for ``symbol``, or ``None``."""
        _require_nonempty_str(symbol, name="symbol")
        return self.latest_bars.get(symbol)

    def get_bar(self, symbol: str, ts: TimestampInput) -> MarketBar | None:
        """Return the bar at ``bar_ts_close == ts``; fail-closed if ``ts > asof_ts``."""
        _require_nonempty_str(symbol, name="symbol")
        ts_us = to_utc_us(ts, name="ts")
        if ts_us > self.asof_ts:
            raise LookAheadViolationError(
                f"look-ahead violation: requested bar ts={ts_us} exceeds "
                f"snapshot asof_ts={self.asof_ts}"
            )
        for bar in self.bars_by_symbol.get(symbol, ()):
            if bar.bar_ts_close == ts_us:
                return bar
        return None

    def get_records(
        self,
        symbol: str,
        *,
        record_type: str | None = None,
    ) -> tuple[PITRecord, ...]:
        """Return PIT records ``<= asof_ts`` for ``symbol``."""
        _require_nonempty_str(symbol, name="symbol")
        recs = self.records_by_symbol.get(symbol, ())
        if record_type is None:
            return recs
        _require_nonempty_str(record_type, name="record_type")
        return tuple(rec for rec in recs if rec.record_type == record_type)


class PITGateway:
    """Fail-closed Point-In-Time gateway enforcing ``available_ts <= asof_ts``.

    Requires an injected ``clock: Callable[[], datetime]`` (R9) and never
    reads wall-clock time. Supports an optional hard ceiling ``max_asof_ts``
    used by walk-forward folds to guarantee train-only isolation (R4).
    """

    def __init__(
        self,
        bars: Sequence[MarketBar],
        *,
        clock: Clock,
        records: Sequence[PITRecord] = (),
        universe: Sequence[UniverseMember] | None = None,
        max_asof_ts: TimestampInput | None = None,
    ) -> None:
        if not callable(clock):
            raise TypeError("clock must be a callable returning a UTC-aware datetime")
        raw_bars = validate_raw_bars(bars)
        if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
            raise TypeError("records must be a sequence of PITRecord")

        resolved_max: int | None = (
            None if max_asof_ts is None else to_utc_us(max_asof_ts, name="max_asof_ts")
        )

        grouped_bars: dict[str, list[MarketBar]] = {}
        for bar in raw_bars:
            grouped_bars.setdefault(bar.instrument_id, []).append(bar)

        indexed_bars: dict[str, tuple[MarketBar, ...]] = {}
        for sym in sorted(grouped_bars):
            sym_bars = sorted(
                grouped_bars[sym],
                key=lambda b: (b.bar_ts_open, b.bar_ts_close, b.available_ts),
            )
            seen_opens: set[int] = set()
            seen_closes: set[int] = set()
            for bar in sym_bars:
                if bar.bar_ts_open in seen_opens:
                    raise ValueError(
                        f"duplicate bar_ts_open={bar.bar_ts_open} for {sym}"
                    )
                if bar.bar_ts_close in seen_closes:
                    raise ValueError(
                        f"duplicate bar_ts_close={bar.bar_ts_close} for {sym}"
                    )
                seen_opens.add(bar.bar_ts_open)
                seen_closes.add(bar.bar_ts_close)
            indexed_bars[sym] = tuple(sym_bars)

        grouped_records: dict[str, list[PITRecord]] = {}
        for rec in records:
            if not isinstance(rec, PITRecord):
                raise TypeError("records must contain PITRecord instances")
            grouped_records.setdefault(rec.instrument_id, []).append(rec)

        indexed_records: dict[str, tuple[PITRecord, ...]] = {
            sym: tuple(
                sorted(
                    grouped_records[sym],
                    key=lambda r: (
                        r.effective_available_ts,
                        r.event_ts,
                        r.record_type,
                    ),
                )
            )
            for sym in sorted(grouped_records)
        }

        members: dict[str, UniverseMember] = {}
        if universe is not None:
            if isinstance(universe, (str, bytes)) or not isinstance(universe, Sequence):
                raise TypeError("universe must be a sequence of UniverseMember or None")
            for member in universe:
                if not isinstance(member, UniverseMember):
                    raise TypeError("universe must contain UniverseMember instances")
                if member.instrument_id in members:
                    raise ValueError(
                        f"duplicate UniverseMember for {member.instrument_id}"
                    )
                members[member.instrument_id] = member
        else:
            for sym, bars_tuple in indexed_bars.items():
                if bars_tuple:
                    first_avail = min(bar.available_ts for bar in bars_tuple)
                    members[sym] = UniverseMember(
                        instrument_id=sym,
                        listed_ts=first_avail,
                        delisted_ts=None,
                    )

        self._clock: Clock = clock
        self._max_asof_ts: int | None = resolved_max
        self._bars_by_symbol: Mapping[str, tuple[MarketBar, ...]] = MappingProxyType(
            indexed_bars
        )
        self._records_by_symbol: Mapping[str, tuple[PITRecord, ...]] = MappingProxyType(
            indexed_records
        )
        self._universe_members: Mapping[str, UniverseMember] = MappingProxyType(
            {sym: members[sym] for sym in sorted(members)}
        )

    @property
    def max_asof_ts(self) -> int | None:
        """Return the hard ``asof_ts`` ceiling in UTC microseconds, if any."""
        return self._max_asof_ts

    def current_asof_ts(self) -> int:
        """Read the injected clock and enforce ``max_asof_ts`` fail-closed."""
        now_dt = self._clock()
        if type(now_dt) is not datetime:
            raise TypeError("injected clock must return a UTC-aware datetime")
        now_us = datetime_to_utc_us(now_dt)
        if self._max_asof_ts is not None and now_us > self._max_asof_ts:
            raise LookAheadViolationError(
                f"look-ahead violation: clock asof_ts={now_us} exceeds "
                f"gateway max_asof_ts={self._max_asof_ts}"
            )
        return now_us

    def current_asof_dt(self) -> datetime:
        """Return ``current_asof_ts()`` as a UTC-aware ``datetime``."""
        return utc_us_to_datetime(self.current_asof_ts())

    def _resolve_asof(self, asof_ts: TimestampInput | None) -> int:
        clock_us = self.current_asof_ts()
        if asof_ts is None:
            return clock_us
        req_us = to_utc_us(asof_ts, name="asof_ts")
        if self._max_asof_ts is not None and req_us > self._max_asof_ts:
            raise LookAheadViolationError(
                f"look-ahead violation: requested asof_ts={req_us} exceeds "
                f"gateway max_asof_ts={self._max_asof_ts}"
            )
        if req_us > clock_us:
            raise LookAheadViolationError(
                f"look-ahead violation: requested asof_ts={req_us} exceeds "
                f"clock asof_ts={clock_us}"
            )
        return req_us

    def _filter_visible_bars(
        self,
        bars: tuple[MarketBar, ...],
        asof_us: int,
    ) -> tuple[MarketBar, ...]:
        """Return only bars strictly satisfying ``bar.available_ts <= asof_us``."""
        return tuple(bar for bar in bars if _is_pit_visible(bar.available_ts, asof_us))

    def _filter_visible_records(
        self,
        records: tuple[PITRecord, ...],
        asof_us: int,
    ) -> tuple[PITRecord, ...]:
        """Return only records strictly satisfying ``available_ts <= asof_us``."""
        return tuple(
            rec
            for rec in records
            if _is_pit_visible(rec.effective_available_ts, asof_us)
        )

    def get_universe(
        self,
        *,
        asof_ts: TimestampInput | None = None,
    ) -> tuple[str, ...]:
        """Return sorted active universe instrument ids as of ``asof_ts`` (R5)."""
        effective_asof = self._resolve_asof(asof_ts)
        return tuple(
            sym
            for sym, member in self._universe_members.items()
            if member.is_active(effective_asof)
        )

    def get_bar(
        self,
        symbol: str,
        ts: TimestampInput,
        *,
        asof_ts: TimestampInput | None = None,
    ) -> MarketBar | None:
        """Return raw bar for ``symbol`` at ``bar_ts_close == ts`` if available.

        Raises :class:`LookAheadViolationError` if ``ts > effective_asof``.
        """
        _require_nonempty_str(symbol, name="symbol")
        effective_asof = self._resolve_asof(asof_ts)
        ts_us = to_utc_us(ts, name="ts")
        if ts_us > effective_asof:
            raise LookAheadViolationError(
                f"look-ahead violation: get_bar({symbol!r}, ts={ts_us}) exceeds "
                f"asof_ts={effective_asof}"
            )
        visible = self._filter_visible_bars(
            self._bars_by_symbol.get(symbol, ()), effective_asof
        )
        for bar in visible:
            if bar.bar_ts_close == ts_us:
                return bar
        return None

    def get_bars(
        self,
        symbol: str,
        *,
        start_ts: TimestampInput | None = None,
        end_ts: TimestampInput | None = None,
        asof_ts: TimestampInput | None = None,
    ) -> tuple[MarketBar, ...]:
        """Return raw bars for ``symbol`` with ``available_ts <= effective_asof``.

        Raises :class:`LookAheadViolationError` if ``start_ts`` or ``end_ts``
        exceeds ``effective_asof``.
        """
        _require_nonempty_str(symbol, name="symbol")
        effective_asof = self._resolve_asof(asof_ts)
        start_us = None if start_ts is None else to_utc_us(start_ts, name="start_ts")
        end_us = None if end_ts is None else to_utc_us(end_ts, name="end_ts")
        if start_us is not None and start_us > effective_asof:
            raise LookAheadViolationError(
                f"look-ahead violation: start_ts={start_us} exceeds "
                f"asof_ts={effective_asof}"
            )
        if end_us is not None and end_us > effective_asof:
            raise LookAheadViolationError(
                f"look-ahead violation: end_ts={end_us} exceeds "
                f"asof_ts={effective_asof}"
            )
        if start_us is not None and end_us is not None and start_us > end_us:
            raise ValueError("start_ts must be <= end_ts")

        visible = self._filter_visible_bars(
            self._bars_by_symbol.get(symbol, ()), effective_asof
        )
        if start_us is None and end_us is None:
            return visible
        return tuple(
            bar
            for bar in visible
            if (start_us is None or bar.bar_ts_close >= start_us)
            and (end_us is None or bar.bar_ts_close <= end_us)
        )

    def get_latest_bar(
        self,
        symbol: str,
        *,
        asof_ts: TimestampInput | None = None,
    ) -> MarketBar | None:
        """Return the latest visible raw bar for ``symbol`` as of ``asof_ts``."""
        _require_nonempty_str(symbol, name="symbol")
        effective_asof = self._resolve_asof(asof_ts)
        visible = self._filter_visible_bars(
            self._bars_by_symbol.get(symbol, ()), effective_asof
        )
        return visible[-1] if visible else None

    def get_records(
        self,
        symbol: str | None = None,
        *,
        record_type: str | None = None,
        start_ts: TimestampInput | None = None,
        end_ts: TimestampInput | None = None,
        asof_ts: TimestampInput | None = None,
    ) -> tuple[PITRecord, ...]:
        """Return PIT records with ``available_ts <= effective_asof`` (R1, R2)."""
        if symbol is not None:
            _require_nonempty_str(symbol, name="symbol")
        if record_type is not None:
            _require_nonempty_str(record_type, name="record_type")
        effective_asof = self._resolve_asof(asof_ts)
        start_us = None if start_ts is None else to_utc_us(start_ts, name="start_ts")
        end_us = None if end_ts is None else to_utc_us(end_ts, name="end_ts")
        if start_us is not None and start_us > effective_asof:
            raise LookAheadViolationError(
                f"look-ahead violation: start_ts={start_us} exceeds "
                f"asof_ts={effective_asof}"
            )
        if end_us is not None and end_us > effective_asof:
            raise LookAheadViolationError(
                f"look-ahead violation: end_ts={end_us} exceeds "
                f"asof_ts={effective_asof}"
            )
        if start_us is not None and end_us is not None and start_us > end_us:
            raise ValueError("start_ts must be <= end_ts")

        if symbol is not None:
            source = self._records_by_symbol.get(symbol, ())
        else:
            combined: list[PITRecord] = []
            for sym_recs in self._records_by_symbol.values():
                combined.extend(sym_recs)
            combined.sort(
                key=lambda r: (
                    r.effective_available_ts,
                    r.event_ts,
                    r.instrument_id,
                    r.record_type,
                )
            )
            source = tuple(combined)

        visible = self._filter_visible_records(source, effective_asof)
        return tuple(
            rec
            for rec in visible
            if (record_type is None or rec.record_type == record_type)
            and (start_us is None or rec.event_ts >= start_us)
            and (end_us is None or rec.event_ts <= end_us)
        )

    def snapshot(
        self,
        *,
        asof_ts: TimestampInput | None = None,
    ) -> MarketSnapshot:
        """Build an immutable :class:`MarketSnapshot` restricted to ``<= asof_ts``."""
        effective_asof = self._resolve_asof(asof_ts)
        active_universe = tuple(
            sym
            for sym, member in self._universe_members.items()
            if member.is_active(effective_asof)
        )
        bars_map: dict[str, tuple[MarketBar, ...]] = {}
        latest_map: dict[str, MarketBar] = {}
        for sym, sym_bars in self._bars_by_symbol.items():
            visible = self._filter_visible_bars(sym_bars, effective_asof)
            if visible:
                bars_map[sym] = visible
                latest_map[sym] = visible[-1]

        records_map: dict[str, tuple[PITRecord, ...]] = {}
        for sym, sym_recs in self._records_by_symbol.items():
            visible_recs = self._filter_visible_records(sym_recs, effective_asof)
            if visible_recs:
                records_map[sym] = visible_recs

        return MarketSnapshot(
            asof_ts=effective_asof,
            universe=active_universe,
            bars_by_symbol=bars_map,
            latest_bars=latest_map,
            records_by_symbol=records_map,
        )

    def capped_at(
        self,
        max_asof_ts: TimestampInput,
        *,
        min_available_ts: TimestampInput | None = None,
        clock: Clock | None = None,
    ) -> PITGateway:
        """Return a narrower PITGateway capped at ``max_asof_ts`` (R4).

        Widening an existing ceiling raises :class:`LookAheadViolationError`.
        Bars, records, and future-listed universe members strictly past
        ``max_asof_ts`` are physically excluded from the returned gateway, and
        any future ``delisted_ts > max_asof_ts`` is masked to ``None``, in
        addition to enforcing the ceiling check.
        """
        cap_us = to_utc_us(max_asof_ts, name="max_asof_ts")
        if self._max_asof_ts is not None and cap_us > self._max_asof_ts:
            raise LookAheadViolationError(
                f"look-ahead violation: cannot widen max_asof_ts from "
                f"{self._max_asof_ts} to {cap_us}"
            )
        floor_us = (
            None
            if min_available_ts is None
            else to_utc_us(min_available_ts, name="min_available_ts")
        )
        if floor_us is not None and floor_us > cap_us:
            raise ValueError("min_available_ts must be <= max_asof_ts")

        filtered_bars: list[MarketBar] = []
        for sym_bars in self._bars_by_symbol.values():
            for bar in sym_bars:
                if bar.available_ts <= cap_us and (
                    floor_us is None or bar.available_ts >= floor_us
                ):
                    filtered_bars.append(bar)

        filtered_records: list[PITRecord] = []
        for sym_recs in self._records_by_symbol.values():
            for rec in sym_recs:
                if rec.effective_available_ts <= cap_us and (
                    floor_us is None or rec.effective_available_ts >= floor_us
                ):
                    filtered_records.append(rec)

        filtered_universe: list[UniverseMember] = []
        for member in self._universe_members.values():
            if member.listed_ts > cap_us:
                continue
            masked_delisted = (
                None
                if member.delisted_ts is None or member.delisted_ts > cap_us
                else member.delisted_ts
            )
            filtered_universe.append(
                UniverseMember(
                    instrument_id=member.instrument_id,
                    listed_ts=member.listed_ts,
                    delisted_ts=masked_delisted,
                )
            )

        resolved_clock = fixed_clock(cap_us) if clock is None else clock
        return PITGateway(
            filtered_bars,
            clock=resolved_clock,
            records=filtered_records,
            universe=tuple(filtered_universe),
            max_asof_ts=cap_us,
        )
