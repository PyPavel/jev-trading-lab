"""Knowledge-cutoff guard and pre/post-cutoff OOS splitter (P3-4: R7 / G5 / C1).

Enforces rule C1 for LLM candidates and literal G3 for non-LLM baselines:

- ``model_cutoff_date`` must be a UTC-aware ``datetime`` (zero offset), a
  calendar ``date``, or a strict ASCII ISO-8601 UTC date/timestamp string.
  Naive datetimes, non-UTC offsets, and missing cutoffs for LLM candidates
  are rejected fail-closed.
- Timestamps strictly greater than ``model_cutoff_date`` (``ts > cutoff``)
  are classified as ``post_cutoff``; timestamps at or before cutoff
  (``ts <= cutoff``) are classified as ``pre_cutoff``.
- A :class:`~jev_trading_lab.ledger.ClosedTrade` is strictly ``post_cutoff``
  iff ``trade.entry_ts > cutoff_ts_us`` (which implies ``exit_ts > cutoff_ts_us``).
  Trades entered at or before cutoff — including straddling trades that exit
  after cutoff — are assigned to the ``pre_cutoff`` slice fail-closed so
  pre-cutoff entry decisions can never be counted as post-cutoff GO evidence.
- **LLM candidates (C1):** GO evidence is accepted **only strictly post-cutoff**
  (``>= 100`` closed OOS trades AND ``>= 12`` full calendar months strictly
  after ``model_cutoff_date`` by default). Pre-cutoff data may only fail/kill
  a strategy (stress-test failure or pre-cutoff-only ``knowledge_leak``) and
  can never approve an LLM candidate.
- **Non-LLM / baselines (G3):** Require ``>= 100`` closed OOS trades AND
  ``>= 2`` full calendar years span covering calendar year ``2022`` by default.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final, Literal

from jev_trading_lab import metrics as lab_metrics
from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import (
    datetime_to_utc_us,
    utc_us_to_datetime,
    validate_utc_us,
)
from jev_trading_lab.ledger import ClosedTrade

CutoffRegime = Literal["pre_cutoff", "mixed", "post_cutoff"]
CutoffVerdict = Literal["GO", "NO_GO"]
CutoffDateInput = datetime | date | str
TimestampLike = datetime | date | str | int

DEFAULT_LLM_MIN_POST_CUTOFF_TRADES: Final[int] = 100
DEFAULT_LLM_MIN_POST_CUTOFF_MONTHS: Final[int] = 12
DEFAULT_BASELINE_MIN_TRADES: Final[int] = 100
DEFAULT_BASELINE_MIN_YEARS: Final[int] = 2
DEFAULT_BASELINE_REQUIRED_YEAR: Final[int] = 2022

REASON_OK: Final[str] = "ok"
REASON_KNOWLEDGE_LEAK: Final[str] = "knowledge_leak"
REASON_PRE_CUTOFF_STRESS_FAILED: Final[str] = "pre_cutoff_stress_failed"
REASON_INSUFFICIENT_POST_CUTOFF_TRADES: Final[str] = "insufficient_post_cutoff_trades"
REASON_INSUFFICIENT_POST_CUTOFF_MONTHS: Final[str] = "insufficient_post_cutoff_months"
REASON_INSUFFICIENT_TRADES: Final[str] = "insufficient_trades"
REASON_INSUFFICIENT_SPAN_YEARS: Final[str] = "insufficient_span_years"
REASON_MISSING_REQUIRED_YEAR: Final[str] = "missing_required_year"

_ISO_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_ISO_DATETIME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T"
    r"[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})\Z"
)
_ISO_NAIVE_DATETIME_RE: Final[re.Pattern[str]] = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?\Z"
)


def _require_int(value: object, *, name: str, minimum: int) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if value < minimum:
        raise ValueError(f"{name} must be >= {minimum}")
    return value


def _require_bool(value: object, *, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _parse_utc_datetime_from_str(value: str, *, name: str) -> datetime:
    if not value or not value.isascii() or value != value.strip():
        raise ValueError(
            f"{name} must be a strict ASCII ISO-8601 UTC date or timestamp"
        )
    if "\x00" in value or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(f"{name} must not contain control characters")
    if _ISO_DATE_RE.fullmatch(value) is not None:
        parsed_date = date.fromisoformat(value)
        return datetime(
            parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=UTC
        )
    if _ISO_NAIVE_DATETIME_RE.fullmatch(value) is not None:
        raise ValueError(f"{name} must be UTC-aware (explicit Z or +00:00 offset)")
    if _ISO_DATETIME_RE.fullmatch(value) is None:
        raise ValueError(
            f"{name} must be a strict ISO-8601 UTC date (YYYY-MM-DD) or "
            "timestamp (YYYY-MM-DDTHH:MM:SSZ)"
        )
    iso_text = f"{value[:-1]}+00:00" if value.endswith("Z") else value
    parsed_dt = datetime.fromisoformat(iso_text)
    if parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
        raise ValueError(f"{name} must be UTC-aware")
    if parsed_dt.utcoffset() != timedelta(0):
        raise ValueError(f"{name} must have UTC offset zero")
    return utc_us_to_datetime(datetime_to_utc_us(parsed_dt))


def validate_model_cutoff_date(
    value: object,
    *,
    required: bool = False,
    name: str = "model_cutoff_date",
) -> datetime | None:
    """Validate and normalize ``model_cutoff_date`` to a UTC-aware ``datetime``.

    Accepts a UTC-aware ``datetime`` (offset zero), a calendar ``date``
    (normalized to ``00:00:00Z``), or a strict ISO-8601 UTC date/timestamp
    string. Rejects naive datetimes, non-UTC offsets, malformed strings, and
    non-date/datetime/str types fail-closed.
    """
    _require_bool(required, name="required")
    if value is None:
        if required:
            raise ValueError(f"{name} is required for LLM candidates")
        return None
    if type(value) is datetime:
        return utc_us_to_datetime(datetime_to_utc_us(value))
    if type(value) is date:
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if type(value) is str:
        return _parse_utc_datetime_from_str(value, name=name)
    raise TypeError(
        f"{name} must be a UTC-aware datetime, date, or strict ISO-8601 UTC str"
    )


def format_cutoff_date_utc(dt: datetime) -> str:
    """Format a validated UTC-aware ``datetime`` as canonical ISO-8601 UTC."""
    us = datetime_to_utc_us(dt)
    normalized = utc_us_to_datetime(us)
    if (
        normalized.hour == 0
        and normalized.minute == 0
        and normalized.second == 0
        and normalized.microsecond == 0
    ):
        return normalized.date().isoformat()
    text = normalized.isoformat()
    if text.endswith("+00:00"):
        return f"{text[:-6]}Z"
    return text


def _to_utc_us_strict(value: object, *, name: str) -> int:
    if type(value) is int:
        return validate_utc_us(value)
    if type(value) is datetime:
        return datetime_to_utc_us(value)
    if type(value) is date:
        return datetime_to_utc_us(
            datetime(value.year, value.month, value.day, tzinfo=UTC)
        )
    if type(value) is str:
        return datetime_to_utc_us(_parse_utc_datetime_from_str(value, name=name))
    raise TypeError(
        f"{name} must be a UTC-aware datetime, date, ISO-8601 UTC str, "
        "or built-in int UTC microseconds"
    )


def _add_months(dt: datetime, months: int) -> datetime:
    total_months = (dt.year * 12 + (dt.month - 1)) + months
    year, zero_month = divmod(total_months, 12)
    month = zero_month + 1
    last_day = calendar.monthrange(year, month)[1]
    day = min(dt.day, last_day)
    return dt.replace(year=year, month=month, day=day)


def _full_calendar_months(start_dt: datetime, end_dt: datetime) -> int:
    """Return the exact count of completed calendar months from start to end."""
    if end_dt <= start_dt:
        return 0
    approx = (end_dt.year - start_dt.year) * 12 + (end_dt.month - start_dt.month)
    months = max(0, approx)
    while months > 0 and _add_months(start_dt, months) > end_dt:
        months -= 1
    while _add_months(start_dt, months + 1) <= end_dt:
        months += 1
    return months


def _window_covers_calendar_year(
    window_start: datetime,
    window_end: datetime,
    year: int,
) -> bool:
    """Return whether ``[window_start, window_end]`` covers calendar ``year``.

    Uses first/last trading-week bounds (``<= YYYY-01-07T23:59:59.999999Z``
    through ``>= YYYY-12-25T00:00:00Z``) so exchange calendars whose first/last
    sessions fall on Jan 2-4 / Dec 29-31 qualify while partial-year overlaps
    fail closed.
    """
    first_week_ceiling = datetime(year, 1, 7, 23, 59, 59, 999_999, tzinfo=UTC)
    last_week_floor = datetime(year, 12, 25, 0, 0, 0, tzinfo=UTC)
    return window_start <= first_week_ceiling and window_end >= last_week_floor


@dataclass(frozen=True, slots=True)
class CutoffGuardConfig:
    """Immutable configuration for rule C1 (LLM) and G3 (baseline) sample guards."""

    llm_min_post_cutoff_trades: int = DEFAULT_LLM_MIN_POST_CUTOFF_TRADES
    llm_min_post_cutoff_months: int = DEFAULT_LLM_MIN_POST_CUTOFF_MONTHS
    baseline_min_trades: int = DEFAULT_BASELINE_MIN_TRADES
    baseline_min_years: int = DEFAULT_BASELINE_MIN_YEARS
    baseline_required_year: int = DEFAULT_BASELINE_REQUIRED_YEAR

    def __post_init__(self) -> None:
        _require_int(
            self.llm_min_post_cutoff_trades,
            name="llm_min_post_cutoff_trades",
            minimum=DEFAULT_LLM_MIN_POST_CUTOFF_TRADES,
        )
        _require_int(
            self.llm_min_post_cutoff_months,
            name="llm_min_post_cutoff_months",
            minimum=DEFAULT_LLM_MIN_POST_CUTOFF_MONTHS,
        )
        _require_int(
            self.baseline_min_trades,
            name="baseline_min_trades",
            minimum=DEFAULT_BASELINE_MIN_TRADES,
        )
        _require_int(
            self.baseline_min_years,
            name="baseline_min_years",
            minimum=DEFAULT_BASELINE_MIN_YEARS,
        )
        year = _require_int(
            self.baseline_required_year,
            name="baseline_required_year",
            minimum=1900,
        )
        if year != DEFAULT_BASELINE_REQUIRED_YEAR:
            raise ValueError(
                "baseline_required_year cannot weaken frozen v1 G3 default "
                f"({DEFAULT_BASELINE_REQUIRED_YEAR})"
            )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "baseline_min_trades": self.baseline_min_trades,
            "baseline_min_years": self.baseline_min_years,
            "baseline_required_year": self.baseline_required_year,
            "llm_min_post_cutoff_months": self.llm_min_post_cutoff_months,
            "llm_min_post_cutoff_trades": self.llm_min_post_cutoff_trades,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("cutoff_guard_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class CutoffSliceMetrics:
    """Deterministic integer-micros summary for a pre- or post-cutoff trade slice."""

    trade_count: int
    winning_trades: int
    losing_trades: int
    breakeven_trades: int
    realized_pnl_micros: int
    gross_realized_pnl_micros: int
    fees_micros: int
    hit_rate: Decimal | None

    def __post_init__(self) -> None:
        total = _require_int(self.trade_count, name="trade_count", minimum=0)
        wins = _require_int(self.winning_trades, name="winning_trades", minimum=0)
        losses = _require_int(self.losing_trades, name="losing_trades", minimum=0)
        even = _require_int(self.breakeven_trades, name="breakeven_trades", minimum=0)
        if wins + losses + even != total:
            raise ValueError(
                "winning_trades + losing_trades + breakeven_trades must equal "
                "trade_count"
            )
        if type(self.realized_pnl_micros) is not int:
            raise TypeError("realized_pnl_micros must be a built-in int")
        if type(self.gross_realized_pnl_micros) is not int:
            raise TypeError("gross_realized_pnl_micros must be a built-in int")
        _require_int(self.fees_micros, name="fees_micros", minimum=0)
        if total == 0:
            if self.hit_rate is not None:
                raise ValueError("hit_rate must be None when trade_count == 0")
        else:
            if type(self.hit_rate) is not Decimal or not self.hit_rate.is_finite():
                raise TypeError("hit_rate must be a finite Decimal")

    @property
    def has_positive_edge(self) -> bool:
        """Return ``True`` iff this slice has trades and strictly positive net PnL."""
        return self.trade_count > 0 and self.realized_pnl_micros > 0

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "breakeven_trades": self.breakeven_trades,
            "fees_micros": self.fees_micros,
            "gross_realized_pnl_micros": self.gross_realized_pnl_micros,
            "has_positive_edge": self.has_positive_edge,
            "hit_rate": None if self.hit_rate is None else str(self.hit_rate),
            "losing_trades": self.losing_trades,
            "realized_pnl_micros": self.realized_pnl_micros,
            "trade_count": self.trade_count,
            "winning_trades": self.winning_trades,
        }


def _validate_trades_sequence(
    trades: Sequence[ClosedTrade],
    *,
    window_start_us: int | None = None,
    window_end_us: int | None = None,
) -> None:
    if isinstance(trades, (str, bytes)) or not isinstance(trades, Sequence):
        raise TypeError("trades must be a sequence of ClosedTrade")
    seen_trade_ids: set[str] = set()
    for trade in trades:
        if not isinstance(trade, ClosedTrade):
            raise TypeError("trades must contain ClosedTrade instances")
        if trade.trade_id in seen_trade_ids:
            raise ValueError(f"duplicate trade_id: {trade.trade_id!r}")
        seen_trade_ids.add(trade.trade_id)
        if window_start_us is not None and trade.entry_ts < window_start_us:
            raise ValueError(
                f"trade {trade.trade_id!r} entry_ts ({trade.entry_ts}) is before "
                f"window_start ({window_start_us})"
            )
        if window_end_us is not None and trade.exit_ts > window_end_us:
            raise ValueError(
                f"trade {trade.trade_id!r} exit_ts ({trade.exit_ts}) is after "
                f"window_end ({window_end_us})"
            )


def compute_slice_metrics(trades: Sequence[ClosedTrade]) -> CutoffSliceMetrics:
    """Compute exact integer-micros summary metrics for a slice of closed trades."""
    _validate_trades_sequence(trades)
    wins = 0
    losses = 0
    even = 0
    realized = 0
    gross = 0
    fees = 0
    for trade in trades:
        if trade.realized_pnl_micros > 0:
            wins += 1
        elif trade.realized_pnl_micros < 0:
            losses += 1
        else:
            even += 1
        realized += trade.realized_pnl_micros
        gross += trade.gross_realized_pnl_micros
        fees += trade.fees_micros
    total = len(trades)
    rate = lab_metrics.hit_rate(wins, total) if total > 0 else None
    return CutoffSliceMetrics(
        trade_count=total,
        winning_trades=wins,
        losing_trades=losses,
        breakeven_trades=even,
        realized_pnl_micros=realized,
        gross_realized_pnl_micros=gross,
        fees_micros=fees,
        hit_rate=rate,
    )


@dataclass(frozen=True, slots=True)
class CutoffTradeSplit:
    """Clean pre-cutoff vs strictly post-cutoff partition of closed OOS trades."""

    model_cutoff_date: datetime
    cutoff_ts_us: int
    regime: CutoffRegime | None
    pre_cutoff_trades: tuple[ClosedTrade, ...]
    post_cutoff_trades: tuple[ClosedTrade, ...]
    straddling_trade_count: int
    pre_cutoff_metrics: CutoffSliceMetrics
    post_cutoff_metrics: CutoffSliceMetrics

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "cutoff_ts_us": self.cutoff_ts_us,
            "model_cutoff_date": format_cutoff_date_utc(self.model_cutoff_date),
            "post_cutoff_metrics": self.post_cutoff_metrics.to_canonical(),
            "post_cutoff_trade_ids": [t.trade_id for t in self.post_cutoff_trades],
            "pre_cutoff_metrics": self.pre_cutoff_metrics.to_canonical(),
            "pre_cutoff_trade_ids": [t.trade_id for t in self.pre_cutoff_trades],
            "regime": self.regime,
            "straddling_trade_count": self.straddling_trade_count,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("cutoff_trade_split", self.to_canonical())


def classify_cutoff_window(
    window_start: TimestampLike,
    window_end: TimestampLike,
    model_cutoff_date: CutoffDateInput,
) -> CutoffRegime:
    """Classify an OOS window ``[window_start, window_end]`` vs ``model_cutoff_date``.

    - ``window_end <= cutoff`` -> ``"pre_cutoff"``
    - ``window_start > cutoff`` -> ``"post_cutoff"``
    - ``window_start <= cutoff < window_end`` -> ``"mixed"``
    """
    cutoff_dt = validate_model_cutoff_date(model_cutoff_date, required=True)
    assert cutoff_dt is not None
    cutoff_us = datetime_to_utc_us(cutoff_dt)
    start_us = _to_utc_us_strict(window_start, name="window_start")
    end_us = _to_utc_us_strict(window_end, name="window_end")
    if end_us < start_us:
        raise ValueError("window_end must be >= window_start")
    if end_us <= cutoff_us:
        return "pre_cutoff"
    if start_us > cutoff_us:
        return "post_cutoff"
    return "mixed"


def classify_cutoff_timestamps(
    timestamps: Sequence[TimestampLike],
    model_cutoff_date: CutoffDateInput,
) -> CutoffRegime:
    """Classify a non-empty sequence of timestamps relative to ``model_cutoff_date``."""
    if isinstance(timestamps, (str, bytes)) or not isinstance(timestamps, Sequence):
        raise TypeError("timestamps must be a sequence of timestamps")
    if len(timestamps) == 0:
        raise ValueError("timestamps must be non-empty")
    cutoff_dt = validate_model_cutoff_date(model_cutoff_date, required=True)
    assert cutoff_dt is not None
    cutoff_us = datetime_to_utc_us(cutoff_dt)
    has_pre = False
    has_post = False
    for raw_ts in timestamps:
        ts_us = _to_utc_us_strict(raw_ts, name="timestamp")
        if ts_us > cutoff_us:
            has_post = True
        else:
            has_pre = True
        if has_pre and has_post:
            return "mixed"
    return "post_cutoff" if has_post else "pre_cutoff"


def split_items_by_cutoff[T](
    items: Sequence[T],
    model_cutoff_date: CutoffDateInput,
    *,
    timestamp_fn: Callable[[T], TimestampLike],
) -> tuple[tuple[T, ...], tuple[T, ...]]:
    """Split arbitrary timestamped items into ``(pre_cutoff, post_cutoff)`` tuples.

    Items with ``timestamp <= cutoff`` go to ``pre_cutoff``; items with
    ``timestamp > cutoff`` go strictly to ``post_cutoff``.
    """
    if isinstance(items, (str, bytes)) or not isinstance(items, Sequence):
        raise TypeError("items must be a sequence")
    if not callable(timestamp_fn):
        raise TypeError("timestamp_fn must be callable")
    cutoff_dt = validate_model_cutoff_date(model_cutoff_date, required=True)
    assert cutoff_dt is not None
    cutoff_us = datetime_to_utc_us(cutoff_dt)
    pre: list[T] = []
    post: list[T] = []
    for item in items:
        ts_us = _to_utc_us_strict(timestamp_fn(item), name="item timestamp")
        if ts_us > cutoff_us:
            post.append(item)
        else:
            pre.append(item)
    return tuple(pre), tuple(post)


def split_trades_by_cutoff(
    trades: Sequence[ClosedTrade],
    model_cutoff_date: CutoffDateInput,
) -> CutoffTradeSplit:
    """Partition closed OOS trades into ``pre_cutoff`` vs strictly ``post_cutoff``.

    A trade is strictly ``post_cutoff`` iff ``entry_ts > cutoff_ts_us`` (which
    also guarantees ``exit_ts > cutoff_ts_us``). Trades entered on or before
    cutoff (including straddling trades that exit after cutoff) are routed to
    ``pre_cutoff_trades`` fail-closed.
    """
    _validate_trades_sequence(trades)
    cutoff_dt = validate_model_cutoff_date(model_cutoff_date, required=True)
    assert cutoff_dt is not None
    cutoff_us = datetime_to_utc_us(cutoff_dt)

    pre: list[ClosedTrade] = []
    post: list[ClosedTrade] = []
    straddling = 0
    for trade in trades:
        if trade.entry_ts > cutoff_us:
            post.append(trade)
        else:
            pre.append(trade)
            if trade.exit_ts > cutoff_us:
                straddling += 1

    regime: CutoffRegime | None
    if not trades:
        regime = None
    elif not post and straddling == 0:
        regime = "pre_cutoff"
    elif not pre:
        regime = "post_cutoff"
    else:
        regime = "mixed"

    pre_tuple = tuple(pre)
    post_tuple = tuple(post)
    return CutoffTradeSplit(
        model_cutoff_date=cutoff_dt,
        cutoff_ts_us=cutoff_us,
        regime=regime,
        pre_cutoff_trades=pre_tuple,
        post_cutoff_trades=post_tuple,
        straddling_trade_count=straddling,
        pre_cutoff_metrics=compute_slice_metrics(pre_tuple),
        post_cutoff_metrics=compute_slice_metrics(post_tuple),
    )


@dataclass(frozen=True, slots=True)
class CutoffGuardResult:
    """Frozen deterministic outcome of rule C1 (LLM) or G3 (baseline) evaluation."""

    passed: bool
    verdict: CutoffVerdict
    is_llm: bool
    regime: CutoffRegime | None
    reason: str
    reason_codes: tuple[str, ...]
    model_cutoff_date: datetime | None
    window_start: datetime
    window_end: datetime
    total_trades: int
    pre_cutoff_trades: int
    post_cutoff_trades: int
    straddling_trades: int
    total_span_months: int
    total_span_years: int
    post_cutoff_months: int
    includes_required_year: bool
    pre_cutoff_metrics: CutoffSliceMetrics | None
    post_cutoff_metrics: CutoffSliceMetrics | None
    config: CutoffGuardConfig

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "config": self.config.to_canonical(),
            "includes_required_year": self.includes_required_year,
            "is_llm": self.is_llm,
            "model_cutoff_date": (
                None
                if self.model_cutoff_date is None
                else format_cutoff_date_utc(self.model_cutoff_date)
            ),
            "passed": self.passed,
            "post_cutoff_metrics": (
                None
                if self.post_cutoff_metrics is None
                else self.post_cutoff_metrics.to_canonical()
            ),
            "post_cutoff_months": self.post_cutoff_months,
            "post_cutoff_trades": self.post_cutoff_trades,
            "pre_cutoff_metrics": (
                None
                if self.pre_cutoff_metrics is None
                else self.pre_cutoff_metrics.to_canonical()
            ),
            "pre_cutoff_trades": self.pre_cutoff_trades,
            "reason": self.reason,
            "reason_codes": list(self.reason_codes),
            "regime": self.regime,
            "straddling_trades": self.straddling_trades,
            "total_span_months": self.total_span_months,
            "total_span_years": self.total_span_years,
            "total_trades": self.total_trades,
            "verdict": self.verdict,
            "window_end": format_cutoff_date_utc(self.window_end),
            "window_start": format_cutoff_date_utc(self.window_start),
        }

    def canonical_hash(self) -> str:
        return canonical_hash("cutoff_guard_result", self.to_canonical())


def evaluate_cutoff_guard(
    *,
    is_llm: bool,
    window_start: TimestampLike,
    window_end: TimestampLike,
    trades: Sequence[ClosedTrade] = (),
    model_cutoff_date: CutoffDateInput | None = None,
    config: CutoffGuardConfig | None = None,
    pre_cutoff_stress_passed: bool = True,
    pre_cutoff_edge_positive: bool | None = None,
    post_cutoff_edge_positive: bool | None = None,
) -> CutoffGuardResult:
    """Evaluate rule C1 (for LLM candidates) or literal G3 (for baselines).

    Parameters
    ----------
    is_llm:
        ``True`` for LLM candidates (enforces C1 strictly post-cutoff);
        ``False`` for non-LLM strategies / baselines (enforces literal G3).
    window_start, window_end:
        UTC-aware timestamps (or dates / ISO-8601 UTC strings / UTC us ints)
        bounding the OOS evaluation window.
    trades:
        Closed OOS round-trip trades (:class:`~jev_trading_lab.ledger.ClosedTrade`).
    model_cutoff_date:
        Model knowledge cutoff date/timestamp. **Required** when ``is_llm=True``;
        optional when ``is_llm=False``.
    config:
        Optional :class:`CutoffGuardConfig` overriding v1 thresholds.
    pre_cutoff_stress_passed:
        For LLM candidates, set ``False`` when pre-cutoff stress testing (e.g.
        G4 drawdown or risk stress checks) kills the strategy. Pre-cutoff data
        can only kill — never approve — an LLM candidate.
    pre_cutoff_edge_positive, post_cutoff_edge_positive:
        Optional explicit boolean overrides indicating whether pre-cutoff and
        post-cutoff slices exhibit positive edge (e.g. excess return > 0). When
        omitted, derived from each slice's exact integer-micros realized PnL.
    """
    _require_bool(is_llm, name="is_llm")
    _require_bool(pre_cutoff_stress_passed, name="pre_cutoff_stress_passed")
    if pre_cutoff_edge_positive is not None:
        _require_bool(pre_cutoff_edge_positive, name="pre_cutoff_edge_positive")
    if post_cutoff_edge_positive is not None:
        _require_bool(post_cutoff_edge_positive, name="post_cutoff_edge_positive")
    if isinstance(trades, (str, bytes)) or not isinstance(trades, Sequence):
        raise TypeError("trades must be a sequence of ClosedTrade")

    if config is None:
        cfg = CutoffGuardConfig()
    elif isinstance(config, CutoffGuardConfig):
        cfg = config
    else:
        raise TypeError("config must be a CutoffGuardConfig or None")

    start_us = _to_utc_us_strict(window_start, name="window_start")
    end_us = _to_utc_us_strict(window_end, name="window_end")
    if end_us < start_us:
        raise ValueError("window_end must be >= window_start")
    start_dt = utc_us_to_datetime(start_us)
    end_dt = utc_us_to_datetime(end_us)

    _validate_trades_sequence(
        trades,
        window_start_us=start_us,
        window_end_us=end_us,
    )

    cutoff_dt = validate_model_cutoff_date(model_cutoff_date, required=is_llm)

    total_trades = len(trades)
    total_span_months = _full_calendar_months(start_dt, end_dt)
    total_span_years = total_span_months // 12
    includes_required_year = _window_covers_calendar_year(
        start_dt, end_dt, cfg.baseline_required_year
    )

    regime: CutoffRegime | None = None
    post_cutoff_months = 0
    pre_count = 0
    post_count = 0
    straddling_count = 0
    pre_metrics: CutoffSliceMetrics | None = None
    post_metrics: CutoffSliceMetrics | None = None

    if cutoff_dt is not None:
        cutoff_us = datetime_to_utc_us(cutoff_dt)
        window_regime = classify_cutoff_window(start_dt, end_dt, cutoff_dt)
        split = split_trades_by_cutoff(trades, cutoff_dt)
        pre_count = split.pre_cutoff_metrics.trade_count
        post_count = split.post_cutoff_metrics.trade_count
        straddling_count = split.straddling_trade_count
        pre_metrics = split.pre_cutoff_metrics
        post_metrics = split.post_cutoff_metrics

        # Fail-closed regime combination across both window bounds and trades.
        if split.regime is None or split.regime == window_regime:
            regime = window_regime
        else:
            regime = "mixed"

        if end_us > cutoff_us:
            post_start_dt = utc_us_to_datetime(max(start_us, cutoff_us))
            post_cutoff_months = _full_calendar_months(post_start_dt, end_dt)
        else:
            post_cutoff_months = 0

    reason_codes: list[str] = []

    if is_llm:
        assert cutoff_dt is not None
        assert pre_metrics is not None
        assert post_metrics is not None

        if not pre_cutoff_stress_passed:
            reason_codes.append(REASON_PRE_CUTOFF_STRESS_FAILED)

        pre_has_edge = (
            pre_cutoff_edge_positive
            if pre_cutoff_edge_positive is not None
            else pre_metrics.has_positive_edge
        )
        post_has_edge = (
            post_cutoff_edge_positive
            if post_cutoff_edge_positive is not None
            else post_metrics.has_positive_edge
        )

        # Rule C1: pre-cutoff-only edge is flagged NO_GO (knowledge_leak), and
        # pre-cutoff performance can never approve an LLM candidate.
        if regime == "pre_cutoff":
            reason_codes.append(REASON_KNOWLEDGE_LEAK)
        elif pre_has_edge and (
            post_count == 0
            or post_cutoff_edge_positive is False
            or (
                post_cutoff_edge_positive is None
                and post_count > 0
                and not post_has_edge
            )
        ):
            reason_codes.append(REASON_KNOWLEDGE_LEAK)

        if post_count < cfg.llm_min_post_cutoff_trades:
            reason_codes.append(REASON_INSUFFICIENT_POST_CUTOFF_TRADES)
        if post_cutoff_months < cfg.llm_min_post_cutoff_months:
            reason_codes.append(REASON_INSUFFICIENT_POST_CUTOFF_MONTHS)
    else:
        if total_trades < cfg.baseline_min_trades:
            reason_codes.append(REASON_INSUFFICIENT_TRADES)
        if total_span_years < cfg.baseline_min_years:
            reason_codes.append(REASON_INSUFFICIENT_SPAN_YEARS)
        if not includes_required_year:
            reason_codes.append(REASON_MISSING_REQUIRED_YEAR)

    passed = len(reason_codes) == 0
    verdict: CutoffVerdict = "GO" if passed else "NO_GO"
    reason = REASON_OK if passed else ",".join(reason_codes)

    return CutoffGuardResult(
        passed=passed,
        verdict=verdict,
        is_llm=is_llm,
        regime=regime,
        reason=reason,
        reason_codes=tuple(reason_codes),
        model_cutoff_date=cutoff_dt,
        window_start=start_dt,
        window_end=end_dt,
        total_trades=total_trades,
        pre_cutoff_trades=pre_count,
        post_cutoff_trades=post_count,
        straddling_trades=straddling_count,
        total_span_months=total_span_months,
        total_span_years=total_span_years,
        post_cutoff_months=post_cutoff_months,
        includes_required_year=includes_required_year,
        pre_cutoff_metrics=pre_metrics,
        post_cutoff_metrics=post_metrics,
        config=cfg,
    )
