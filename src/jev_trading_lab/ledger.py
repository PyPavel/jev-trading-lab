"""Deterministic integer-micros portfolio ledger (P2-2a + P2-2b + P2-2c).

All monetary amounts, quantities, rates, and timestamps use strict built-in
``int`` arithmetic (zero ``float`` or ``Decimal`` in ledger state or hashed
events):

- Money: integer micros (``1 USD = 1_000_000``).
- Quantities: integer micro-units (``1 share = 1_000_000``).
- Ratios / bps: integer ppm (``1.0 = 1_000_000``, ``1 bps = 100 ppm``).
- Timestamps: UTC integer microseconds since Unix epoch (``core/time.py``).

Scope covers P2-2a core accounting, P2-2b exit & execution mechanics, and
P2-2c corporate actions & delisting:
- Raw-only (unadjusted) bar enforcement rejecting split/dividend-adjusted
  inputs fail-closed (T9).
- Next-open market fills (T2) with multi-phase cross-symbol ``process_bars()``
  (Phase 0: corporate actions & pending dividend settlement at open;
  Phase 1a: open SELL fills across all symbols; Phase 1b: open BUY fills;
  Phase 2: intraday stop checks; Phase 3: end-of-bar remainder cancellations,
  close marks, close-time delisting/dividend settlement, and horizon exits).
- Splits (forward/reverse with exact integer ratios, cash-in-lieu for
  fractional remainders, proportional basis removal, and stop/mark/order
  rescaling), cash dividends (ex-date default or optional pay-date receivable
  timing), delisting forced exits with configurable haircut & sensitivity
  analysis, unmodelled corporate actions, and universe survivorship checks
  (T8, T9).
- Adverse spread, slippage, and integer linear market impact (``CostModel``),
  plus conservative round-up fees (T5).
- Signal exits, intraday stops (including gap-down at open), horizon exits
  with deterministic ``event_seq`` deduplication, participation-cap partial
  fills with DAY cancel or ``carry_bars`` re-queue, closed round-trip trade
  tracking (G3), end-of-run unrealized marking, and non-mutating forced
  liquidation sensitivity.
- Exact zero-tolerance net and gross conservation identities (T6) and
  deeply immutable, canonical-hashable deterministic event logging.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal

from jev_trading_lab.core.ids import (
    CanonicalValue,
    canonical_hash,
    canonical_json_bytes,
)
from jev_trading_lab.core.time import validate_utc_us

MICRO: Final[int] = 1_000_000
MIN_INT64: Final[int] = -(2**63)
MAX_INT64: Final[int] = 2**63 - 1
TWO_YEARS_US: Final[int] = 2 * 365 * 86_400 * MICRO

Side = Literal["BUY", "SELL"]
OrderType = Literal["MKT_NEXT_OPEN"]
ExitReason = Literal["signal", "stop", "horizon", "delisted"]
TimeInForce = Literal["DAY", "CARRY"]
Liquidity = Literal["taker", "maker"]
RoundingMode = Literal["ceil"]
PriceAdjustment = Literal["raw"]
DividendCreditTiming = Literal["ex_date", "pay_date"]
LedgerEventType = Literal[
    "ORDER_ACCEPTED",
    "ORDER_REJECTED",
    "ORDER_CANCELLED",
    "ORDER_CARRIED",
    "FILL",
    "STOP_UPDATED",
    "BAR_MARKED",
    "LLM_COST",
    "CORPORATE_ACTION_SPLIT",
    "CORPORATE_ACTION_DIVIDEND",
    "CORPORATE_ACTION_DELISTING",
    "UNMODELLED_CORPORATE_ACTION",
]

type FrozenPayloadValue = (
    None
    | bool
    | int
    | str
    | tuple[FrozenPayloadValue, ...]
    | Mapping[str, FrozenPayloadValue]
)
type PayloadInput = (
    None
    | bool
    | int
    | str
    | Sequence[PayloadInput]
    | set[PayloadInput]
    | frozenset[PayloadInput]
    | Mapping[str, PayloadInput]
)

_VALID_SIDES: Final[frozenset[str]] = frozenset({"BUY", "SELL"})
_VALID_ORDER_TYPES: Final[frozenset[str]] = frozenset({"MKT_NEXT_OPEN"})
_VALID_EXIT_REASONS: Final[frozenset[str]] = frozenset(
    {"signal", "stop", "horizon", "delisted"}
)
_VALID_TIFS: Final[frozenset[str]] = frozenset({"DAY", "CARRY"})
_VALID_LIQUIDITIES: Final[frozenset[str]] = frozenset({"taker", "maker"})
_VALID_ROUNDING_MODES: Final[frozenset[str]] = frozenset({"ceil"})
_VALID_PRICE_ADJUSTMENTS: Final[frozenset[str]] = frozenset({"raw"})
_VALID_DIVIDEND_CREDIT_TIMINGS: Final[frozenset[str]] = frozenset(
    {"ex_date", "pay_date"}
)
_VALID_EVENT_TYPES: Final[frozenset[str]] = frozenset(
    {
        "ORDER_ACCEPTED",
        "ORDER_REJECTED",
        "ORDER_CANCELLED",
        "ORDER_CARRIED",
        "FILL",
        "STOP_UPDATED",
        "BAR_MARKED",
        "LLM_COST",
        "CORPORATE_ACTION_SPLIT",
        "CORPORATE_ACTION_DIVIDEND",
        "CORPORATE_ACTION_DELISTING",
        "UNMODELLED_CORPORATE_ACTION",
    }
)


class ConservationError(RuntimeError):
    """Raised when an exact micro-level ledger conservation identity fails."""


def _require_int(
    value: object,
    *,
    name: str,
    minimum: int = MIN_INT64,
    maximum: int = MAX_INT64,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _require_nonempty_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value.strip() == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string without NUL bytes")
    return value


def _require_str(value: object, *, name: str) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if "\x00" in value:
        raise ValueError(f"{name} must not contain NUL bytes")
    return value


def _require_bool(value: object, *, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _require_choice(value: object, *, name: str, allowed: frozenset[str]) -> str:
    if type(value) is not str:
        raise TypeError(f"{name} must be a str")
    if value not in allowed:
        choices = ", ".join(sorted(allowed))
        raise ValueError(f"{name} must be one of: {choices}")
    return value


def _require_ts(value: object, *, name: str) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int timestamp in UTC microseconds")
    return validate_utc_us(value)


def ceil_div(numerator: int, denominator: int) -> int:
    """Return exact ceiling of ``numerator / denominator`` for non-negative integer."""
    if type(numerator) is not int or type(denominator) is not int:
        raise TypeError("ceil_div requires built-in int arguments")
    if numerator < 0:
        raise ValueError("numerator must be non-negative")
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    return (numerator + denominator - 1) // denominator


def round_half_to_even(numerator: int, denominator: int) -> int:
    """Return exact half-to-even integer quotient of ``numerator / denominator``."""
    if type(numerator) is not int or type(denominator) is not int:
        raise TypeError("round_half_to_even requires built-in int arguments")
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    sign = -1 if numerator < 0 else 1
    abs_num = -numerator if numerator < 0 else numerator
    quotient, remainder = divmod(abs_num, denominator)
    twice_remainder = remainder * 2
    if twice_remainder > denominator or (
        twice_remainder == denominator and (quotient & 1) == 1
    ):
        quotient += 1
    return sign * quotient


def _notional_micros(qty_units: int, px_micros: int) -> int:
    """Return exact notional value in micros for micro-unit quantity and micro price."""
    value = round_half_to_even(qty_units * px_micros, MICRO)
    return _require_int(value, name="notional_micros", minimum=0, maximum=MAX_INT64)


def _thaw_canonical(value: FrozenPayloadValue) -> CanonicalValue:
    if isinstance(value, tuple):
        return [_thaw_canonical(item) for item in value]
    if isinstance(value, Mapping):
        return {key: _thaw_canonical(item) for key, item in value.items()}
    return value


def _deep_freeze_payload_value(value: object) -> FrozenPayloadValue:
    if type(value) is int:
        _require_int(value, name="canonical int")
        return value
    if value is None or type(value) is bool or type(value) is str:
        return value
    if type(value) is list or type(value) is tuple:
        return tuple(_deep_freeze_payload_value(item) for item in value)
    if type(value) is set or type(value) is frozenset:
        frozen_items = [_deep_freeze_payload_value(item) for item in value]
        frozen_items.sort(key=lambda item: canonical_json_bytes(_thaw_canonical(item)))
        return tuple(frozen_items)
    if isinstance(value, Mapping):
        result: dict[str, FrozenPayloadValue] = {}
        for key, item in sorted(value.items()):
            if type(key) is not str:
                raise TypeError("canonical mapping keys must be str")
            result[key] = _deep_freeze_payload_value(item)
        return MappingProxyType(result)
    raise TypeError(
        "canonical payload values must be None, bool, built-in int, "
        "str, list, tuple, set, or mapping"
    )


def _freeze_payload_mapping(
    value: Mapping[str, object],
) -> Mapping[str, FrozenPayloadValue]:
    if not isinstance(value, Mapping):
        raise TypeError("event payload must be a mapping")
    frozen = _deep_freeze_payload_value(value)
    if not isinstance(frozen, Mapping):
        raise TypeError("event payload must be a mapping")
    return frozen


@dataclass(frozen=True, slots=True)
class CostModel:
    """Immutable integer-micros execution cost configuration.

    ``impact_coeff_ppm`` models linear adverse market impact proportional to
    bar participation ``qty_units / bar.volume_units`` (in ppm, where
    ``10_000 ppm = 100 bps = 1%`` at 100% bar participation). When
    ``impact_coeff_ppm > 0``, bars with missing or zero ``volume_units`` are
    rejected fail-closed with reason ``"no_volume"``.
    """

    cost_model_version: str = "v1"
    commission_per_order_micros: int = 0
    commission_per_unit_micros: int = 0
    commission_bps_ppm: int = 0
    half_spread_bps_ppm: int = 0
    slippage_bps_ppm: int = 0
    impact_coeff_ppm: int = 0
    reg_fee_bps_ppm: int = 0
    rounding: RoundingMode = "ceil"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.cost_model_version, name="cost_model_version")
        _require_int(
            self.commission_per_order_micros,
            name="commission_per_order_micros",
            minimum=0,
        )
        _require_int(
            self.commission_per_unit_micros,
            name="commission_per_unit_micros",
            minimum=0,
        )
        _require_int(self.commission_bps_ppm, name="commission_bps_ppm", minimum=0)
        _require_int(self.half_spread_bps_ppm, name="half_spread_bps_ppm", minimum=0)
        _require_int(self.slippage_bps_ppm, name="slippage_bps_ppm", minimum=0)
        _require_int(self.impact_coeff_ppm, name="impact_coeff_ppm", minimum=0)
        _require_int(self.reg_fee_bps_ppm, name="reg_fee_bps_ppm", minimum=0)
        _require_choice(self.rounding, name="rounding", allowed=_VALID_ROUNDING_MODES)

    @classmethod
    def zero(cls, cost_model_version: str = "zero") -> CostModel:
        """Return a zero-cost frictionless CostModel."""
        return cls(cost_model_version=cost_model_version)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "commission_bps_ppm": self.commission_bps_ppm,
            "commission_per_order_micros": self.commission_per_order_micros,
            "commission_per_unit_micros": self.commission_per_unit_micros,
            "cost_model_version": self.cost_model_version,
            "half_spread_bps_ppm": self.half_spread_bps_ppm,
            "impact_coeff_ppm": self.impact_coeff_ppm,
            "reg_fee_bps_ppm": self.reg_fee_bps_ppm,
            "rounding": self.rounding,
            "slippage_bps_ppm": self.slippage_bps_ppm,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("cost_model", self.to_canonical())


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    """Immutable execution, participation-cap, and corporate-action config."""

    participation_cap_ppm: int | None = None
    default_carry_bars: int = 0
    dividend_credit_timing: DividendCreditTiming = "ex_date"
    delist_haircut_ppm: int = 0
    delist_apply_exit_fees: bool = True

    def __post_init__(self) -> None:
        if self.participation_cap_ppm is not None:
            _require_int(
                self.participation_cap_ppm,
                name="participation_cap_ppm",
                minimum=1,
                maximum=MICRO,
            )
        _require_int(self.default_carry_bars, name="default_carry_bars", minimum=0)
        _require_choice(
            self.dividend_credit_timing,
            name="dividend_credit_timing",
            allowed=_VALID_DIVIDEND_CREDIT_TIMINGS,
        )
        _require_int(
            self.delist_haircut_ppm,
            name="delist_haircut_ppm",
            minimum=0,
            maximum=MICRO,
        )
        _require_bool(self.delist_apply_exit_fees, name="delist_apply_exit_fees")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "default_carry_bars": self.default_carry_bars,
            "delist_apply_exit_fees": self.delist_apply_exit_fees,
            "delist_haircut_ppm": self.delist_haircut_ppm,
            "dividend_credit_timing": self.dividend_credit_timing,
            "participation_cap_ppm": self.participation_cap_ppm,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("execution_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class MarketBar:
    """Immutable raw OHLCV market bar in strict integer micros and UTC us."""

    instrument_id: str
    bar_ts_open: int
    bar_ts_close: int
    available_ts: int
    open_micros: int
    high_micros: int
    low_micros: int
    close_micros: int
    volume_units: int | None = None
    price_adjustment: PriceAdjustment = "raw"
    adjusted: bool = False

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        bar_open = _require_ts(self.bar_ts_open, name="bar_ts_open")
        bar_close = _require_ts(self.bar_ts_close, name="bar_ts_close")
        avail = _require_ts(self.available_ts, name="available_ts")
        if bar_close < bar_open:
            raise ValueError("bar_ts_close must be >= bar_ts_open")
        if avail < bar_close:
            raise ValueError("available_ts must be >= bar_ts_close")
        op = _require_int(self.open_micros, name="open_micros", minimum=1)
        hi = _require_int(self.high_micros, name="high_micros", minimum=1)
        lo = _require_int(self.low_micros, name="low_micros", minimum=1)
        cl = _require_int(self.close_micros, name="close_micros", minimum=1)
        if not (lo <= op <= hi and lo <= cl <= hi):
            raise ValueError("OHLC prices must satisfy low <= open/close <= high")
        if self.volume_units is not None:
            _require_int(self.volume_units, name="volume_units", minimum=0)
        _require_bool(self.adjusted, name="adjusted")
        if self.adjusted:
            raise ValueError(
                "adjusted bar rejected fail-closed: adjusted=True is forbidden; "
                "only raw unadjusted bars are permitted"
            )
        if type(self.price_adjustment) is not str:
            raise TypeError("price_adjustment must be a str")
        if self.price_adjustment not in _VALID_PRICE_ADJUSTMENTS:
            raise ValueError(
                "adjusted bar rejected fail-closed: "
                f"price_adjustment={self.price_adjustment!r}; "
                "only 'raw' bars are permitted"
            )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "adjusted": self.adjusted,
            "available_ts": self.available_ts,
            "bar_ts_close": self.bar_ts_close,
            "bar_ts_open": self.bar_ts_open,
            "close_micros": self.close_micros,
            "high_micros": self.high_micros,
            "instrument_id": self.instrument_id,
            "low_micros": self.low_micros,
            "open_micros": self.open_micros,
            "price_adjustment": self.price_adjustment,
            "volume_units": self.volume_units,
        }


Bar = MarketBar


def validate_raw_bars(bars: Sequence[MarketBar]) -> tuple[MarketBar, ...]:
    """Fail-closed guard verifying every bar is raw (unadjusted) (T9)."""
    if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
        raise TypeError("bars must be a sequence of MarketBar")
    validated: list[MarketBar] = []
    for bar in bars:
        if not isinstance(bar, MarketBar):
            raise TypeError("bar must be a MarketBar instance")
        _require_bool(bar.adjusted, name="adjusted")
        if bar.adjusted:
            raise ValueError(
                f"adjusted bar rejected fail-closed for {bar.instrument_id}: "
                "adjusted=True is forbidden"
            )
        if type(bar.price_adjustment) is not str:
            raise TypeError("price_adjustment must be a str")
        if bar.price_adjustment not in _VALID_PRICE_ADJUSTMENTS:
            raise ValueError(
                f"adjusted bar rejected fail-closed for {bar.instrument_id}: "
                f"price_adjustment={bar.price_adjustment!r}; only 'raw' is permitted"
            )
        validated.append(bar)
    return tuple(validated)


@dataclass(frozen=True, slots=True)
class SplitAction:
    """Immutable stock split / reverse-split corporate action (T9)."""

    instrument_id: str
    ex_date_ts: int
    numerator: int
    denominator: int
    cash_in_lieu_px_micros: int | None = None
    min_qty_step_units: int = 1

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_ts(self.ex_date_ts, name="ex_date_ts")
        _require_int(self.numerator, name="numerator", minimum=1)
        _require_int(self.denominator, name="denominator", minimum=1)
        if self.cash_in_lieu_px_micros is not None:
            _require_int(
                self.cash_in_lieu_px_micros,
                name="cash_in_lieu_px_micros",
                minimum=1,
            )
        _require_int(self.min_qty_step_units, name="min_qty_step_units", minimum=1)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "cash_in_lieu_px_micros": self.cash_in_lieu_px_micros,
            "denominator": self.denominator,
            "ex_date_ts": self.ex_date_ts,
            "instrument_id": self.instrument_id,
            "min_qty_step_units": self.min_qty_step_units,
            "numerator": self.numerator,
        }


@dataclass(frozen=True, slots=True)
class DividendAction:
    """Immutable cash dividend corporate action (T9)."""

    instrument_id: str
    ex_date_ts: int
    cash_per_unit_micros: int
    pay_date_ts: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        ex_ts = _require_ts(self.ex_date_ts, name="ex_date_ts")
        _require_int(self.cash_per_unit_micros, name="cash_per_unit_micros", minimum=1)
        if self.pay_date_ts is not None:
            pay_ts = _require_ts(self.pay_date_ts, name="pay_date_ts")
            if pay_ts < ex_ts:
                raise ValueError("pay_date_ts must be >= ex_date_ts")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "cash_per_unit_micros": self.cash_per_unit_micros,
            "ex_date_ts": self.ex_date_ts,
            "instrument_id": self.instrument_id,
            "pay_date_ts": self.pay_date_ts,
        }


@dataclass(frozen=True, slots=True)
class PendingDividend:
    """Immutable pending dividend receivable awaiting ``pay_date_ts`` settlement."""

    dividend_id: str
    instrument_id: str
    ex_date_ts: int
    pay_date_ts: int
    eligible_qty_units: int
    cash_per_unit_micros: int
    amount_micros: int

    def __post_init__(self) -> None:
        _require_nonempty_str(self.dividend_id, name="dividend_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        ex_ts = _require_ts(self.ex_date_ts, name="ex_date_ts")
        pay_ts = _require_ts(self.pay_date_ts, name="pay_date_ts")
        if pay_ts < ex_ts:
            raise ValueError("pay_date_ts must be >= ex_date_ts")
        _require_int(self.eligible_qty_units, name="eligible_qty_units", minimum=1)
        _require_int(self.cash_per_unit_micros, name="cash_per_unit_micros", minimum=1)
        _require_int(self.amount_micros, name="amount_micros", minimum=0)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "amount_micros": self.amount_micros,
            "cash_per_unit_micros": self.cash_per_unit_micros,
            "dividend_id": self.dividend_id,
            "eligible_qty_units": self.eligible_qty_units,
            "ex_date_ts": self.ex_date_ts,
            "instrument_id": self.instrument_id,
            "pay_date_ts": self.pay_date_ts,
        }


@dataclass(frozen=True, slots=True)
class DelistingAction:
    """Immutable delisting forced-exit corporate action (T8)."""

    instrument_id: str
    delist_ts: int
    delisting_price_micros: int | None = None
    delist_haircut_ppm: int | None = None
    reason: str = "delisted"

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_ts(self.delist_ts, name="delist_ts")
        if self.delisting_price_micros is not None:
            _require_int(
                self.delisting_price_micros,
                name="delisting_price_micros",
                minimum=0,
            )
        if self.delist_haircut_ppm is not None:
            _require_int(
                self.delist_haircut_ppm,
                name="delist_haircut_ppm",
                minimum=0,
                maximum=MICRO,
            )
        _require_nonempty_str(self.reason, name="reason")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "delist_haircut_ppm": self.delist_haircut_ppm,
            "delist_ts": self.delist_ts,
            "delisting_price_micros": self.delisting_price_micros,
            "instrument_id": self.instrument_id,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class UnmodelledCorporateAction:
    """Immutable unmodelled corporate action (merger, spin-off, symbol change)."""

    instrument_id: str
    effective_ts: int
    action_type: str = "unmodelled"
    detail: str = ""
    exit_price_micros: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_ts(self.effective_ts, name="effective_ts")
        _require_nonempty_str(self.action_type, name="action_type")
        _require_str(self.detail, name="detail")
        if self.exit_price_micros is not None:
            _require_int(
                self.exit_price_micros,
                name="exit_price_micros",
                minimum=0,
            )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "action_type": self.action_type,
            "detail": self.detail,
            "effective_ts": self.effective_ts,
            "exit_price_micros": self.exit_price_micros,
            "instrument_id": self.instrument_id,
        }


CorporateAction = (
    SplitAction | DividendAction | DelistingAction | UnmodelledCorporateAction
)


@dataclass(frozen=True, slots=True)
class UniverseSurvivorshipCheck:
    """Result of validating a universe for survivorship bias (T8)."""

    window_start_ts: int
    window_end_ts: int
    window_duration_us: int
    total_symbols: int
    delisted_symbols: tuple[str, ...]
    requires_delisted: bool

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "delisted_symbols": list(self.delisted_symbols),
            "requires_delisted": self.requires_delisted,
            "total_symbols": self.total_symbols,
            "window_duration_us": self.window_duration_us,
            "window_end_ts": self.window_end_ts,
            "window_start_ts": self.window_start_ts,
        }


def validate_universe_survivorship(
    symbols: Sequence[str] | set[str] | frozenset[str],
    *,
    delisted_symbols: Sequence[str] | set[str] | frozenset[str],
    window_start_ts: int,
    window_end_ts: int,
    min_window_us: int = TWO_YEARS_US,
) -> UniverseSurvivorshipCheck:
    """Fail closed if a universe over a window > 2 years has zero delisted symbols."""
    if isinstance(symbols, (str, bytes)) or not isinstance(
        symbols, (Sequence, set, frozenset)
    ):
        raise TypeError("symbols must be a sequence or set of instrument ids")
    if isinstance(delisted_symbols, (str, bytes)) or not isinstance(
        delisted_symbols, (Sequence, set, frozenset)
    ):
        raise TypeError("delisted_symbols must be a sequence or set of instrument ids")

    start_ts = _require_ts(window_start_ts, name="window_start_ts")
    end_ts = _require_ts(window_end_ts, name="window_end_ts")
    if end_ts < start_ts:
        raise ValueError("window_end_ts must be >= window_start_ts")
    threshold = _require_int(min_window_us, name="min_window_us", minimum=1)

    normalized_symbols = sorted(
        {_require_nonempty_str(sym, name="symbol") for sym in symbols}
    )
    if not normalized_symbols:
        raise ValueError("symbols must be non-empty")
    symbol_set = frozenset(normalized_symbols)

    normalized_delisted = tuple(
        sorted(
            {
                _require_nonempty_str(sym, name="delisted_symbol")
                for sym in delisted_symbols
            }
        )
    )
    unknown_delisted = [sym for sym in normalized_delisted if sym not in symbol_set]
    if unknown_delisted:
        raise ValueError(
            "delisted_symbols must be a subset of symbols; unknown: "
            + ", ".join(unknown_delisted)
        )

    duration_us = end_ts - start_ts
    requires_delisted = duration_us > threshold
    if requires_delisted and not normalized_delisted:
        raise ValueError(
            "survivorship bias check failed: universe over window > 2 years "
            "contains zero delisted symbols"
        )
    return UniverseSurvivorshipCheck(
        window_start_ts=start_ts,
        window_end_ts=end_ts,
        window_duration_us=duration_us,
        total_symbols=len(normalized_symbols),
        delisted_symbols=normalized_delisted,
        requires_delisted=requires_delisted,
    )


@dataclass(frozen=True, slots=True)
class Order:
    """Immutable order enforcing strictly future earliest fill timestamp (T2)."""

    client_order_id: str
    signal_id: str
    instrument_id: str
    side: Side
    qty_units: int
    order_type: OrderType
    created_asof_ts: int
    earliest_fill_bar_ts: int
    exit_reason: ExitReason | None = None
    stop_micros: int | None = None
    horizon_bars: int | None = None
    tif: TimeInForce = "DAY"
    carry_bars: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.signal_id, name="signal_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_int(self.qty_units, name="qty_units", minimum=1)
        _require_choice(self.order_type, name="order_type", allowed=_VALID_ORDER_TYPES)
        created = _require_ts(self.created_asof_ts, name="created_asof_ts")
        earliest = _require_ts(self.earliest_fill_bar_ts, name="earliest_fill_bar_ts")
        if earliest <= created:
            raise ValueError(
                "earliest_fill_bar_ts must be strictly greater than created_asof_ts"
            )
        _require_choice(self.tif, name="tif", allowed=_VALID_TIFS)
        if self.carry_bars is not None:
            _require_int(self.carry_bars, name="carry_bars", minimum=0)
            if self.tif == "CARRY" and self.carry_bars == 0:
                raise ValueError("tif='CARRY' requires carry_bars >= 1 or None")
        if self.side == "BUY":
            if self.exit_reason is not None:
                raise ValueError("BUY order cannot specify exit_reason")
            if self.stop_micros is not None:
                _require_int(self.stop_micros, name="stop_micros", minimum=1)
            if self.horizon_bars is not None:
                _require_int(self.horizon_bars, name="horizon_bars", minimum=1)
        else:
            if self.stop_micros is not None:
                raise ValueError("SELL order cannot specify stop_micros")
            if self.horizon_bars is not None:
                raise ValueError("SELL order cannot specify horizon_bars")
            if self.exit_reason is None:
                object.__setattr__(self, "exit_reason", "signal")
            else:
                _require_choice(
                    self.exit_reason, name="exit_reason", allowed=_VALID_EXIT_REASONS
                )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "carry_bars": self.carry_bars,
            "client_order_id": self.client_order_id,
            "created_asof_ts": self.created_asof_ts,
            "earliest_fill_bar_ts": self.earliest_fill_bar_ts,
            "exit_reason": self.exit_reason,
            "horizon_bars": self.horizon_bars,
            "instrument_id": self.instrument_id,
            "order_type": self.order_type,
            "qty_units": self.qty_units,
            "side": self.side,
            "signal_id": self.signal_id,
            "stop_micros": self.stop_micros,
            "tif": self.tif,
        }


@dataclass(frozen=True, slots=True)
class Fill:
    """Immutable executed fill recording reference price, execution price, and fees."""

    fill_id: str
    client_order_id: str
    instrument_id: str
    side: Side
    bar_ts: int
    qty_units: int
    ref_px_micros: int
    px_micros: int
    notional_micros: int
    commission_micros: int
    reg_fee_micros: int
    slippage_micros: int
    partial: bool = False
    liquidity: Liquidity = "taker"
    exit_reason: ExitReason | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.fill_id, name="fill_id")
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_ts(self.bar_ts, name="bar_ts")
        qty = _require_int(self.qty_units, name="qty_units", minimum=1)
        ref_min = 0 if (self.side == "SELL" and self.exit_reason == "delisted") else 1
        ref_px = _require_int(self.ref_px_micros, name="ref_px_micros", minimum=ref_min)
        px = _require_int(self.px_micros, name="px_micros", minimum=0)
        notional = _require_int(self.notional_micros, name="notional_micros", minimum=0)
        _require_int(self.commission_micros, name="commission_micros", minimum=0)
        reg_fee = _require_int(self.reg_fee_micros, name="reg_fee_micros", minimum=0)
        _require_int(self.slippage_micros, name="slippage_micros", minimum=0)
        _require_bool(self.partial, name="partial")
        _require_choice(self.liquidity, name="liquidity", allowed=_VALID_LIQUIDITIES)
        if self.side == "BUY":
            if px < ref_px:
                raise ValueError("BUY fill px_micros must be >= ref_px_micros")
            if reg_fee != 0:
                raise ValueError("BUY fill reg_fee_micros must be 0")
            if self.exit_reason is not None:
                raise ValueError("BUY fill cannot specify exit_reason")
        else:
            if px > ref_px:
                raise ValueError("SELL fill px_micros must be <= ref_px_micros")
            if self.exit_reason is not None:
                _require_choice(
                    self.exit_reason, name="exit_reason", allowed=_VALID_EXIT_REASONS
                )
        expected_notional = _notional_micros(qty, px)
        if notional != expected_notional:
            raise ValueError(
                "fill notional_micros must equal qty_units * px_micros / 1e6"
            )

    @property
    def total_fee_micros(self) -> int:
        return self.commission_micros + self.reg_fee_micros

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "bar_ts": self.bar_ts,
            "client_order_id": self.client_order_id,
            "commission_micros": self.commission_micros,
            "exit_reason": self.exit_reason,
            "fill_id": self.fill_id,
            "instrument_id": self.instrument_id,
            "liquidity": self.liquidity,
            "notional_micros": self.notional_micros,
            "partial": self.partial,
            "px_micros": self.px_micros,
            "qty_units": self.qty_units,
            "ref_px_micros": self.ref_px_micros,
            "reg_fee_micros": self.reg_fee_micros,
            "side": self.side,
            "slippage_micros": self.slippage_micros,
        }


@dataclass(frozen=True, slots=True)
class Position:
    """Immutable long-only position with net (total-cost) and gross cost bases."""

    instrument_id: str
    qty_units: int
    cost_basis_micros: int
    gross_cost_basis_micros: int
    stop_micros: int | None = None
    horizon_bars: int | None = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        qty = _require_int(self.qty_units, name="qty_units", minimum=0)
        basis = _require_int(
            self.cost_basis_micros, name="cost_basis_micros", minimum=0
        )
        gross_basis = _require_int(
            self.gross_cost_basis_micros,
            name="gross_cost_basis_micros",
            minimum=0,
        )
        if self.stop_micros is not None:
            _require_int(self.stop_micros, name="stop_micros", minimum=1)
        if self.horizon_bars is not None:
            _require_int(self.horizon_bars, name="horizon_bars", minimum=1)
        if qty == 0 and (
            basis != 0
            or gross_basis != 0
            or self.stop_micros is not None
            or self.horizon_bars is not None
        ):
            raise ValueError(
                "flat position must have zero cost basis and no stop/horizon rules"
            )
        if basis < gross_basis:
            raise ValueError("cost_basis_micros must be >= gross_cost_basis_micros")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "cost_basis_micros": self.cost_basis_micros,
            "gross_cost_basis_micros": self.gross_cost_basis_micros,
            "horizon_bars": self.horizon_bars,
            "instrument_id": self.instrument_id,
            "qty_units": self.qty_units,
            "stop_micros": self.stop_micros,
        }


@dataclass(frozen=True, slots=True)
class OrderReject:
    """Immutable record of a rejected order."""

    client_order_id: str
    signal_id: str
    instrument_id: str
    side: Side
    qty_units: int
    asof_ts: int
    reason: str
    detail: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.signal_id, name="signal_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_int(self.qty_units, name="qty_units", minimum=1)
        _require_ts(self.asof_ts, name="asof_ts")
        _require_nonempty_str(self.reason, name="reason")
        _require_str(self.detail, name="detail")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "client_order_id": self.client_order_id,
            "detail": self.detail,
            "instrument_id": self.instrument_id,
            "qty_units": self.qty_units,
            "reason": self.reason,
            "side": self.side,
            "signal_id": self.signal_id,
        }


@dataclass(frozen=True, slots=True)
class OrderCancel:
    """Immutable record of a cancelled or deduplicated order / unfilled remainder."""

    client_order_id: str
    signal_id: str
    instrument_id: str
    side: Side
    cancelled_qty_units: int
    filled_qty_units: int
    asof_ts: int
    reason: str
    exit_reason: ExitReason | None = None
    detail: str = ""

    def __post_init__(self) -> None:
        _require_nonempty_str(self.client_order_id, name="client_order_id")
        _require_nonempty_str(self.signal_id, name="signal_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        _require_choice(self.side, name="side", allowed=_VALID_SIDES)
        _require_int(self.cancelled_qty_units, name="cancelled_qty_units", minimum=1)
        _require_int(self.filled_qty_units, name="filled_qty_units", minimum=0)
        _require_ts(self.asof_ts, name="asof_ts")
        _require_nonempty_str(self.reason, name="reason")
        if self.exit_reason is not None:
            _require_choice(
                self.exit_reason, name="exit_reason", allowed=_VALID_EXIT_REASONS
            )
        _require_str(self.detail, name="detail")

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "cancelled_qty_units": self.cancelled_qty_units,
            "client_order_id": self.client_order_id,
            "detail": self.detail,
            "exit_reason": self.exit_reason,
            "filled_qty_units": self.filled_qty_units,
            "instrument_id": self.instrument_id,
            "reason": self.reason,
            "side": self.side,
            "signal_id": self.signal_id,
        }


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """Immutable completed round-trip trade (flat -> open -> flat; G3 metric)."""

    trade_id: str
    instrument_id: str
    entry_ts: int
    exit_ts: int
    qty_units: int
    entry_cost_micros: int
    entry_gross_cost_micros: int
    exit_proceeds_micros: int
    fees_micros: int
    realized_pnl_micros: int
    gross_realized_pnl_micros: int
    bars_held: int
    exit_reason: ExitReason

    def __post_init__(self) -> None:
        _require_nonempty_str(self.trade_id, name="trade_id")
        _require_nonempty_str(self.instrument_id, name="instrument_id")
        entry_ts = _require_ts(self.entry_ts, name="entry_ts")
        exit_ts = _require_ts(self.exit_ts, name="exit_ts")
        if exit_ts < entry_ts:
            raise ValueError("exit_ts must be >= entry_ts")
        _require_int(self.qty_units, name="qty_units", minimum=1)
        _require_int(self.entry_cost_micros, name="entry_cost_micros", minimum=0)
        _require_int(
            self.entry_gross_cost_micros,
            name="entry_gross_cost_micros",
            minimum=0,
        )
        _require_int(self.exit_proceeds_micros, name="exit_proceeds_micros", minimum=0)
        _require_int(self.fees_micros, name="fees_micros", minimum=0)
        _require_int(self.realized_pnl_micros, name="realized_pnl_micros")
        _require_int(self.gross_realized_pnl_micros, name="gross_realized_pnl_micros")
        _require_int(self.bars_held, name="bars_held", minimum=0)
        _require_choice(
            self.exit_reason, name="exit_reason", allowed=_VALID_EXIT_REASONS
        )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "bars_held": self.bars_held,
            "entry_cost_micros": self.entry_cost_micros,
            "entry_gross_cost_micros": self.entry_gross_cost_micros,
            "entry_ts": self.entry_ts,
            "exit_proceeds_micros": self.exit_proceeds_micros,
            "exit_reason": self.exit_reason,
            "exit_ts": self.exit_ts,
            "fees_micros": self.fees_micros,
            "gross_realized_pnl_micros": self.gross_realized_pnl_micros,
            "instrument_id": self.instrument_id,
            "qty_units": self.qty_units,
            "realized_pnl_micros": self.realized_pnl_micros,
            "trade_id": self.trade_id,
        }


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    """Immutable append-only ledger event entry with deeply frozen payload."""

    event_seq: int
    event_type: LedgerEventType
    asof_ts: int
    instrument_id: str | None
    payload: Mapping[str, FrozenPayloadValue]

    def __post_init__(self) -> None:
        _require_int(self.event_seq, name="event_seq", minimum=1)
        _require_choice(self.event_type, name="event_type", allowed=_VALID_EVENT_TYPES)
        _require_ts(self.asof_ts, name="asof_ts")
        if self.instrument_id is not None:
            _require_nonempty_str(self.instrument_id, name="instrument_id")
        frozen = _freeze_payload_mapping(self.payload)
        object.__setattr__(self, "payload", frozen)

    def to_canonical(self) -> dict[str, CanonicalValue]:
        payload_copy = _thaw_canonical(self.payload)
        return {
            "asof_ts": self.asof_ts,
            "event_seq": self.event_seq,
            "event_type": self.event_type,
            "instrument_id": self.instrument_id,
            "payload": payload_copy,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("ledger_event", self.to_canonical())


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    """Immutable point-in-time snapshot of ledger balances and positions."""

    asof_ts: int | None
    event_seq: int
    initial_cash_micros: int
    cash_micros: int
    positions_value_micros: int
    equity_micros: int
    realized_pnl_micros: int
    unrealized_pnl_micros: int
    gross_realized_pnl_micros: int
    gross_unrealized_pnl_micros: int
    fees_total_micros: int
    slippage_total_micros: int
    llm_cost_total_micros: int
    positions: tuple[Position, ...]
    open_orders: tuple[Order, ...]
    last_mark_micros: Mapping[str, int]
    closed_trades_count: int = 0
    dividends_total_micros: int = 0

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "cash_micros": self.cash_micros,
            "closed_trades_count": self.closed_trades_count,
            "dividends_total_micros": self.dividends_total_micros,
            "equity_micros": self.equity_micros,
            "event_seq": self.event_seq,
            "fees_total_micros": self.fees_total_micros,
            "gross_realized_pnl_micros": self.gross_realized_pnl_micros,
            "gross_unrealized_pnl_micros": self.gross_unrealized_pnl_micros,
            "initial_cash_micros": self.initial_cash_micros,
            "last_mark_micros": {
                instrument_id: self.last_mark_micros[instrument_id]
                for instrument_id in sorted(self.last_mark_micros)
            },
            "llm_cost_total_micros": self.llm_cost_total_micros,
            "open_orders": [order.to_canonical() for order in self.open_orders],
            "positions": [position.to_canonical() for position in self.positions],
            "positions_value_micros": self.positions_value_micros,
            "realized_pnl_micros": self.realized_pnl_micros,
            "slippage_total_micros": self.slippage_total_micros,
            "unrealized_pnl_micros": self.unrealized_pnl_micros,
        }

    def state_hash(self) -> str:
        return canonical_hash("ledger_snapshot", self.to_canonical())


@dataclass(frozen=True, slots=True)
class EndOfRunSummary:
    """End-of-run mark-to-close summary (open positions stay unrealized)."""

    asof_ts: int | None
    event_seq: int
    initial_cash_micros: int
    cash_micros: int
    positions_value_micros: int
    equity_micros: int
    realized_pnl_micros: int
    unrealized_pnl_micros: int
    gross_realized_pnl_micros: int
    gross_unrealized_pnl_micros: int
    fees_total_micros: int
    slippage_total_micros: int
    llm_cost_total_micros: int
    closed_trades: int
    open_positions: tuple[Position, ...]
    last_mark_micros: Mapping[str, int]
    state_hash: str
    dividends_total_micros: int = 0
    unmodelled_corporate_actions: tuple[UnmodelledCorporateAction, ...] = ()

    @property
    def trades(self) -> int:
        """G3 metric: count of closed round-trip trades only."""
        return self.closed_trades

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "cash_micros": self.cash_micros,
            "closed_trades": self.closed_trades,
            "dividends_total_micros": self.dividends_total_micros,
            "equity_micros": self.equity_micros,
            "event_seq": self.event_seq,
            "fees_total_micros": self.fees_total_micros,
            "gross_realized_pnl_micros": self.gross_realized_pnl_micros,
            "gross_unrealized_pnl_micros": self.gross_unrealized_pnl_micros,
            "initial_cash_micros": self.initial_cash_micros,
            "last_mark_micros": {
                instrument_id: self.last_mark_micros[instrument_id]
                for instrument_id in sorted(self.last_mark_micros)
            },
            "llm_cost_total_micros": self.llm_cost_total_micros,
            "open_positions": [pos.to_canonical() for pos in self.open_positions],
            "positions_value_micros": self.positions_value_micros,
            "realized_pnl_micros": self.realized_pnl_micros,
            "slippage_total_micros": self.slippage_total_micros,
            "state_hash": self.state_hash,
            "unmodelled_corporate_actions": [
                action.to_canonical() for action in self.unmodelled_corporate_actions
            ],
            "unrealized_pnl_micros": self.unrealized_pnl_micros,
        }


@dataclass(frozen=True, slots=True)
class DelistingHaircutExitEstimate:
    """Counterfactual delisting haircut outcome for one recorded delisting exit."""

    instrument_id: str
    delist_ts: int
    qty_units: int
    base_px_micros: int
    applied_haircut_ppm: int
    counterfactual_haircut_ppm: int
    actual_px_micros: int
    counterfactual_px_micros: int
    actual_notional_micros: int
    counterfactual_notional_micros: int
    actual_fees_micros: int
    counterfactual_fees_micros: int
    net_delta_micros: int

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "actual_fees_micros": self.actual_fees_micros,
            "actual_notional_micros": self.actual_notional_micros,
            "actual_px_micros": self.actual_px_micros,
            "applied_haircut_ppm": self.applied_haircut_ppm,
            "base_px_micros": self.base_px_micros,
            "counterfactual_fees_micros": self.counterfactual_fees_micros,
            "counterfactual_haircut_ppm": self.counterfactual_haircut_ppm,
            "counterfactual_notional_micros": self.counterfactual_notional_micros,
            "counterfactual_px_micros": self.counterfactual_px_micros,
            "delist_ts": self.delist_ts,
            "instrument_id": self.instrument_id,
            "net_delta_micros": self.net_delta_micros,
            "qty_units": self.qty_units,
        }


@dataclass(frozen=True, slots=True)
class DelistingHaircutSensitivity:
    """Non-mutating sensitivity report re-pricing delisting exits under a haircut."""

    asof_ts: int | None
    haircut_ppm: int
    base_cash_micros: int
    base_equity_micros: int
    adjusted_cash_micros: int
    adjusted_equity_micros: int
    equity_delta_micros: int
    adjusted_realized_pnl_micros: int
    adjusted_gross_realized_pnl_micros: int
    fee_delta_micros: int
    delisted_exits: tuple[DelistingHaircutExitEstimate, ...]

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "adjusted_cash_micros": self.adjusted_cash_micros,
            "adjusted_equity_micros": self.adjusted_equity_micros,
            "adjusted_gross_realized_pnl_micros": (
                self.adjusted_gross_realized_pnl_micros
            ),
            "adjusted_realized_pnl_micros": self.adjusted_realized_pnl_micros,
            "asof_ts": self.asof_ts,
            "base_cash_micros": self.base_cash_micros,
            "base_equity_micros": self.base_equity_micros,
            "delisted_exits": [item.to_canonical() for item in self.delisted_exits],
            "equity_delta_micros": self.equity_delta_micros,
            "fee_delta_micros": self.fee_delta_micros,
            "haircut_ppm": self.haircut_ppm,
        }


@dataclass(frozen=True, slots=True)
class _DelistingExitRecord:
    """Internal immutable record of an executed delisting forced exit."""

    instrument_id: str
    delist_ts: int
    qty_units: int
    base_px_micros: int
    applied_haircut_ppm: int
    px_micros: int
    notional_micros: int
    fees_micros: int


@dataclass(frozen=True, slots=True)
class ForcedLiquidationPositionEstimate:
    """Estimated forced liquidation outcome for one open position."""

    instrument_id: str
    qty_units: int
    mark_px_micros: int
    est_fill_px_micros: int
    est_notional_micros: int
    est_commission_micros: int
    est_reg_fee_micros: int
    est_slippage_micros: int
    est_realized_pnl_micros: int

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "est_commission_micros": self.est_commission_micros,
            "est_fill_px_micros": self.est_fill_px_micros,
            "est_notional_micros": self.est_notional_micros,
            "est_realized_pnl_micros": self.est_realized_pnl_micros,
            "est_reg_fee_micros": self.est_reg_fee_micros,
            "est_slippage_micros": self.est_slippage_micros,
            "instrument_id": self.instrument_id,
            "mark_px_micros": self.mark_px_micros,
            "qty_units": self.qty_units,
        }


@dataclass(frozen=True, slots=True)
class ForcedLiquidationSensitivity:
    """Non-mutating end-of-run forced liquidation sensitivity report."""

    asof_ts: int | None
    base_equity_micros: int
    liquidated_cash_micros: int
    liquidated_equity_micros: int
    liquidation_cost_micros: int
    extra_fees_micros: int
    extra_slippage_micros: int
    est_realized_pnl_micros: int
    est_gross_realized_pnl_micros: int
    est_closed_trades: int
    liquidated_positions: tuple[ForcedLiquidationPositionEstimate, ...]
    unliquidatable_instruments: tuple[str, ...]

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "asof_ts": self.asof_ts,
            "base_equity_micros": self.base_equity_micros,
            "est_closed_trades": self.est_closed_trades,
            "est_gross_realized_pnl_micros": self.est_gross_realized_pnl_micros,
            "est_realized_pnl_micros": self.est_realized_pnl_micros,
            "extra_fees_micros": self.extra_fees_micros,
            "extra_slippage_micros": self.extra_slippage_micros,
            "liquidated_cash_micros": self.liquidated_cash_micros,
            "liquidated_equity_micros": self.liquidated_equity_micros,
            "liquidated_positions": [
                item.to_canonical() for item in self.liquidated_positions
            ],
            "liquidation_cost_micros": self.liquidation_cost_micros,
            "unliquidatable_instruments": list(self.unliquidatable_instruments),
        }


@dataclass(frozen=True, slots=True)
class BarResult:
    """Deterministic outcome of processing one market bar."""

    bar: MarketBar
    asof_ts: int
    fills: tuple[Fill, ...]
    rejects: tuple[OrderReject, ...]
    cancels: tuple[OrderCancel, ...] = ()


def _corporate_action_ts(action: CorporateAction) -> int:
    if isinstance(action, (SplitAction, DividendAction)):
        return action.ex_date_ts
    if isinstance(action, DelistingAction):
        return action.delist_ts
    return action.effective_ts


def _corporate_action_priority(action: CorporateAction) -> int:
    if isinstance(action, SplitAction):
        return 0
    if isinstance(action, DividendAction):
        return 1
    if isinstance(action, DelistingAction):
        return 2
    return 3


def _require_corporate_action(action: object) -> CorporateAction:
    if not isinstance(
        action,
        (
            SplitAction,
            DividendAction,
            DelistingAction,
            UnmodelledCorporateAction,
        ),
    ):
        raise TypeError(
            "corporate action must be SplitAction, DividendAction, "
            "DelistingAction, or UnmodelledCorporateAction"
        )
    return action


@dataclass(slots=True)
class _PositionLifecycle:
    """Mutable internal lifecycle state for an open long position."""

    entry_ts: int
    stop_set_asof_ts: int | None
    bars_held: int = 0
    entry_qty_units: int = 0
    entry_cost_micros: int = 0
    entry_gross_cost_micros: int = 0
    entry_fees_micros: int = 0
    exit_proceeds_micros: int = 0
    exit_fees_micros: int = 0
    realized_pnl_micros: int = 0
    gross_realized_pnl_micros: int = 0


class PortfolioLedger:
    """Persistent integer-micros portfolio ledger enforcing T2, T5, T6, T8, and T9."""

    def __init__(
        self,
        initial_cash_micros: int,
        cost_model: CostModel | None = None,
        *,
        participation_cap_ppm: int | None = None,
        default_carry_bars: int = 0,
        dividend_credit_timing: DividendCreditTiming = "ex_date",
        delist_haircut_ppm: int = 0,
        delist_apply_exit_fees: bool = True,
        execution_config: ExecutionConfig | None = None,
        corporate_actions: Sequence[CorporateAction] = (),
    ) -> None:
        initial_cash = _require_int(
            initial_cash_micros, name="initial_cash_micros", minimum=0
        )
        if cost_model is None:
            resolved_cost_model = CostModel.zero()
        elif isinstance(cost_model, CostModel):
            resolved_cost_model = cost_model
        else:
            raise TypeError("cost_model must be a CostModel or None")

        if execution_config is not None:
            if not isinstance(execution_config, ExecutionConfig):
                raise TypeError("execution_config must be an ExecutionConfig or None")
            if (
                participation_cap_ppm is not None
                or default_carry_bars != 0
                or dividend_credit_timing != "ex_date"
                or delist_haircut_ppm != 0
                or delist_apply_exit_fees is not True
            ):
                raise ValueError(
                    "pass either execution_config or individual config parameters, "
                    "not both"
                )
            resolved_exec_config = execution_config
        else:
            resolved_exec_config = ExecutionConfig(
                participation_cap_ppm=participation_cap_ppm,
                default_carry_bars=default_carry_bars,
                dividend_credit_timing=dividend_credit_timing,
                delist_haircut_ppm=delist_haircut_ppm,
                delist_apply_exit_fees=delist_apply_exit_fees,
            )

        self._initial_cash_micros: int = initial_cash
        self._cost_model: CostModel = resolved_cost_model
        self._execution_config: ExecutionConfig = resolved_exec_config
        self._cash_micros: int = initial_cash
        self._positions: dict[str, Position] = {}
        self._position_meta: dict[str, _PositionLifecycle] = {}
        self._realized_pnl_micros: int = 0
        self._gross_realized_pnl_micros: int = 0
        self._dividends_total_micros: int = 0
        self._fees_total_micros: int = 0
        self._slippage_total_micros: int = 0
        self._llm_cost_total_micros: int = 0
        self._open_orders: list[Order] = []
        self._order_accepted_seq: dict[str, int] = {}
        self._seen_order_ids: set[str] = set()
        self._last_mark_micros: dict[str, int] = {}
        self._last_bar_ts_open: dict[str, int] = {}
        self._last_bar_ts_close: dict[str, int] = {}
        self._last_bar_volume_units: dict[str, int | None] = {}
        self._asof_ts: int | None = None
        self._event_seq: int = 0
        self._events: list[LedgerEvent] = []
        self._fills: list[Fill] = []
        self._rejects: list[OrderReject] = []
        self._cancels: list[OrderCancel] = []
        self._closed_trades: list[ClosedTrade] = []
        self._pending_dividends: list[PendingDividend] = []
        self._delisted_instruments: set[str] = set()
        self._unmodelled_corporate_actions: list[UnmodelledCorporateAction] = []
        self._delisting_exits: list[_DelistingExitRecord] = []
        self._scheduled_actions: list[CorporateAction] = []
        self._broker_fill_cum: dict[str, int] = {}
        self._broker_fills: dict[tuple[str, int], Fill] = {}

        if corporate_actions:
            self.schedule_corporate_actions(corporate_actions)

    @property
    def initial_cash_micros(self) -> int:
        return self._initial_cash_micros

    @property
    def cost_model(self) -> CostModel:
        return self._cost_model

    @property
    def execution_config(self) -> ExecutionConfig:
        return self._execution_config

    @property
    def participation_cap_ppm(self) -> int | None:
        return self._execution_config.participation_cap_ppm

    @property
    def dividend_credit_timing(self) -> DividendCreditTiming:
        return self._execution_config.dividend_credit_timing

    @property
    def delist_haircut_ppm(self) -> int:
        return self._execution_config.delist_haircut_ppm

    @property
    def dividends_total_micros(self) -> int:
        return self._dividends_total_micros

    @property
    def pending_dividends(self) -> tuple[PendingDividend, ...]:
        return tuple(self._pending_dividends)

    @property
    def delisted_instruments(self) -> frozenset[str]:
        return frozenset(self._delisted_instruments)

    @property
    def unmodelled_corporate_actions(self) -> tuple[UnmodelledCorporateAction, ...]:
        return tuple(self._unmodelled_corporate_actions)

    @property
    def cash_micros(self) -> int:
        return self._cash_micros

    @property
    def positions(self) -> Mapping[str, Position]:
        return MappingProxyType(
            {
                instrument_id: self._positions[instrument_id]
                for instrument_id in sorted(self._positions)
            }
        )

    @property
    def realized_pnl_micros(self) -> int:
        return self._realized_pnl_micros

    @property
    def gross_realized_pnl_micros(self) -> int:
        return self._gross_realized_pnl_micros

    @property
    def positions_value_micros(self) -> int:
        total = 0
        for instrument_id in sorted(self._positions):
            position = self._positions[instrument_id]
            mark_px = self._last_mark_micros[instrument_id]
            total += _notional_micros(position.qty_units, mark_px)
        return _require_int(total, name="positions_value_micros", minimum=0)

    @property
    def equity_micros(self) -> int:
        return _require_int(
            self._cash_micros + self.positions_value_micros,
            name="equity_micros",
        )

    @property
    def unrealized_pnl_micros(self) -> int:
        total = 0
        for instrument_id in sorted(self._positions):
            position = self._positions[instrument_id]
            mark_px = self._last_mark_micros[instrument_id]
            total += (
                _notional_micros(position.qty_units, mark_px)
                - position.cost_basis_micros
            )
        return _require_int(total, name="unrealized_pnl_micros")

    @property
    def gross_unrealized_pnl_micros(self) -> int:
        total = 0
        for instrument_id in sorted(self._positions):
            position = self._positions[instrument_id]
            mark_px = self._last_mark_micros[instrument_id]
            total += (
                _notional_micros(position.qty_units, mark_px)
                - position.gross_cost_basis_micros
            )
        return _require_int(total, name="gross_unrealized_pnl_micros")

    @property
    def fees_total_micros(self) -> int:
        return self._fees_total_micros

    @property
    def slippage_total_micros(self) -> int:
        return self._slippage_total_micros

    @property
    def llm_cost_total_micros(self) -> int:
        return self._llm_cost_total_micros

    @property
    def open_orders(self) -> tuple[Order, ...]:
        return tuple(self._open_orders)

    @property
    def last_mark_micros(self) -> Mapping[str, int]:
        return MappingProxyType(
            {
                instrument_id: self._last_mark_micros[instrument_id]
                for instrument_id in sorted(self._last_mark_micros)
            }
        )

    @property
    def asof_ts(self) -> int | None:
        return self._asof_ts

    @property
    def event_seq(self) -> int:
        return self._event_seq

    @property
    def events(self) -> tuple[LedgerEvent, ...]:
        return tuple(self._events)

    @property
    def fills(self) -> tuple[Fill, ...]:
        return tuple(self._fills)

    @property
    def rejects(self) -> tuple[OrderReject, ...]:
        return tuple(self._rejects)

    @property
    def cancels(self) -> tuple[OrderCancel, ...]:
        return tuple(self._cancels)

    @property
    def closed_trades(self) -> tuple[ClosedTrade, ...]:
        return tuple(self._closed_trades)

    @property
    def closed_trade_count(self) -> int:
        return len(self._closed_trades)

    def get_position(self, instrument_id: str) -> Position:
        """Return the open Position for ``instrument_id`` or a zero flat Position."""
        _require_nonempty_str(instrument_id, name="instrument_id")
        existing = self._positions.get(instrument_id)
        if existing is not None:
            return existing
        return Position(
            instrument_id=instrument_id,
            qty_units=0,
            cost_basis_micros=0,
            gross_cost_basis_micros=0,
        )

    def apply_broker_fill(
        self,
        *,
        client_order_id: str,
        instrument_id: str,
        side: Side,
        qty_units: int,
        px_micros: int,
        asof_ts: int,
        partial: bool = False,
        cum_filled_units: int | None = None,
    ) -> Fill:
        """Apply one paper-broker fill at the reported price with zero extra fees."""
        checked_id = _require_nonempty_str(client_order_id, name="client_order_id")
        checked_instrument = _require_nonempty_str(instrument_id, name="instrument_id")
        _require_choice(side, name="side", allowed=_VALID_SIDES)
        fill_qty = _require_int(qty_units, name="qty_units", minimum=1)
        price = _require_int(px_micros, name="px_micros", minimum=1)
        ts = _require_ts(asof_ts, name="asof_ts")
        _require_bool(partial, name="partial")
        if cum_filled_units is not None:
            cum = _require_int(cum_filled_units, name="cum_filled_units", minimum=1)
            previous = self._broker_fill_cum.get(checked_id, 0)
            if cum <= previous:
                replayed = self._broker_fills.get((checked_id, previous))
                if replayed is None:
                    raise ValueError("broker fill replay is missing the original fill")
                return replayed
            if cum - previous != fill_qty:
                raise ValueError("qty_units must equal the cumulative fill delta")
        if self._asof_ts is not None and ts < self._asof_ts:
            raise ValueError(
                "broker fill asof_ts cannot move backwards relative to ledger asof_ts"
            )
        notional_micros = _notional_micros(fill_qty, price)
        if side == "BUY":
            total_debit = notional_micros
            if total_debit > self._cash_micros:
                raise ValueError("insufficient_cash")
            existing = self.get_position(checked_instrument)
            new_qty = _require_int(
                existing.qty_units + fill_qty, name="qty_units", minimum=1
            )
            new_basis = _require_int(
                existing.cost_basis_micros + total_debit,
                name="cost_basis_micros",
                minimum=0,
            )
            new_gross_basis = _require_int(
                existing.gross_cost_basis_micros + notional_micros,
                name="gross_cost_basis_micros",
                minimum=0,
            )
            self._cash_micros = _require_int(
                self._cash_micros - total_debit, name="cash_micros", minimum=0
            )
            self._positions[checked_instrument] = Position(
                instrument_id=checked_instrument,
                qty_units=new_qty,
                cost_basis_micros=new_basis,
                gross_cost_basis_micros=new_gross_basis,
                stop_micros=existing.stop_micros,
                horizon_bars=existing.horizon_bars,
            )
            existing_meta = self._position_meta.get(checked_instrument)
            if existing_meta is None:
                self._position_meta[checked_instrument] = _PositionLifecycle(
                    entry_ts=ts,
                    stop_set_asof_ts=None,
                    bars_held=0,
                    entry_qty_units=fill_qty,
                    entry_cost_micros=total_debit,
                    entry_gross_cost_micros=notional_micros,
                    entry_fees_micros=0,
                )
            else:
                existing_meta.entry_qty_units = _require_int(
                    existing_meta.entry_qty_units + fill_qty,
                    name="entry_qty_units",
                    minimum=1,
                )
                existing_meta.entry_cost_micros = _require_int(
                    existing_meta.entry_cost_micros + total_debit,
                    name="entry_cost_micros",
                    minimum=0,
                )
                existing_meta.entry_gross_cost_micros = _require_int(
                    existing_meta.entry_gross_cost_micros + notional_micros,
                    name="entry_gross_cost_micros",
                    minimum=0,
                )
            exit_reason: ExitReason | None = None
        else:
            existing = self.get_position(checked_instrument)
            if fill_qty > existing.qty_units:
                raise ValueError("insufficient_position")
            if fill_qty == existing.qty_units:
                removed_basis = existing.cost_basis_micros
                removed_gross_basis = existing.gross_cost_basis_micros
                remaining_qty = 0
                remaining_basis = 0
                remaining_gross_basis = 0
            else:
                removed_basis = round_half_to_even(
                    existing.cost_basis_micros * fill_qty,
                    existing.qty_units,
                )
                removed_gross_basis = round_half_to_even(
                    existing.gross_cost_basis_micros * fill_qty,
                    existing.qty_units,
                )
                remaining_qty = existing.qty_units - fill_qty
                remaining_basis = existing.cost_basis_micros - removed_basis
                remaining_gross_basis = (
                    existing.gross_cost_basis_micros - removed_gross_basis
                )
            self._cash_micros = _require_int(
                self._cash_micros + notional_micros, name="cash_micros"
            )
            self._realized_pnl_micros = _require_int(
                self._realized_pnl_micros + (notional_micros - removed_basis),
                name="realized_pnl_micros",
            )
            self._gross_realized_pnl_micros = _require_int(
                self._gross_realized_pnl_micros
                + (notional_micros - removed_gross_basis),
                name="gross_realized_pnl_micros",
            )
            if remaining_qty == 0:
                self._positions.pop(checked_instrument, None)
                self._position_meta.pop(checked_instrument, None)
            else:
                self._positions[checked_instrument] = Position(
                    instrument_id=checked_instrument,
                    qty_units=remaining_qty,
                    cost_basis_micros=remaining_basis,
                    gross_cost_basis_micros=remaining_gross_basis,
                    stop_micros=existing.stop_micros,
                    horizon_bars=existing.horizon_bars,
                )
            exit_reason = "signal"
        self._last_mark_micros[checked_instrument] = price
        self._asof_ts = ts
        next_seq = self._event_seq + 1
        fill_digest = canonical_hash(
            "ledger_fill",
            {
                "bar_ts": ts,
                "client_order_id": checked_id,
                "event_seq": next_seq,
                "exit_reason": exit_reason,
                "instrument_id": checked_instrument,
                "px_micros": price,
                "qty_units": fill_qty,
                "side": side,
            },
        )
        fill = Fill(
            fill_id=f"fill-{fill_digest[:16]}",
            client_order_id=checked_id,
            instrument_id=checked_instrument,
            side=side,
            bar_ts=ts,
            qty_units=fill_qty,
            ref_px_micros=price,
            px_micros=price,
            notional_micros=notional_micros,
            commission_micros=0,
            reg_fee_micros=0,
            slippage_micros=0,
            partial=partial,
            liquidity="taker",
            exit_reason=exit_reason,
        )
        self._fills.append(fill)
        if cum_filled_units is not None:
            self._broker_fill_cum[checked_id] = cum_filled_units
            self._broker_fills[(checked_id, cum_filled_units)] = fill
        self._append_event(
            event_type="FILL",
            asof_ts=ts,
            instrument_id=checked_instrument,
            payload=fill.to_canonical(),
        )
        return fill

    def position_bars_held(self, instrument_id: str) -> int:
        """Return completed bars held since entry fill for an open position (or 0)."""
        _require_nonempty_str(instrument_id, name="instrument_id")
        meta = self._position_meta.get(instrument_id)
        return 0 if meta is None else meta.bars_held

    def set_stop(
        self,
        instrument_id: str,
        stop_micros: int | None,
        *,
        asof_ts: int,
    ) -> LedgerEvent:
        """Set or clear a stop on an open position (first live on bar ``t+1``)."""
        _require_nonempty_str(instrument_id, name="instrument_id")
        ts = _require_ts(asof_ts, name="asof_ts")
        if stop_micros is not None:
            _require_int(stop_micros, name="stop_micros", minimum=1)
        if self._asof_ts is not None and ts < self._asof_ts:
            raise ValueError(
                "stop update asof_ts cannot move backwards relative to ledger asof_ts"
            )
        existing = self._positions.get(instrument_id)
        meta = self._position_meta.get(instrument_id)
        if existing is None or meta is None:
            raise ValueError(
                f"cannot set stop without an open position for {instrument_id}"
            )
        self._asof_ts = ts
        self._positions[instrument_id] = Position(
            instrument_id=existing.instrument_id,
            qty_units=existing.qty_units,
            cost_basis_micros=existing.cost_basis_micros,
            gross_cost_basis_micros=existing.gross_cost_basis_micros,
            stop_micros=stop_micros,
            horizon_bars=existing.horizon_bars,
        )
        meta.stop_set_asof_ts = ts if stop_micros is not None else None
        return self._append_event(
            event_type="STOP_UPDATED",
            asof_ts=ts,
            instrument_id=instrument_id,
            payload={
                "stop_micros": stop_micros,
                "stop_set_asof_ts": meta.stop_set_asof_ts,
            },
        )

    def submit_order(self, order: Order) -> LedgerEvent:
        """Accept a pending order for future execution (strictly next-bar open)."""
        if not isinstance(order, Order):
            raise TypeError("order must be an Order instance")
        if self._asof_ts is not None and order.created_asof_ts < self._asof_ts:
            raise ValueError(
                "order created_asof_ts cannot move backwards relative to ledger asof_ts"
            )
        if order.client_order_id in self._seen_order_ids:
            raise ValueError(f"duplicate client_order_id: {order.client_order_id}")
        if order.tif == "CARRY" and self._effective_carry_bars(order) == 0:
            raise ValueError(
                "tif='CARRY' requires positive carry_bars or default_carry_bars"
            )
        prev_open = self._last_bar_ts_open.get(order.instrument_id)
        if prev_open is not None and order.earliest_fill_bar_ts <= prev_open:
            raise ValueError(
                "order earliest_fill_bar_ts must be after the latest processed bar open"
            )
        self._asof_ts = order.created_asof_ts
        self._seen_order_ids.add(order.client_order_id)
        if order.instrument_id in self._delisted_instruments:
            self._record_reject(
                order,
                asof_ts=order.created_asof_ts,
                reason="delisted",
                detail=f"instrument {order.instrument_id} is delisted",
            )
            return self._events[-1]
        self._open_orders.append(order)
        event = self._append_event(
            event_type="ORDER_ACCEPTED",
            asof_ts=order.created_asof_ts,
            instrument_id=order.instrument_id,
            payload=order.to_canonical(),
        )
        self._order_accepted_seq[order.client_order_id] = event.event_seq
        return event

    def schedule_corporate_actions(
        self,
        actions: Sequence[CorporateAction],
    ) -> None:
        """Queue corporate actions to trigger automatically in ``process_bars()``."""
        if isinstance(actions, (str, bytes)) or not isinstance(actions, Sequence):
            raise TypeError("actions must be a sequence of CorporateAction")
        validated: list[CorporateAction] = []
        for raw_action in actions:
            action = _require_corporate_action(raw_action)
            action_ts = _corporate_action_ts(action)
            if self._asof_ts is not None and action_ts < self._asof_ts:
                raise ValueError(
                    "corporate action timestamp cannot be earlier than ledger asof_ts"
                )
            if action.instrument_id in self._delisted_instruments:
                raise ValueError(
                    "cannot schedule corporate action for already delisted "
                    f"instrument: {action.instrument_id}"
                )
            validated.append(action)
        self._scheduled_actions.extend(validated)

    def apply_corporate_actions(
        self,
        actions: Sequence[CorporateAction],
        *,
        asof_ts: int | None = None,
        bar_open_prices: Mapping[str, int] | None = None,
    ) -> tuple[LedgerEvent, ...]:
        """Apply a batch of corporate actions deterministically and verify T6."""
        if isinstance(actions, (str, bytes)) or not isinstance(actions, Sequence):
            raise TypeError("actions must be a sequence of CorporateAction")
        resolved_asof: int | None = None
        if asof_ts is not None:
            resolved_asof = _require_ts(asof_ts, name="asof_ts")
            if self._asof_ts is not None and resolved_asof < self._asof_ts:
                raise ValueError(
                    "corporate action asof_ts cannot move backwards relative to "
                    "ledger asof_ts"
                )
        resolved_open_prices: dict[str, int] | None = None
        if bar_open_prices is not None:
            if not isinstance(bar_open_prices, Mapping):
                raise TypeError("bar_open_prices must be a mapping or None")
            resolved_open_prices = {
                _require_nonempty_str(sym, name="instrument_id"): _require_int(
                    px, name="bar_open_px_micros", minimum=1
                )
                for sym, px in bar_open_prices.items()
            }

        validated = self._validate_corporate_action_batch(
            actions,
            max_asof_ts=resolved_asof,
            bar_open_prices=resolved_open_prices,
        )
        start_idx = len(self._events)
        for action in validated:
            action_ts = _corporate_action_ts(action)
            self._settle_pending_dividends(action_ts)
            self._apply_single_corporate_action(
                action,
                bar_open_prices=resolved_open_prices,
                fills_by_sym=None,
                cancels_by_sym=None,
            )
        if resolved_asof is not None:
            self._settle_pending_dividends(resolved_asof)
            if self._asof_ts is None or resolved_asof > self._asof_ts:
                self._asof_ts = resolved_asof
        self.check_conservation()
        return tuple(self._events[start_idx:])

    def submit_signal_exit(
        self,
        instrument_id: str,
        *,
        asof_ts: int,
        client_order_id: str,
        signal_id: str,
        qty_units: int | None = None,
        earliest_fill_bar_ts: int | None = None,
        carry_bars: int | None = None,
    ) -> LedgerEvent | None:
        """Submit a ``SELL`` signal exit order for next-bar open execution.

        When ``qty_units`` is ``None``, exits the full open position (returns
        ``None`` without emitting an order if the position is already flat).
        """
        _require_nonempty_str(instrument_id, name="instrument_id")
        ts = _require_ts(asof_ts, name="asof_ts")
        if qty_units is None:
            existing = self._positions.get(instrument_id)
            if existing is None:
                return None
            resolved_qty = existing.qty_units
        else:
            resolved_qty = _require_int(qty_units, name="qty_units", minimum=1)
        earliest = ts + 1 if earliest_fill_bar_ts is None else earliest_fill_bar_ts
        order = Order(
            client_order_id=client_order_id,
            signal_id=signal_id,
            instrument_id=instrument_id,
            side="SELL",
            qty_units=resolved_qty,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=ts,
            earliest_fill_bar_ts=earliest,
            exit_reason="signal",
            tif="CARRY" if carry_bars is not None and carry_bars > 0 else "DAY",
            carry_bars=carry_bars,
        )
        return self.submit_order(order)

    def on_bar(
        self,
        bar: MarketBar,
        *,
        asof_ts: int | None = None,
        corporate_actions: Sequence[CorporateAction] = (),
    ) -> BarResult:
        """Process one bar using the exact same multi-phase pipeline as batch mode."""
        return self.process_bars(
            (bar,),
            asof_ts=asof_ts,
            corporate_actions=corporate_actions,
        )[0]

    def process_bars(
        self,
        bars: Sequence[MarketBar],
        *,
        asof_ts: int | None = None,
        corporate_actions: Sequence[CorporateAction] = (),
    ) -> tuple[BarResult, ...]:
        """Process a bar batch deterministically in multi-phase symbol-order-safe mode.

        Execution phases across all bars (sorted by ``instrument_id`` within each):
        - Phase 0: raw-bar guard (T9), pending dividend settlements due at open,
          and corporate actions (splits, dividends, open-time delistings /
          unmodelled actions) strictly before open fills.
        - Phase 1a: open ``SELL`` fills (signal / horizon exits), releasing cash
          before any cross-symbol ``BUY`` entries check available cash.
        - Phase 1b: open ``BUY`` fills.
        - Phase 2: intraday stop checks on remaining open positions (never
          double-selling a position already closed at open; gap-down fills at
          ``min(open, stop)``).
        - Phase 3: end-of-bar unfilled remainder cancellations, close marks,
          close-time pending dividend settlement & delisting actions, position
          age increment, and horizon-exit generation.
        """
        raw_bars = validate_raw_bars(bars)
        if isinstance(corporate_actions, (str, bytes)) or not isinstance(
            corporate_actions, Sequence
        ):
            raise TypeError("corporate_actions must be a sequence of CorporateAction")

        seen_instruments: set[str] = set()
        validated_pairs: list[tuple[MarketBar, int]] = []
        for bar in raw_bars:
            effective_asof_ts = self._validate_bar_arrival(bar, asof_ts=asof_ts)
            if bar.instrument_id in seen_instruments:
                raise ValueError(
                    f"duplicate instrument_id in bar batch: {bar.instrument_id}"
                )
            seen_instruments.add(bar.instrument_id)
            validated_pairs.append((bar, effective_asof_ts))

        if not validated_pairs:
            if corporate_actions:
                self.apply_corporate_actions(corporate_actions, asof_ts=asof_ts)
            return ()

        validated_pairs.sort(key=lambda pair: pair[0].instrument_id)
        if asof_ts is None:
            for index in range(1, len(validated_pairs)):
                if validated_pairs[index][1] < validated_pairs[index - 1][1]:
                    raise ValueError(
                        "sorted bar batch has decreasing available_ts; "
                        "pass explicit asof_ts"
                    )

        bars_by_sym = {bar.instrument_id: bar for bar, _ in validated_pairs}
        asof_by_sym = {bar.instrument_id: eff for bar, eff in validated_pairs}
        bar_open_prices = {
            bar.instrument_id: bar.open_micros for bar, _ in validated_pairs
        }
        min_bar_open = min(bar.bar_ts_open for bar, _ in validated_pairs)
        max_effective_asof = max(eff for _, eff in validated_pairs)

        due_scheduled: list[CorporateAction] = []
        remaining_scheduled: list[CorporateAction] = []
        for sched in self._scheduled_actions:
            sched_ts = _corporate_action_ts(sched)
            sym = sched.instrument_id
            if isinstance(sched, (SplitAction, DividendAction)):
                cutoff = (
                    bars_by_sym[sym].bar_ts_open
                    if sym in bars_by_sym
                    else max_effective_asof
                )
            else:
                cutoff = asof_by_sym[sym] if sym in asof_by_sym else max_effective_asof
            if sched_ts <= cutoff:
                due_scheduled.append(sched)
            else:
                remaining_scheduled.append(sched)

        combined_actions = [*due_scheduled, *corporate_actions]
        validated_actions = self._validate_corporate_action_batch(
            combined_actions,
            max_asof_ts=max_effective_asof,
            bar_open_prices=bar_open_prices,
        )

        phase0_actions: list[CorporateAction] = []
        phase3_actions_by_sym: dict[str, list[CorporateAction]] = {
            bar.instrument_id: [] for bar, _ in validated_pairs
        }
        phase3_extra_actions: list[CorporateAction] = []
        for action in validated_actions:
            if isinstance(action, (SplitAction, DividendAction)):
                phase0_actions.append(action)
            else:
                action_ts = _corporate_action_ts(action)
                sym = action.instrument_id
                if sym in bars_by_sym:
                    if action_ts <= bars_by_sym[sym].bar_ts_open:
                        phase0_actions.append(action)
                    else:
                        phase3_actions_by_sym[sym].append(action)
                elif action_ts <= min_bar_open:
                    phase0_actions.append(action)
                else:
                    phase3_extra_actions.append(action)

        # Commit scheduled-action extraction now that all validation succeeded.
        self._scheduled_actions = remaining_scheduled

        fills_by_sym: dict[str, list[Fill]] = {
            bar.instrument_id: [] for bar, _ in validated_pairs
        }
        rejects_by_sym: dict[str, list[OrderReject]] = {
            bar.instrument_id: [] for bar, _ in validated_pairs
        }
        cancels_by_sym: dict[str, list[OrderCancel]] = {
            bar.instrument_id: [] for bar, _ in validated_pairs
        }
        eob_cancels_by_sym: dict[str, list[tuple[Order, int, int, str, str]]] = {
            bar.instrument_id: [] for bar, _ in validated_pairs
        }
        remaining_bar_cap: dict[str, int | None] = {}
        eligible_sells: dict[str, list[Order]] = {}
        eligible_buys: dict[str, list[Order]] = {}
        executed_exit_by_sym: dict[str, tuple[str, ExitReason, int]] = {}

        # Phase 0: pending dividends due at open & open-time corporate actions
        self._settle_pending_dividends(min_bar_open)
        for action in phase0_actions:
            self._settle_pending_dividends(_corporate_action_ts(action))
            self._apply_single_corporate_action(
                action,
                bar_open_prices=bar_open_prices,
                fills_by_sym=fills_by_sym,
                cancels_by_sym=cancels_by_sym,
            )

        # Pre-phase: register bar opens/marks and extract eligible open orders
        cap_ppm = self._execution_config.participation_cap_ppm
        all_eligible_ids: set[str] = set()

        for bar, _ in validated_pairs:
            sym = bar.instrument_id
            self._last_bar_ts_open[sym] = bar.bar_ts_open
            self._last_bar_ts_close[sym] = bar.bar_ts_close
            self._last_bar_volume_units[sym] = bar.volume_units
            if sym not in self._delisted_instruments:
                self._last_mark_micros[sym] = bar.open_micros

            if cap_ppm is None:
                remaining_bar_cap[sym] = None
            elif bar.volume_units is None:
                remaining_bar_cap[sym] = None
            else:
                remaining_bar_cap[sym] = (cap_ppm * bar.volume_units) // MICRO

            eligible = self._select_fill_orders(bar)
            sells: list[Order] = []
            buys: list[Order] = []
            for order in eligible:
                all_eligible_ids.add(order.client_order_id)
                if order.side == "SELL":
                    sells.append(order)
                else:
                    buys.append(order)
            sells.sort(key=self._order_seq_key)
            buys.sort(key=self._order_seq_key)
            eligible_sells[sym] = sells
            eligible_buys[sym] = buys

        if all_eligible_ids:
            self._open_orders = [
                order
                for order in self._open_orders
                if order.client_order_id not in all_eligible_ids
            ]

        # Phase 1a: open SELL fills across all symbols (sorted by instrument_id)
        for bar, _ in validated_pairs:
            sym = bar.instrument_id
            for order in eligible_sells[sym]:
                self._execute_open_order(
                    order,
                    bar,
                    remaining_bar_cap=remaining_bar_cap,
                    fills_out=fills_by_sym[sym],
                    rejects_out=rejects_by_sym[sym],
                    cancels_out=cancels_by_sym[sym],
                    eob_cancels_out=eob_cancels_by_sym[sym],
                    executed_exit_by_sym=executed_exit_by_sym,
                )

        # Phase 1b: open BUY fills across all symbols (sorted by instrument_id)
        for bar, _ in validated_pairs:
            sym = bar.instrument_id
            for order in eligible_buys[sym]:
                self._execute_open_order(
                    order,
                    bar,
                    remaining_bar_cap=remaining_bar_cap,
                    fills_out=fills_by_sym[sym],
                    rejects_out=rejects_by_sym[sym],
                    cancels_out=cancels_by_sym[sym],
                    eob_cancels_out=eob_cancels_by_sym[sym],
                    executed_exit_by_sym=executed_exit_by_sym,
                )

        # Phase 2: intraday stop checks across all symbols (sorted by instrument_id)
        for bar, _ in validated_pairs:
            sym = bar.instrument_id
            self._check_intraday_stop(
                bar,
                remaining_bar_cap=remaining_bar_cap,
                fills_out=fills_by_sym[sym],
                rejects_out=rejects_by_sym[sym],
                cancels_out=cancels_by_sym[sym],
            )

        # Phase 3: end-of-bar cancellations, close marks, close actions & horizon exits
        for bar, effective_asof_ts in validated_pairs:
            sym = bar.instrument_id
            self._asof_ts = effective_asof_ts

            for (
                order,
                cancelled_qty,
                filled_qty,
                reason,
                detail,
            ) in eob_cancels_by_sym[sym]:
                cancels_by_sym[sym].append(
                    self._record_cancel(
                        order,
                        cancelled_qty_units=cancelled_qty,
                        filled_qty_units=filled_qty,
                        asof_ts=effective_asof_ts,
                        reason=reason,
                        detail=detail,
                    )
                )

            if sym not in self._delisted_instruments:
                self._last_mark_micros[sym] = bar.close_micros
            self._append_event(
                event_type="BAR_MARKED",
                asof_ts=effective_asof_ts,
                instrument_id=sym,
                payload={
                    "bar_ts_close": bar.bar_ts_close,
                    "bar_ts_open": bar.bar_ts_open,
                    "close_micros": bar.close_micros,
                    "open_micros": bar.open_micros,
                },
            )

            self._settle_pending_dividends(effective_asof_ts)
            for action in phase3_actions_by_sym[sym]:
                self._apply_single_corporate_action(
                    action,
                    bar_open_prices=bar_open_prices,
                    fills_by_sym=fills_by_sym,
                    cancels_by_sym=cancels_by_sym,
                )

            self._advance_horizon_at_close(
                bar,
                effective_asof_ts=effective_asof_ts,
                cancels_out=cancels_by_sym[sym],
            )

        for action in phase3_extra_actions:
            self._settle_pending_dividends(_corporate_action_ts(action))
            self._apply_single_corporate_action(
                action,
                bar_open_prices=bar_open_prices,
                fills_by_sym=fills_by_sym,
                cancels_by_sym=cancels_by_sym,
            )
        self._settle_pending_dividends(max_effective_asof)

        self.check_conservation()
        return tuple(
            BarResult(
                bar=bar,
                asof_ts=effective_asof_ts,
                fills=tuple(fills_by_sym[bar.instrument_id]),
                rejects=tuple(rejects_by_sym[bar.instrument_id]),
                cancels=tuple(cancels_by_sym[bar.instrument_id]),
            )
            for bar, effective_asof_ts in validated_pairs
        )

    def record_llm_cost(
        self,
        cost_micros: int,
        asof_ts: int,
        *,
        model: str = "",
        detail: str = "",
    ) -> LedgerEvent:
        """Record an explicit LLM cost line item (deducts cash, never a trade)."""
        cost = _require_int(cost_micros, name="cost_micros", minimum=0)
        ts = _require_ts(asof_ts, name="asof_ts")
        _require_str(model, name="model")
        _require_str(detail, name="detail")
        if self._asof_ts is not None and ts < self._asof_ts:
            raise ValueError(
                "llm cost asof_ts cannot move backwards relative to ledger asof_ts"
            )
        new_cash = _require_int(self._cash_micros - cost, name="cash_micros")
        new_llm_total = _require_int(
            self._llm_cost_total_micros + cost,
            name="llm_cost_total_micros",
            minimum=0,
        )
        self._asof_ts = ts
        self._cash_micros = new_cash
        self._llm_cost_total_micros = new_llm_total
        event = self._append_event(
            event_type="LLM_COST",
            asof_ts=ts,
            instrument_id=None,
            payload={
                "cost_micros": cost,
                "detail": detail,
                "model": model,
            },
        )
        self.check_conservation()
        return event

    def snapshot(self) -> LedgerSnapshot:
        """Return an immutable, canonically ordered point-in-time snapshot."""
        positions_sorted = tuple(
            self._positions[instrument_id] for instrument_id in sorted(self._positions)
        )
        positions_value = 0
        unrealized_net = 0
        unrealized_gross = 0
        for position in positions_sorted:
            mark_px = self._last_mark_micros[position.instrument_id]
            mark_val = _notional_micros(position.qty_units, mark_px)
            positions_value += mark_val
            unrealized_net += mark_val - position.cost_basis_micros
            unrealized_gross += mark_val - position.gross_cost_basis_micros
        positions_value = _require_int(
            positions_value, name="positions_value_micros", minimum=0
        )
        equity = _require_int(self._cash_micros + positions_value, name="equity_micros")
        unrealized_net = _require_int(unrealized_net, name="unrealized_pnl_micros")
        unrealized_gross = _require_int(
            unrealized_gross, name="gross_unrealized_pnl_micros"
        )
        marks_sorted = MappingProxyType(
            {
                instrument_id: self._last_mark_micros[instrument_id]
                for instrument_id in sorted(self._last_mark_micros)
            }
        )
        return LedgerSnapshot(
            asof_ts=self._asof_ts,
            event_seq=self._event_seq,
            initial_cash_micros=self._initial_cash_micros,
            cash_micros=self._cash_micros,
            positions_value_micros=positions_value,
            equity_micros=equity,
            realized_pnl_micros=self._realized_pnl_micros,
            unrealized_pnl_micros=unrealized_net,
            gross_realized_pnl_micros=self._gross_realized_pnl_micros,
            gross_unrealized_pnl_micros=unrealized_gross,
            fees_total_micros=self._fees_total_micros,
            slippage_total_micros=self._slippage_total_micros,
            llm_cost_total_micros=self._llm_cost_total_micros,
            positions=positions_sorted,
            open_orders=tuple(self._open_orders),
            last_mark_micros=marks_sorted,
            closed_trades_count=len(self._closed_trades),
            dividends_total_micros=self._dividends_total_micros,
        )

    def check_conservation(self) -> LedgerSnapshot:
        """Assert both exact net and gross conservation identities (0 tolerance)."""
        snap = self.snapshot()
        lhs = snap.cash_micros + snap.positions_value_micros - snap.initial_cash_micros
        rhs_net = (
            snap.realized_pnl_micros
            + snap.unrealized_pnl_micros
            + snap.dividends_total_micros
            - snap.llm_cost_total_micros
        )
        if lhs != rhs_net:
            raise ConservationError(
                f"net conservation violated: lhs={lhs} != rhs_net={rhs_net}"
            )
        rhs_gross = (
            snap.gross_realized_pnl_micros
            + snap.gross_unrealized_pnl_micros
            + snap.dividends_total_micros
            - snap.fees_total_micros
            - snap.llm_cost_total_micros
        )
        if lhs != rhs_gross:
            raise ConservationError(
                f"gross conservation violated: lhs={lhs} != rhs_gross={rhs_gross}"
            )
        return snap

    def finalize_run(self) -> EndOfRunSummary:
        """Mark end-of-run state without forced liquidation and verify T6.

        Open positions remain open, marked at their final close
        (``last_mark_micros``), with their PnL reported as unrealized.
        ``closed_trades`` / ``trades`` counts only completed round-trips.
        """
        snap = self.check_conservation()
        return EndOfRunSummary(
            asof_ts=snap.asof_ts,
            event_seq=snap.event_seq,
            initial_cash_micros=snap.initial_cash_micros,
            cash_micros=snap.cash_micros,
            positions_value_micros=snap.positions_value_micros,
            equity_micros=snap.equity_micros,
            realized_pnl_micros=snap.realized_pnl_micros,
            unrealized_pnl_micros=snap.unrealized_pnl_micros,
            gross_realized_pnl_micros=snap.gross_realized_pnl_micros,
            gross_unrealized_pnl_micros=snap.gross_unrealized_pnl_micros,
            fees_total_micros=snap.fees_total_micros,
            slippage_total_micros=snap.slippage_total_micros,
            llm_cost_total_micros=snap.llm_cost_total_micros,
            closed_trades=len(self._closed_trades),
            open_positions=snap.positions,
            last_mark_micros=snap.last_mark_micros,
            state_hash=self.state_hash(),
            dividends_total_micros=snap.dividends_total_micros,
            unmodelled_corporate_actions=tuple(self._unmodelled_corporate_actions),
        )

    def forced_liquidation_sensitivity(self) -> ForcedLiquidationSensitivity:
        """Estimate end-of-run forced liquidation at final close without mutating state.

        Applies full ``CostModel`` exit spread, slippage, impact (using the
        final bar's ``volume_units``), and round-up fees to each open position.
        Strictly separate from default ledger state.
        """
        snap = self.check_conservation()
        est_cash = snap.cash_micros
        est_realized = snap.realized_pnl_micros
        est_gross_realized = snap.gross_realized_pnl_micros
        extra_fees = 0
        extra_slippage = 0
        unliquidatable_value = 0
        estimates: list[ForcedLiquidationPositionEstimate] = []
        unliquidatable: list[str] = []

        for position in snap.positions:
            sym = position.instrument_id
            mark_px = self._last_mark_micros[sym]
            mark_val = _notional_micros(position.qty_units, mark_px)
            last_vol = self._last_bar_volume_units.get(sym)
            est_px, price_error = self._compute_fill_price_with_volume(
                "SELL",
                mark_px,
                position.qty_units,
                last_vol,
            )
            if est_px is None or price_error is not None:
                unliquidatable.append(sym)
                unliquidatable_value += mark_val
                continue

            est_notional = _notional_micros(position.qty_units, est_px)
            est_comm, est_reg = self._compute_fees(
                "SELL", position.qty_units, est_notional
            )
            est_total_fee = _require_int(
                est_comm + est_reg, name="est_total_fee", minimum=0
            )
            est_slip = _require_int(
                mark_val - est_notional, name="est_slippage_micros", minimum=0
            )
            est_pnl = _require_int(
                est_notional - position.cost_basis_micros - est_total_fee,
                name="est_realized_pnl_micros",
            )
            est_gross_pnl = _require_int(
                est_notional - position.gross_cost_basis_micros,
                name="est_gross_realized_pnl_micros",
            )
            est_cash = _require_int(
                est_cash + est_notional - est_total_fee,
                name="liquidated_cash_micros",
            )
            est_realized = _require_int(
                est_realized + est_pnl, name="est_realized_pnl_micros"
            )
            est_gross_realized = _require_int(
                est_gross_realized + est_gross_pnl,
                name="est_gross_realized_pnl_micros",
            )
            extra_fees = _require_int(
                extra_fees + est_total_fee, name="extra_fees_micros", minimum=0
            )
            extra_slippage = _require_int(
                extra_slippage + est_slip, name="extra_slippage_micros", minimum=0
            )
            estimates.append(
                ForcedLiquidationPositionEstimate(
                    instrument_id=sym,
                    qty_units=position.qty_units,
                    mark_px_micros=mark_px,
                    est_fill_px_micros=est_px,
                    est_notional_micros=est_notional,
                    est_commission_micros=est_comm,
                    est_reg_fee_micros=est_reg,
                    est_slippage_micros=est_slip,
                    est_realized_pnl_micros=est_pnl,
                )
            )

        liquidated_equity = _require_int(
            est_cash + unliquidatable_value, name="liquidated_equity_micros"
        )
        liquidation_cost = _require_int(
            snap.equity_micros - liquidated_equity,
            name="liquidation_cost_micros",
            minimum=0,
        )
        return ForcedLiquidationSensitivity(
            asof_ts=snap.asof_ts,
            base_equity_micros=snap.equity_micros,
            liquidated_cash_micros=est_cash,
            liquidated_equity_micros=liquidated_equity,
            liquidation_cost_micros=liquidation_cost,
            extra_fees_micros=extra_fees,
            extra_slippage_micros=extra_slippage,
            est_realized_pnl_micros=est_realized,
            est_gross_realized_pnl_micros=est_gross_realized,
            est_closed_trades=len(self._closed_trades) + len(estimates),
            liquidated_positions=tuple(estimates),
            unliquidatable_instruments=tuple(unliquidatable),
        )

    def delisting_haircut_sensitivity(
        self,
        haircut_ppm: int,
        *,
        instruments: Sequence[str] | None = None,
    ) -> DelistingHaircutSensitivity:
        """Re-price recorded delisting forced exits under ``haircut_ppm`` without
        mutating ledger state."""
        target_haircut = _require_int(
            haircut_ppm, name="haircut_ppm", minimum=0, maximum=MICRO
        )
        instrument_filter: frozenset[str] | None = None
        if instruments is not None:
            if isinstance(instruments, (str, bytes)) or not isinstance(
                instruments, Sequence
            ):
                raise TypeError("instruments must be a sequence of str or None")
            instrument_filter = frozenset(
                _require_nonempty_str(sym, name="instrument_id") for sym in instruments
            )

        snap = self.check_conservation()
        delta_cash = 0
        delta_gross = 0
        delta_fees = 0
        exit_estimates: list[DelistingHaircutExitEstimate] = []

        for rec in self._delisting_exits:
            if instrument_filter is not None and rec.instrument_id not in (
                instrument_filter
            ):
                continue
            alt_px = _require_int(
                (rec.base_px_micros * (MICRO - target_haircut)) // MICRO,
                name="counterfactual_px_micros",
                minimum=0,
            )
            alt_notional = _notional_micros(rec.qty_units, alt_px)
            if self._execution_config.delist_apply_exit_fees:
                alt_comm, alt_reg = self._compute_fees(
                    "SELL", rec.qty_units, alt_notional
                )
                alt_fees = _require_int(
                    alt_comm + alt_reg, name="counterfactual_fees_micros", minimum=0
                )
            else:
                alt_fees = 0
            actual_net = rec.notional_micros - rec.fees_micros
            alt_net = alt_notional - alt_fees
            net_delta = _require_int(alt_net - actual_net, name="net_delta_micros")
            gross_delta = _require_int(
                alt_notional - rec.notional_micros, name="gross_delta_micros"
            )
            fee_delta = _require_int(alt_fees - rec.fees_micros, name="fee_delta")
            delta_cash = _require_int(delta_cash + net_delta, name="delta_cash")
            delta_gross = _require_int(delta_gross + gross_delta, name="delta_gross")
            delta_fees = _require_int(delta_fees + fee_delta, name="delta_fees")
            exit_estimates.append(
                DelistingHaircutExitEstimate(
                    instrument_id=rec.instrument_id,
                    delist_ts=rec.delist_ts,
                    qty_units=rec.qty_units,
                    base_px_micros=rec.base_px_micros,
                    applied_haircut_ppm=rec.applied_haircut_ppm,
                    counterfactual_haircut_ppm=target_haircut,
                    actual_px_micros=rec.px_micros,
                    counterfactual_px_micros=alt_px,
                    actual_notional_micros=rec.notional_micros,
                    counterfactual_notional_micros=alt_notional,
                    actual_fees_micros=rec.fees_micros,
                    counterfactual_fees_micros=alt_fees,
                    net_delta_micros=net_delta,
                )
            )

        return DelistingHaircutSensitivity(
            asof_ts=snap.asof_ts,
            haircut_ppm=target_haircut,
            base_cash_micros=snap.cash_micros,
            base_equity_micros=snap.equity_micros,
            adjusted_cash_micros=_require_int(
                snap.cash_micros + delta_cash, name="adjusted_cash_micros"
            ),
            adjusted_equity_micros=_require_int(
                snap.equity_micros + delta_cash, name="adjusted_equity_micros"
            ),
            equity_delta_micros=delta_cash,
            adjusted_realized_pnl_micros=_require_int(
                snap.realized_pnl_micros + delta_cash,
                name="adjusted_realized_pnl_micros",
            ),
            adjusted_gross_realized_pnl_micros=_require_int(
                snap.gross_realized_pnl_micros + delta_gross,
                name="adjusted_gross_realized_pnl_micros",
            ),
            fee_delta_micros=delta_fees,
            delisted_exits=tuple(exit_estimates),
        )

    def events_hash(self) -> str:
        """Return canonical SHA-256 hash over the entire ordered event log."""
        return canonical_hash(
            "ledger_events", [event.to_canonical() for event in self._events]
        )

    def state_hash(self) -> str:
        """Return canonical SHA-256 hash over snapshot, config, trades, and events."""
        return canonical_hash(
            "ledger_state",
            {
                "closed_trades": [
                    trade.to_canonical() for trade in self._closed_trades
                ],
                "cost_model": self._cost_model.to_canonical(),
                "delisted_instruments": sorted(self._delisted_instruments),
                "events": [event.to_canonical() for event in self._events],
                "execution_config": self._execution_config.to_canonical(),
                "pending_dividends": [
                    item.to_canonical() for item in self._pending_dividends
                ],
                "snapshot": self.snapshot().to_canonical(),
                "unmodelled_corporate_actions": [
                    item.to_canonical() for item in self._unmodelled_corporate_actions
                ],
            },
        )

    def _order_seq_key(self, order: Order) -> int:
        return self._order_accepted_seq.get(order.client_order_id, MAX_INT64)

    def _effective_carry_bars(self, order: Order) -> int:
        if order.carry_bars is not None:
            return order.carry_bars
        return self._execution_config.default_carry_bars

    def _validate_bar_arrival(self, bar: MarketBar, *, asof_ts: int | None) -> int:
        if not isinstance(bar, MarketBar):
            raise TypeError("bar must be a MarketBar instance")
        if bar.adjusted or bar.price_adjustment not in _VALID_PRICE_ADJUSTMENTS:
            raise ValueError(
                f"adjusted bar rejected fail-closed for {bar.instrument_id}"
            )
        effective_asof_ts = (
            bar.available_ts
            if asof_ts is None
            else _require_ts(asof_ts, name="asof_ts")
        )
        if bar.available_ts > effective_asof_ts:
            raise ValueError("future bar rejected: bar.available_ts exceeds asof_ts")
        if self._asof_ts is not None and effective_asof_ts < self._asof_ts:
            raise ValueError("asof_ts must be monotonically non-decreasing across bars")
        prev_open = self._last_bar_ts_open.get(bar.instrument_id)
        if prev_open is not None and bar.bar_ts_open <= prev_open:
            raise ValueError(
                f"out-of-order or duplicate bar_ts_open for {bar.instrument_id}"
            )
        prev_close = self._last_bar_ts_close.get(bar.instrument_id)
        if prev_close is not None and bar.bar_ts_close < prev_close:
            raise ValueError(f"out-of-order bar_ts_close for {bar.instrument_id}")
        return effective_asof_ts

    def _validate_corporate_action_batch(
        self,
        actions: Sequence[CorporateAction],
        *,
        max_asof_ts: int | None,
        bar_open_prices: Mapping[str, int] | None,
    ) -> list[CorporateAction]:
        validated: list[CorporateAction] = []
        for raw_action in actions:
            action = _require_corporate_action(raw_action)
            action_ts = _corporate_action_ts(action)
            if self._asof_ts is not None and action_ts < self._asof_ts:
                raise ValueError(
                    "corporate action timestamp cannot move backwards relative to "
                    "ledger asof_ts"
                )
            if max_asof_ts is not None and action_ts > max_asof_ts:
                raise ValueError(
                    "future corporate action rejected: action timestamp exceeds asof_ts"
                )
            if action.instrument_id in self._delisted_instruments:
                raise ValueError(
                    "cannot apply corporate action to already delisted "
                    f"instrument: {action.instrument_id}"
                )
            validated.append(action)

        validated.sort(
            key=lambda item: (
                _corporate_action_ts(item),
                _corporate_action_priority(item),
                item.instrument_id,
            )
        )

        # Simulate batch invariants fail-closed before mutating ledger state.
        delisted_in_batch: set[str] = set()
        sim_qty: dict[str, int] = {
            sym: pos.qty_units for sym, pos in self._positions.items()
        }
        for action in validated:
            sym = action.instrument_id
            if sym in delisted_in_batch:
                raise ValueError(
                    f"conflicting or duplicate corporate action after delisting: {sym}"
                )
            if isinstance(action, SplitAction):
                qty = sim_qty.get(sym, 0)
                if qty > 0:
                    raw_scaled = qty * action.numerator
                    step = action.min_qty_step_units
                    new_qty = (raw_scaled // (action.denominator * step)) * step
                    rem_scaled = raw_scaled - new_qty * action.denominator
                    if rem_scaled > 0:
                        cil_px = action.cash_in_lieu_px_micros
                        if cil_px is None and bar_open_prices is not None:
                            cil_px = bar_open_prices.get(sym)
                        if cil_px is None:
                            raise ValueError(
                                f"split fractional remainder for {sym} requires "
                                "cash_in_lieu_px_micros or ex-date bar open price"
                            )
                    sim_qty[sym] = new_qty
            elif isinstance(action, (DelistingAction, UnmodelledCorporateAction)):
                explicit_px = (
                    action.delisting_price_micros
                    if isinstance(action, DelistingAction)
                    else action.exit_price_micros
                )
                has_price = explicit_px is not None or sym in self._last_mark_micros
                if sim_qty.get(sym, 0) > 0 and not has_price:
                    raise ValueError(
                        f"delisting price unavailable for open position {sym}: "
                        "pass delisting_price_micros or ensure last_mark_micros is set"
                    )
                delisted_in_batch.add(sym)
                sim_qty[sym] = 0

        return validated

    def _apply_single_corporate_action(
        self,
        action: CorporateAction,
        *,
        bar_open_prices: Mapping[str, int] | None,
        fills_by_sym: dict[str, list[Fill]] | None,
        cancels_by_sym: dict[str, list[OrderCancel]] | None,
    ) -> None:
        if isinstance(action, SplitAction):
            self._apply_split(
                action,
                bar_open_prices=bar_open_prices,
                cancels_by_sym=cancels_by_sym,
            )
        elif isinstance(action, DividendAction):
            self._apply_dividend(action)
        elif isinstance(action, DelistingAction):
            self._apply_delisting(
                action,
                fills_by_sym=fills_by_sym,
                cancels_by_sym=cancels_by_sym,
            )
        else:
            self._apply_unmodelled_action(
                action,
                fills_by_sym=fills_by_sym,
                cancels_by_sym=cancels_by_sym,
            )

    def _apply_split(
        self,
        action: SplitAction,
        *,
        bar_open_prices: Mapping[str, int] | None,
        cancels_by_sym: dict[str, list[OrderCancel]] | None,
    ) -> None:
        sym = action.instrument_id
        num = action.numerator
        den = action.denominator
        step = action.min_qty_step_units
        event_ts = (
            action.ex_date_ts
            if self._asof_ts is None
            else max(self._asof_ts, action.ex_date_ts)
        )
        self._asof_ts = event_ts

        existing = self._positions.get(sym)
        old_qty = 0
        new_qty = 0
        rem_scaled = 0
        cash_in_lieu = 0
        cil_px_used: int | None = None
        removed_basis = 0
        removed_gross_basis = 0
        realized_delta = 0
        gross_realized_delta = 0
        old_stop: int | None = None
        new_stop: int | None = None

        if existing is not None:
            old_qty = existing.qty_units
            old_stop = existing.stop_micros
            raw_scaled = old_qty * num
            new_qty = (raw_scaled // (den * step)) * step
            rem_scaled = raw_scaled - new_qty * den

            if rem_scaled > 0:
                cil_px = action.cash_in_lieu_px_micros
                if cil_px is None and bar_open_prices is not None:
                    cil_px = bar_open_prices.get(sym)
                if cil_px is None:
                    raise ValueError(
                        f"split fractional remainder for {sym} requires "
                        "cash_in_lieu_px_micros or ex-date bar open price"
                    )
                cil_px_used = cil_px
                cash_in_lieu = _require_int(
                    round_half_to_even(rem_scaled * cil_px, den * MICRO),
                    name="cash_in_lieu_micros",
                    minimum=0,
                )
                if new_qty == 0:
                    removed_basis = existing.cost_basis_micros
                    removed_gross_basis = existing.gross_cost_basis_micros
                else:
                    removed_basis = round_half_to_even(
                        existing.cost_basis_micros * rem_scaled,
                        raw_scaled,
                    )
                    removed_gross_basis = round_half_to_even(
                        existing.gross_cost_basis_micros * rem_scaled,
                        raw_scaled,
                    )
                remaining_basis = existing.cost_basis_micros - removed_basis
                remaining_gross_basis = (
                    existing.gross_cost_basis_micros - removed_gross_basis
                )
                realized_delta = cash_in_lieu - removed_basis
                gross_realized_delta = cash_in_lieu - removed_gross_basis
                self._cash_micros = _require_int(
                    self._cash_micros + cash_in_lieu, name="cash_micros"
                )
                self._realized_pnl_micros = _require_int(
                    self._realized_pnl_micros + realized_delta,
                    name="realized_pnl_micros",
                )
                self._gross_realized_pnl_micros = _require_int(
                    self._gross_realized_pnl_micros + gross_realized_delta,
                    name="gross_realized_pnl_micros",
                )
            else:
                remaining_basis = existing.cost_basis_micros
                remaining_gross_basis = existing.gross_cost_basis_micros

            if new_qty == 0:
                self._positions.pop(sym, None)
                self._position_meta.pop(sym, None)
            else:
                new_stop = (
                    None
                    if existing.stop_micros is None
                    else _require_int(
                        max(1, round_half_to_even(existing.stop_micros * den, num)),
                        name="stop_micros",
                        minimum=1,
                    )
                )
                self._positions[sym] = Position(
                    instrument_id=sym,
                    qty_units=new_qty,
                    cost_basis_micros=remaining_basis,
                    gross_cost_basis_micros=remaining_gross_basis,
                    stop_micros=new_stop,
                    horizon_bars=existing.horizon_bars,
                )
                meta = self._position_meta[sym]
                meta.entry_qty_units = _require_int(
                    max(1, (meta.entry_qty_units * num) // den),
                    name="entry_qty_units",
                    minimum=1,
                )
                if rem_scaled > 0:
                    meta.exit_proceeds_micros = _require_int(
                        meta.exit_proceeds_micros + cash_in_lieu,
                        name="exit_proceeds_micros",
                        minimum=0,
                    )
                    meta.realized_pnl_micros = _require_int(
                        meta.realized_pnl_micros + realized_delta,
                        name="trade_realized_pnl_micros",
                    )
                    meta.gross_realized_pnl_micros = _require_int(
                        meta.gross_realized_pnl_micros + gross_realized_delta,
                        name="trade_gross_realized_pnl_micros",
                    )

        old_mark = self._last_mark_micros.get(sym)
        new_mark: int | None = None
        if old_mark is not None:
            new_mark = _require_int(
                max(1, round_half_to_even(old_mark * den, num)),
                name="last_mark_micros",
                minimum=1,
            )
            self._last_mark_micros[sym] = new_mark

        rescaled_order_ids: list[str] = []
        cancelled_order_ids: list[str] = []
        updated_orders: list[Order] = []
        for order in self._open_orders:
            if order.instrument_id == sym and order.created_asof_ts < action.ex_date_ts:
                scaled_qty = ((order.qty_units * num) // (den * step)) * step
                if scaled_qty <= 0:
                    cancel = self._record_cancel(
                        order,
                        cancelled_qty_units=order.qty_units,
                        filled_qty_units=0,
                        asof_ts=event_ts,
                        reason="split_qty_rounded_to_zero",
                        detail=(
                            f"split {num}:{den} step={step} reduced "
                            f"qty {order.qty_units} to 0"
                        ),
                    )
                    cancelled_order_ids.append(order.client_order_id)
                    if cancels_by_sym is not None and sym in cancels_by_sym:
                        cancels_by_sym[sym].append(cancel)
                else:
                    scaled_stop = (
                        None
                        if order.stop_micros is None
                        else _require_int(
                            max(1, round_half_to_even(order.stop_micros * den, num)),
                            name="stop_micros",
                            minimum=1,
                        )
                    )
                    updated_orders.append(
                        Order(
                            client_order_id=order.client_order_id,
                            signal_id=order.signal_id,
                            instrument_id=order.instrument_id,
                            side=order.side,
                            qty_units=scaled_qty,
                            order_type=order.order_type,
                            created_asof_ts=order.created_asof_ts,
                            earliest_fill_bar_ts=order.earliest_fill_bar_ts,
                            exit_reason=order.exit_reason,
                            stop_micros=scaled_stop,
                            horizon_bars=order.horizon_bars,
                            tif=order.tif,
                            carry_bars=order.carry_bars,
                        )
                    )
                    rescaled_order_ids.append(order.client_order_id)
            else:
                updated_orders.append(order)
        self._open_orders = updated_orders

        self._append_event(
            event_type="CORPORATE_ACTION_SPLIT",
            asof_ts=event_ts,
            instrument_id=sym,
            payload={
                "cancelled_order_ids": cancelled_order_ids,
                "cash_in_lieu_micros": cash_in_lieu,
                "cash_in_lieu_px_micros": cil_px_used,
                "denominator": den,
                "ex_date_ts": action.ex_date_ts,
                "gross_realized_pnl_delta_micros": gross_realized_delta,
                "min_qty_step_units": step,
                "new_mark_micros": new_mark,
                "new_qty_units": new_qty,
                "new_stop_micros": new_stop,
                "numerator": num,
                "old_mark_micros": old_mark,
                "old_qty_units": old_qty,
                "old_stop_micros": old_stop,
                "realized_pnl_delta_micros": realized_delta,
                "removed_basis_micros": removed_basis,
                "removed_gross_basis_micros": removed_gross_basis,
                "rescaled_order_ids": rescaled_order_ids,
            },
        )

    def _apply_dividend(self, action: DividendAction) -> None:
        sym = action.instrument_id
        event_ts = (
            action.ex_date_ts
            if self._asof_ts is None
            else max(self._asof_ts, action.ex_date_ts)
        )
        self._asof_ts = event_ts

        existing = self._positions.get(sym)
        held_qty = 0 if existing is None else existing.qty_units
        dividend_micros = _require_int(
            (held_qty * action.cash_per_unit_micros) // MICRO,
            name="dividend_micros",
            minimum=0,
        )
        timing = self._execution_config.dividend_credit_timing

        if held_qty == 0 or dividend_micros == 0:
            self._append_event(
                event_type="CORPORATE_ACTION_DIVIDEND",
                asof_ts=event_ts,
                instrument_id=sym,
                payload={
                    "amount_micros": 0,
                    "cash_per_unit_micros": action.cash_per_unit_micros,
                    "credit_timing": timing,
                    "credited": False,
                    "dividend_id": None,
                    "eligible_qty_units": held_qty,
                    "ex_date_ts": action.ex_date_ts,
                    "pay_date_ts": action.pay_date_ts,
                    "status": "not_eligible" if held_qty == 0 else "zero_amount",
                },
            )
            return

        if (
            timing == "pay_date"
            and action.pay_date_ts is not None
            and action.pay_date_ts > event_ts
        ):
            div_digest = canonical_hash(
                "ledger_dividend",
                {
                    "cash_per_unit_micros": action.cash_per_unit_micros,
                    "eligible_qty_units": held_qty,
                    "event_seq": self._event_seq + 1,
                    "ex_date_ts": action.ex_date_ts,
                    "instrument_id": sym,
                    "pay_date_ts": action.pay_date_ts,
                },
            )
            dividend_id = f"div-{div_digest[:16]}"
            pending = PendingDividend(
                dividend_id=dividend_id,
                instrument_id=sym,
                ex_date_ts=action.ex_date_ts,
                pay_date_ts=action.pay_date_ts,
                eligible_qty_units=held_qty,
                cash_per_unit_micros=action.cash_per_unit_micros,
                amount_micros=dividend_micros,
            )
            self._pending_dividends.append(pending)
            self._append_event(
                event_type="CORPORATE_ACTION_DIVIDEND",
                asof_ts=event_ts,
                instrument_id=sym,
                payload={
                    "amount_micros": dividend_micros,
                    "cash_per_unit_micros": action.cash_per_unit_micros,
                    "credit_timing": timing,
                    "credited": False,
                    "dividend_id": dividend_id,
                    "eligible_qty_units": held_qty,
                    "ex_date_ts": action.ex_date_ts,
                    "pay_date_ts": action.pay_date_ts,
                    "status": "pending",
                },
            )
            return

        self._cash_micros = _require_int(
            self._cash_micros + dividend_micros, name="cash_micros"
        )
        self._dividends_total_micros = _require_int(
            self._dividends_total_micros + dividend_micros,
            name="dividends_total_micros",
            minimum=0,
        )
        self._append_event(
            event_type="CORPORATE_ACTION_DIVIDEND",
            asof_ts=event_ts,
            instrument_id=sym,
            payload={
                "amount_micros": dividend_micros,
                "cash_per_unit_micros": action.cash_per_unit_micros,
                "credit_timing": timing,
                "credited": True,
                "dividend_id": None,
                "eligible_qty_units": held_qty,
                "ex_date_ts": action.ex_date_ts,
                "pay_date_ts": action.pay_date_ts,
                "status": "credited",
            },
        )

    def _settle_pending_dividends(self, asof_ts: int) -> None:
        if not self._pending_dividends:
            return
        due: list[PendingDividend] = []
        remaining: list[PendingDividend] = []
        for item in self._pending_dividends:
            if item.pay_date_ts <= asof_ts:
                due.append(item)
            else:
                remaining.append(item)
        if not due:
            return
        due.sort(
            key=lambda item: (
                item.pay_date_ts,
                item.ex_date_ts,
                item.instrument_id,
                item.dividend_id,
            )
        )
        self._pending_dividends = remaining
        for item in due:
            settle_ts = (
                item.pay_date_ts
                if self._asof_ts is None
                else max(self._asof_ts, item.pay_date_ts)
            )
            self._asof_ts = settle_ts
            self._cash_micros = _require_int(
                self._cash_micros + item.amount_micros, name="cash_micros"
            )
            self._dividends_total_micros = _require_int(
                self._dividends_total_micros + item.amount_micros,
                name="dividends_total_micros",
                minimum=0,
            )
            self._append_event(
                event_type="CORPORATE_ACTION_DIVIDEND",
                asof_ts=settle_ts,
                instrument_id=item.instrument_id,
                payload={
                    "amount_micros": item.amount_micros,
                    "cash_per_unit_micros": item.cash_per_unit_micros,
                    "credit_timing": "pay_date",
                    "credited": True,
                    "dividend_id": item.dividend_id,
                    "eligible_qty_units": item.eligible_qty_units,
                    "ex_date_ts": item.ex_date_ts,
                    "pay_date_ts": item.pay_date_ts,
                    "status": "credited",
                },
            )

    def _apply_forced_delist_close(
        self,
        *,
        instrument_id: str,
        action_ts: int,
        explicit_px_micros: int | None,
        haircut_ppm: int,
        order_prefix: str,
        cancel_detail: str,
        fills_by_sym: dict[str, list[Fill]] | None,
        cancels_by_sym: dict[str, list[OrderCancel]] | None,
    ) -> tuple[int | None, int | None, int, str | None, list[str]]:
        sym = instrument_id
        event_ts = action_ts if self._asof_ts is None else max(self._asof_ts, action_ts)
        self._asof_ts = event_ts

        base_px = (
            explicit_px_micros
            if explicit_px_micros is not None
            else self._last_mark_micros.get(sym)
        )
        existing = self._positions.get(sym)
        if existing is not None and base_px is None:
            raise ValueError(
                f"delisting price unavailable for open position {sym}: "
                "pass delisting_price_micros or ensure last_mark_micros is set"
            )

        effective_px: int | None = None
        closed_qty = 0
        fill_id: str | None = None

        if existing is not None:
            assert base_px is not None
            effective_px = _require_int(
                (base_px * (MICRO - haircut_ppm)) // MICRO,
                name="effective_exit_px_micros",
                minimum=0,
            )
            closed_qty = existing.qty_units
            notional_micros = _notional_micros(closed_qty, effective_px)
            ref_notional_micros = _notional_micros(closed_qty, base_px)
            slippage_micros = _require_int(
                ref_notional_micros - notional_micros,
                name="slippage_micros",
                minimum=0,
            )
            if self._execution_config.delist_apply_exit_fees:
                commission_micros, reg_fee_micros = self._compute_fees(
                    "SELL", closed_qty, notional_micros
                )
            else:
                commission_micros, reg_fee_micros = 0, 0
            total_fee_micros = _require_int(
                commission_micros + reg_fee_micros,
                name="total_fee_micros",
                minimum=0,
            )

            removed_basis = existing.cost_basis_micros
            removed_gross_basis = existing.gross_cost_basis_micros
            net_cash_delta = notional_micros - total_fee_micros
            realized_delta = notional_micros - removed_basis - total_fee_micros
            gross_realized_delta = notional_micros - removed_gross_basis

            self._cash_micros = _require_int(
                self._cash_micros + net_cash_delta, name="cash_micros"
            )
            self._realized_pnl_micros = _require_int(
                self._realized_pnl_micros + realized_delta,
                name="realized_pnl_micros",
            )
            self._gross_realized_pnl_micros = _require_int(
                self._gross_realized_pnl_micros + gross_realized_delta,
                name="gross_realized_pnl_micros",
            )
            self._fees_total_micros = _require_int(
                self._fees_total_micros + total_fee_micros,
                name="fees_total_micros",
                minimum=0,
            )
            self._slippage_total_micros = _require_int(
                self._slippage_total_micros + slippage_micros,
                name="slippage_total_micros",
                minimum=0,
            )

            self._positions.pop(sym, None)
            meta = self._position_meta.pop(sym)
            self._last_mark_micros[sym] = effective_px

            meta.exit_proceeds_micros = _require_int(
                meta.exit_proceeds_micros + notional_micros,
                name="exit_proceeds_micros",
                minimum=0,
            )
            meta.exit_fees_micros = _require_int(
                meta.exit_fees_micros + total_fee_micros,
                name="exit_fees_micros",
                minimum=0,
            )
            meta.realized_pnl_micros = _require_int(
                meta.realized_pnl_micros + realized_delta,
                name="trade_realized_pnl_micros",
            )
            meta.gross_realized_pnl_micros = _require_int(
                meta.gross_realized_pnl_micros + gross_realized_delta,
                name="trade_gross_realized_pnl_micros",
            )

            next_seq = self._event_seq + 1
            trade_digest = canonical_hash(
                "ledger_closed_trade",
                {
                    "entry_ts": meta.entry_ts,
                    "event_seq": next_seq,
                    "exit_reason": "delisted",
                    "exit_ts": event_ts,
                    "instrument_id": sym,
                    "qty_units": meta.entry_qty_units,
                },
            )
            closed_trade = ClosedTrade(
                trade_id=f"trade-{trade_digest[:16]}",
                instrument_id=sym,
                entry_ts=meta.entry_ts,
                exit_ts=event_ts,
                qty_units=meta.entry_qty_units,
                entry_cost_micros=meta.entry_cost_micros,
                entry_gross_cost_micros=meta.entry_gross_cost_micros,
                exit_proceeds_micros=meta.exit_proceeds_micros,
                fees_micros=meta.entry_fees_micros + meta.exit_fees_micros,
                realized_pnl_micros=meta.realized_pnl_micros,
                gross_realized_pnl_micros=meta.gross_realized_pnl_micros,
                bars_held=meta.bars_held,
                exit_reason="delisted",
            )
            client_order_id = f"{order_prefix}-{sym}-{event_ts}-{next_seq}"
            fill_digest = canonical_hash(
                "ledger_fill",
                {
                    "bar_ts": event_ts,
                    "client_order_id": client_order_id,
                    "event_seq": next_seq,
                    "exit_reason": "delisted",
                    "instrument_id": sym,
                    "px_micros": effective_px,
                    "qty_units": closed_qty,
                    "side": "SELL",
                },
            )
            fill = Fill(
                fill_id=f"fill-{fill_digest[:16]}",
                client_order_id=client_order_id,
                instrument_id=sym,
                side="SELL",
                bar_ts=event_ts,
                qty_units=closed_qty,
                ref_px_micros=base_px,
                px_micros=effective_px,
                notional_micros=notional_micros,
                commission_micros=commission_micros,
                reg_fee_micros=reg_fee_micros,
                slippage_micros=slippage_micros,
                partial=False,
                liquidity="taker",
                exit_reason="delisted",
            )
            fill_id = fill.fill_id
            self._fills.append(fill)
            self._closed_trades.append(closed_trade)
            self._delisting_exits.append(
                _DelistingExitRecord(
                    instrument_id=sym,
                    delist_ts=event_ts,
                    qty_units=closed_qty,
                    base_px_micros=base_px,
                    applied_haircut_ppm=haircut_ppm,
                    px_micros=effective_px,
                    notional_micros=notional_micros,
                    fees_micros=total_fee_micros,
                )
            )
            self._append_event(
                event_type="FILL",
                asof_ts=event_ts,
                instrument_id=sym,
                payload=fill.to_canonical(),
            )
            if fills_by_sym is not None and sym in fills_by_sym:
                fills_by_sym[sym].append(fill)
        elif base_px is not None:
            effective_px = _require_int(
                (base_px * (MICRO - haircut_ppm)) // MICRO,
                name="effective_exit_px_micros",
                minimum=0,
            )

        cancelled_order_ids: list[str] = []
        retained_orders: list[Order] = []
        for pending in self._open_orders:
            if pending.instrument_id == sym:
                cancel = self._record_cancel(
                    pending,
                    cancelled_qty_units=pending.qty_units,
                    filled_qty_units=0,
                    asof_ts=event_ts,
                    reason="delisted",
                    detail=cancel_detail,
                )
                cancelled_order_ids.append(pending.client_order_id)
                if cancels_by_sym is not None and sym in cancels_by_sym:
                    cancels_by_sym[sym].append(cancel)
            else:
                retained_orders.append(pending)
        self._open_orders = retained_orders
        self._delisted_instruments.add(sym)

        return base_px, effective_px, closed_qty, fill_id, cancelled_order_ids

    def _apply_delisting(
        self,
        action: DelistingAction,
        *,
        fills_by_sym: dict[str, list[Fill]] | None,
        cancels_by_sym: dict[str, list[OrderCancel]] | None,
    ) -> None:
        haircut_ppm = (
            self._execution_config.delist_haircut_ppm
            if action.delist_haircut_ppm is None
            else action.delist_haircut_ppm
        )
        base_px, effective_px, closed_qty, fill_id, cancelled_order_ids = (
            self._apply_forced_delist_close(
                instrument_id=action.instrument_id,
                action_ts=action.delist_ts,
                explicit_px_micros=action.delisting_price_micros,
                haircut_ppm=haircut_ppm,
                order_prefix="delist",
                cancel_detail=f"instrument {action.instrument_id} delisted",
                fills_by_sym=fills_by_sym,
                cancels_by_sym=cancels_by_sym,
            )
        )
        event_ts = self._asof_ts if self._asof_ts is not None else action.delist_ts
        self._append_event(
            event_type="CORPORATE_ACTION_DELISTING",
            asof_ts=event_ts,
            instrument_id=action.instrument_id,
            payload={
                "base_px_micros": base_px,
                "cancelled_order_ids": cancelled_order_ids,
                "closed_qty_units": closed_qty,
                "delist_haircut_ppm": haircut_ppm,
                "delist_ts": action.delist_ts,
                "effective_exit_px_micros": effective_px,
                "fill_id": fill_id,
                "reason": action.reason,
            },
        )

    def _apply_unmodelled_action(
        self,
        action: UnmodelledCorporateAction,
        *,
        fills_by_sym: dict[str, list[Fill]] | None,
        cancels_by_sym: dict[str, list[OrderCancel]] | None,
    ) -> None:
        base_px, effective_px, closed_qty, fill_id, cancelled_order_ids = (
            self._apply_forced_delist_close(
                instrument_id=action.instrument_id,
                action_ts=action.effective_ts,
                explicit_px_micros=action.exit_price_micros,
                haircut_ppm=0,
                order_prefix="unmodelled",
                cancel_detail=(
                    f"unmodelled_corporate_action ({action.action_type}) "
                    f"for {action.instrument_id}"
                ),
                fills_by_sym=fills_by_sym,
                cancels_by_sym=cancels_by_sym,
            )
        )
        self._unmodelled_corporate_actions.append(action)
        event_ts = self._asof_ts if self._asof_ts is not None else action.effective_ts
        self._append_event(
            event_type="UNMODELLED_CORPORATE_ACTION",
            asof_ts=event_ts,
            instrument_id=action.instrument_id,
            payload={
                "action_type": action.action_type,
                "base_px_micros": base_px,
                "cancelled_order_ids": cancelled_order_ids,
                "closed_qty_units": closed_qty,
                "detail": action.detail,
                "effective_exit_px_micros": effective_px,
                "effective_ts": action.effective_ts,
                "fill_id": fill_id,
                "unmodelled_corporate_action": True,
            },
        )

    def _select_fill_orders(self, bar: MarketBar) -> tuple[Order, ...]:
        """Select pending orders eligible to fill on ``bar``."""
        return tuple(
            order
            for order in self._open_orders
            if order.instrument_id == bar.instrument_id
            and order.order_type == "MKT_NEXT_OPEN"
            and bar.bar_ts_open >= order.earliest_fill_bar_ts
            and bar.bar_ts_open > order.created_asof_ts
        )

    def _execute_open_order(
        self,
        order: Order,
        bar: MarketBar,
        *,
        remaining_bar_cap: dict[str, int | None],
        fills_out: list[Fill],
        rejects_out: list[OrderReject],
        cancels_out: list[OrderCancel],
        eob_cancels_out: list[tuple[Order, int, int, str, str]],
        executed_exit_by_sym: dict[str, tuple[str, ExitReason, int]],
    ) -> None:
        sym = bar.instrument_id
        cap_ppm = self._execution_config.participation_cap_ppm

        if sym in self._delisted_instruments:
            rejects_out.append(
                self._record_reject(
                    order,
                    asof_ts=bar.bar_ts_open,
                    reason="delisted",
                    detail=f"instrument {sym} is delisted",
                )
            )
            return

        # Deduplicate conflicting signal vs horizon exits (first by event_seq wins)
        if order.side == "SELL" and order.exit_reason is not None:
            prior_exit = executed_exit_by_sym.get(sym)
            if prior_exit is not None:
                win_order_id, win_reason, win_seq = prior_exit
                if win_reason != order.exit_reason or sym not in self._positions:
                    cancels_out.append(
                        self._record_cancel(
                            order,
                            cancelled_qty_units=order.qty_units,
                            filled_qty_units=0,
                            asof_ts=bar.bar_ts_open,
                            reason="duplicate_exit",
                            detail=(
                                f"suppressed exit_reason={order.exit_reason}; "
                                f"winning_order={win_order_id} "
                                f"winning_exit_reason={win_reason} "
                                f"winning_event_seq={win_seq}"
                            ),
                        )
                    )
                    return

        # Fail-closed oversell check BEFORE applying participation cap
        if order.side == "SELL":
            existing_pos = self.get_position(sym)
            if order.qty_units > existing_pos.qty_units:
                rejects_out.append(
                    self._record_reject(
                        order,
                        asof_ts=bar.bar_ts_open,
                        reason="insufficient_position",
                        detail=(
                            f"requested={order.qty_units} held={existing_pos.qty_units}"
                        ),
                    )
                )
                return

        if cap_ppm is not None:
            if bar.volume_units is None:
                rejects_out.append(
                    self._record_reject(
                        order,
                        asof_ts=bar.bar_ts_open,
                        reason="no_volume",
                        detail=(
                            "bar.volume_units is None with "
                            "participation_cap_ppm enabled"
                        ),
                    )
                )
                return
            available_cap = remaining_bar_cap[sym]
            assert available_cap is not None
            fillable_qty = min(order.qty_units, available_cap)
            if fillable_qty == 0:
                if (
                    order.side == "SELL"
                    and order.exit_reason is not None
                    and self._effective_carry_bars(order) > 0
                    and sym not in executed_exit_by_sym
                ):
                    executed_exit_by_sym[sym] = (
                        order.client_order_id,
                        order.exit_reason,
                        self._order_seq_key(order),
                    )
                self._handle_unfilled_remainder(
                    order,
                    bar,
                    filled_qty=0,
                    remainder_qty=order.qty_units,
                    eob_cancels_out=eob_cancels_out,
                    reason="participation_cap_zero_fill",
                )
                return
            is_partial = fillable_qty < order.qty_units
        else:
            fillable_qty = order.qty_units
            is_partial = False

        outcome = self._apply_fill(
            order,
            bar,
            ref_px_micros=bar.open_micros,
            fill_qty_units=fillable_qty,
            partial=is_partial,
            liquidity="taker",
            event_asof_ts=bar.bar_ts_open,
        )
        if isinstance(outcome, OrderReject):
            rejects_out.append(outcome)
            return

        fills_out.append(outcome)
        if cap_ppm is not None:
            current_cap = remaining_bar_cap[sym]
            assert current_cap is not None
            remaining_bar_cap[sym] = current_cap - fillable_qty

        if (
            order.side == "SELL"
            and order.exit_reason is not None
            and sym not in executed_exit_by_sym
        ):
            executed_exit_by_sym[sym] = (
                order.client_order_id,
                order.exit_reason,
                self._order_seq_key(order),
            )

        remainder_qty = order.qty_units - fillable_qty
        if remainder_qty > 0:
            self._handle_unfilled_remainder(
                order,
                bar,
                filled_qty=fillable_qty,
                remainder_qty=remainder_qty,
                eob_cancels_out=eob_cancels_out,
                reason="participation_cap_remainder",
            )

    def _handle_unfilled_remainder(
        self,
        order: Order,
        bar: MarketBar,
        *,
        filled_qty: int,
        remainder_qty: int,
        eob_cancels_out: list[tuple[Order, int, int, str, str]],
        reason: str,
    ) -> None:
        carry = self._effective_carry_bars(order)
        if carry > 0:
            next_carry = carry - 1
            carried_order = Order(
                client_order_id=order.client_order_id,
                signal_id=order.signal_id,
                instrument_id=order.instrument_id,
                side=order.side,
                qty_units=remainder_qty,
                order_type=order.order_type,
                created_asof_ts=order.created_asof_ts,
                earliest_fill_bar_ts=max(
                    order.earliest_fill_bar_ts, bar.bar_ts_open + 1
                ),
                exit_reason=order.exit_reason,
                stop_micros=order.stop_micros,
                horizon_bars=order.horizon_bars,
                tif="CARRY" if next_carry > 0 else "DAY",
                carry_bars=next_carry,
            )
            self._open_orders.append(carried_order)
            self._append_event(
                event_type="ORDER_CARRIED",
                asof_ts=bar.bar_ts_open,
                instrument_id=order.instrument_id,
                payload={
                    "client_order_id": order.client_order_id,
                    "exit_reason": order.exit_reason,
                    "filled_qty_units": filled_qty,
                    "remaining_carry_bars": next_carry,
                    "remaining_qty_units": remainder_qty,
                    "side": order.side,
                },
            )
        else:
            eob_cancels_out.append(
                (
                    order,
                    remainder_qty,
                    filled_qty,
                    reason,
                    (
                        f"filled={filled_qty} cancelled={remainder_qty} "
                        f"cap_ppm={self._execution_config.participation_cap_ppm}"
                    ),
                )
            )

    def _check_intraday_stop(
        self,
        bar: MarketBar,
        *,
        remaining_bar_cap: dict[str, int | None],
        fills_out: list[Fill],
        rejects_out: list[OrderReject],
        cancels_out: list[OrderCancel],
    ) -> None:
        sym = bar.instrument_id
        position = self._positions.get(sym)
        meta = self._position_meta.get(sym)
        if position is None or meta is None or position.stop_micros is None:
            return
        if meta.stop_set_asof_ts is None or bar.bar_ts_open <= meta.stop_set_asof_ts:
            return
        if bar.low_micros > position.stop_micros:
            return

        ref_px_micros = min(bar.open_micros, position.stop_micros)
        stop_order_id = f"stop-{sym}-{bar.bar_ts_open}-{self._event_seq + 1}"
        stop_order = Order(
            client_order_id=stop_order_id,
            signal_id=f"stop-{sym}-{bar.bar_ts_open}",
            instrument_id=sym,
            side="SELL",
            qty_units=position.qty_units,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=meta.stop_set_asof_ts,
            earliest_fill_bar_ts=bar.bar_ts_open,
            exit_reason="stop",
        )

        cap_ppm = self._execution_config.participation_cap_ppm
        if cap_ppm is not None:
            if bar.volume_units is None:
                rejects_out.append(
                    self._record_reject(
                        stop_order,
                        asof_ts=bar.bar_ts_close,
                        reason="no_volume",
                        detail=(
                            "bar.volume_units is None for intraday stop with "
                            "participation_cap_ppm enabled"
                        ),
                    )
                )
                return
            available_cap = remaining_bar_cap[sym]
            assert available_cap is not None
            fillable_qty = min(position.qty_units, available_cap)
            if fillable_qty == 0:
                return
            is_partial = fillable_qty < position.qty_units
        else:
            fillable_qty = position.qty_units
            is_partial = False

        outcome = self._apply_fill(
            stop_order,
            bar,
            ref_px_micros=ref_px_micros,
            fill_qty_units=fillable_qty,
            partial=is_partial,
            liquidity="taker",
            event_asof_ts=bar.bar_ts_close,
        )
        if isinstance(outcome, OrderReject):
            rejects_out.append(outcome)
            return

        fills_out.append(outcome)
        if cap_ppm is not None:
            current_cap = remaining_bar_cap[sym]
            assert current_cap is not None
            remaining_bar_cap[sym] = current_cap - fillable_qty

        # If the stop closed the position, cancel redundant pending exit orders
        # or carried entry remainders for this symbol.
        if sym not in self._positions:
            retained: list[Order] = []
            for pending in self._open_orders:
                if pending.instrument_id == sym and (
                    pending.side == "SELL" or pending.created_asof_ts <= bar.bar_ts_open
                ):
                    cancels_out.append(
                        self._record_cancel(
                            pending,
                            cancelled_qty_units=pending.qty_units,
                            filled_qty_units=0,
                            asof_ts=bar.bar_ts_close,
                            reason="stopped_out",
                            detail=(
                                f"position closed by intraday stop "
                                f"stop_order={stop_order_id}"
                            ),
                        )
                    )
                else:
                    retained.append(pending)
            self._open_orders = retained

    def _advance_horizon_at_close(
        self,
        bar: MarketBar,
        *,
        effective_asof_ts: int,
        cancels_out: list[OrderCancel],
    ) -> None:
        sym = bar.instrument_id
        position = self._positions.get(sym)
        meta = self._position_meta.get(sym)
        if position is None or meta is None:
            return
        meta.bars_held += 1
        if position.horizon_bars is None or meta.bars_held != position.horizon_bars:
            return

        # Deduplication: if an earlier exit order is already queued, suppress horizon
        existing_exits = [
            order
            for order in self._open_orders
            if order.instrument_id == sym
            and order.side == "SELL"
            and order.exit_reason in ("signal", "horizon")
        ]
        existing_exits.sort(key=self._order_seq_key)
        if existing_exits:
            winner = existing_exits[0]
            if winner.exit_reason != "horizon":
                synthetic_horizon = Order(
                    client_order_id=(
                        f"horizon-{sym}-{bar.bar_ts_close}-{self._event_seq + 1}"
                    ),
                    signal_id=f"horizon-{sym}-{bar.bar_ts_close}",
                    instrument_id=sym,
                    side="SELL",
                    qty_units=position.qty_units,
                    order_type="MKT_NEXT_OPEN",
                    created_asof_ts=effective_asof_ts,
                    earliest_fill_bar_ts=effective_asof_ts + 1,
                    exit_reason="horizon",
                )
                cancels_out.append(
                    self._record_cancel(
                        synthetic_horizon,
                        cancelled_qty_units=position.qty_units,
                        filled_qty_units=0,
                        asof_ts=effective_asof_ts,
                        reason="duplicate_exit",
                        detail=(
                            "suppressed exit_reason=horizon; "
                            f"winning_order={winner.client_order_id} "
                            f"winning_exit_reason={winner.exit_reason} "
                            f"winning_event_seq={self._order_seq_key(winner)}"
                        ),
                    )
                )
            return

        horizon_order_id = f"horizon-{sym}-{bar.bar_ts_close}-{self._event_seq + 1}"
        horizon_order = Order(
            client_order_id=horizon_order_id,
            signal_id=f"horizon-{sym}-{bar.bar_ts_close}",
            instrument_id=sym,
            side="SELL",
            qty_units=position.qty_units,
            order_type="MKT_NEXT_OPEN",
            created_asof_ts=effective_asof_ts,
            earliest_fill_bar_ts=effective_asof_ts + 1,
            exit_reason="horizon",
        )
        self.submit_order(horizon_order)

    def _compute_fill_price_with_volume(
        self,
        side: Side,
        ref_px_micros: int,
        qty_units: int,
        volume_units: int | None,
    ) -> tuple[int | None, str | None]:
        """Apply conservative adverse spread + slippage + linear market impact."""
        base_adverse_ppm = (
            self._cost_model.half_spread_bps_ppm + self._cost_model.slippage_bps_ppm
        )
        impact_coeff = self._cost_model.impact_coeff_ppm
        if impact_coeff == 0:
            adverse_cost_per_unit = ceil_div(ref_px_micros * base_adverse_ppm, MICRO)
        else:
            if volume_units is None or volume_units <= 0:
                return None, "no_volume"
            numerator = ref_px_micros * (
                base_adverse_ppm * volume_units + impact_coeff * qty_units
            )
            denominator = MICRO * volume_units
            adverse_cost_per_unit = ceil_div(numerator, denominator)

        if side == "BUY":
            return (
                _require_int(
                    ref_px_micros + adverse_cost_per_unit,
                    name="px_micros",
                    minimum=1,
                ),
                None,
            )
        px = ref_px_micros - adverse_cost_per_unit
        if px < 0:
            return None, "invalid_fill_price"
        return _require_int(px, name="px_micros", minimum=0), None

    def _compute_fill_price(
        self,
        side: Side,
        ref_px_micros: int,
        qty_units: int,
        bar: MarketBar,
    ) -> int | None:
        """Apply conservative adverse spread + slippage + market impact."""
        px, _ = self._compute_fill_price_with_volume(
            side, ref_px_micros, qty_units, bar.volume_units
        )
        return px

    def _compute_fees(
        self,
        side: Side,
        qty_units: int,
        notional_micros: int,
    ) -> tuple[int, int]:
        """Compute conservative round-up ``(commission_micros, reg_fee_micros)``."""
        commission_numerator = (
            self._cost_model.commission_per_order_micros * MICRO
            + self._cost_model.commission_per_unit_micros * qty_units
            + self._cost_model.commission_bps_ppm * notional_micros
        )
        commission_micros = _require_int(
            ceil_div(commission_numerator, MICRO),
            name="commission_micros",
            minimum=0,
        )
        if side == "SELL":
            reg_fee_micros = _require_int(
                ceil_div(
                    self._cost_model.reg_fee_bps_ppm * notional_micros,
                    MICRO,
                ),
                name="reg_fee_micros",
                minimum=0,
            )
        else:
            reg_fee_micros = 0
        return commission_micros, reg_fee_micros

    def _apply_fill(
        self,
        order: Order,
        bar: MarketBar,
        *,
        ref_px_micros: int,
        fill_qty_units: int,
        partial: bool = False,
        liquidity: Liquidity = "taker",
        event_asof_ts: int | None = None,
    ) -> Fill | OrderReject:
        """Execute one order against cash/positions or reject fail-closed."""
        fill_event_ts = bar.bar_ts_open if event_asof_ts is None else event_asof_ts
        px_micros, price_error = self._compute_fill_price_with_volume(
            order.side, ref_px_micros, fill_qty_units, bar.volume_units
        )
        if px_micros is None:
            if price_error == "no_volume":
                return self._record_reject(
                    order,
                    asof_ts=fill_event_ts,
                    reason="no_volume",
                    detail=(
                        "bar.volume_units is missing or zero while impact_coeff_ppm > 0"
                    ),
                )
            return self._record_reject(
                order,
                asof_ts=fill_event_ts,
                reason="invalid_fill_price",
                detail="adverse spread, slippage, and impact produced negative price",
            )

        notional_micros = _notional_micros(fill_qty_units, px_micros)
        ref_notional_micros = _notional_micros(fill_qty_units, ref_px_micros)
        commission_micros, reg_fee_micros = self._compute_fees(
            order.side, fill_qty_units, notional_micros
        )
        total_fee_micros = _require_int(
            commission_micros + reg_fee_micros,
            name="total_fee_micros",
            minimum=0,
        )

        closed_trade_to_record: ClosedTrade | None = None

        if order.side == "BUY":
            slippage_micros = _require_int(
                notional_micros - ref_notional_micros,
                name="slippage_micros",
                minimum=0,
            )
            total_debit = notional_micros + total_fee_micros
            if total_debit > self._cash_micros:
                return self._record_reject(
                    order,
                    asof_ts=fill_event_ts,
                    reason="insufficient_cash",
                    detail=(f"required={total_debit} available={self._cash_micros}"),
                )
            new_cash = _require_int(
                self._cash_micros - total_debit,
                name="cash_micros",
                minimum=0,
            )
            existing = self.get_position(order.instrument_id)
            new_qty = _require_int(
                existing.qty_units + fill_qty_units,
                name="qty_units",
                minimum=1,
            )
            new_basis = _require_int(
                existing.cost_basis_micros + total_debit,
                name="cost_basis_micros",
                minimum=0,
            )
            new_gross_basis = _require_int(
                existing.gross_cost_basis_micros + notional_micros,
                name="gross_cost_basis_micros",
                minimum=0,
            )
            new_fees = _require_int(
                self._fees_total_micros + total_fee_micros,
                name="fees_total_micros",
                minimum=0,
            )
            new_slippage = _require_int(
                self._slippage_total_micros + slippage_micros,
                name="slippage_total_micros",
                minimum=0,
            )

            resolved_stop = (
                order.stop_micros
                if order.stop_micros is not None
                else existing.stop_micros
            )
            resolved_horizon = (
                order.horizon_bars
                if order.horizon_bars is not None
                else existing.horizon_bars
            )

            self._cash_micros = new_cash
            self._positions[order.instrument_id] = Position(
                instrument_id=order.instrument_id,
                qty_units=new_qty,
                cost_basis_micros=new_basis,
                gross_cost_basis_micros=new_gross_basis,
                stop_micros=resolved_stop,
                horizon_bars=resolved_horizon,
            )
            existing_meta = self._position_meta.get(order.instrument_id)
            if existing_meta is None:
                self._position_meta[order.instrument_id] = _PositionLifecycle(
                    entry_ts=bar.bar_ts_open,
                    stop_set_asof_ts=(
                        order.created_asof_ts if order.stop_micros is not None else None
                    ),
                    bars_held=0,
                    entry_qty_units=fill_qty_units,
                    entry_cost_micros=total_debit,
                    entry_gross_cost_micros=notional_micros,
                    entry_fees_micros=total_fee_micros,
                )
            else:
                if order.stop_micros is not None:
                    existing_meta.stop_set_asof_ts = order.created_asof_ts
                existing_meta.entry_qty_units = _require_int(
                    existing_meta.entry_qty_units + fill_qty_units,
                    name="entry_qty_units",
                    minimum=1,
                )
                existing_meta.entry_cost_micros = _require_int(
                    existing_meta.entry_cost_micros + total_debit,
                    name="entry_cost_micros",
                    minimum=0,
                )
                existing_meta.entry_gross_cost_micros = _require_int(
                    existing_meta.entry_gross_cost_micros + notional_micros,
                    name="entry_gross_cost_micros",
                    minimum=0,
                )
                existing_meta.entry_fees_micros = _require_int(
                    existing_meta.entry_fees_micros + total_fee_micros,
                    name="entry_fees_micros",
                    minimum=0,
                )
            self._fees_total_micros = new_fees
            self._slippage_total_micros = new_slippage
        else:
            slippage_micros = _require_int(
                ref_notional_micros - notional_micros,
                name="slippage_micros",
                minimum=0,
            )
            existing = self.get_position(order.instrument_id)
            if fill_qty_units > existing.qty_units:
                return self._record_reject(
                    order,
                    asof_ts=fill_event_ts,
                    reason="insufficient_position",
                    detail=(f"requested={fill_qty_units} held={existing.qty_units}"),
                )
            net_cash_delta = notional_micros - total_fee_micros
            if net_cash_delta < 0 and self._cash_micros + net_cash_delta < 0:
                return self._record_reject(
                    order,
                    asof_ts=fill_event_ts,
                    reason="insufficient_cash",
                    detail=(
                        f"exit_fees={total_fee_micros} "
                        f"proceeds={notional_micros} "
                        f"cash={self._cash_micros}"
                    ),
                )
            if fill_qty_units == existing.qty_units:
                removed_basis = existing.cost_basis_micros
                removed_gross_basis = existing.gross_cost_basis_micros
                remaining_qty = 0
                remaining_basis = 0
                remaining_gross_basis = 0
            else:
                removed_basis = round_half_to_even(
                    existing.cost_basis_micros * fill_qty_units,
                    existing.qty_units,
                )
                removed_gross_basis = round_half_to_even(
                    existing.gross_cost_basis_micros * fill_qty_units,
                    existing.qty_units,
                )
                remaining_qty = existing.qty_units - fill_qty_units
                remaining_basis = existing.cost_basis_micros - removed_basis
                remaining_gross_basis = (
                    existing.gross_cost_basis_micros - removed_gross_basis
                )

            new_cash = _require_int(
                self._cash_micros + net_cash_delta, name="cash_micros"
            )
            realized_delta = notional_micros - removed_basis - total_fee_micros
            gross_realized_delta = notional_micros - removed_gross_basis
            new_realized = _require_int(
                self._realized_pnl_micros + realized_delta,
                name="realized_pnl_micros",
            )
            new_gross_realized = _require_int(
                self._gross_realized_pnl_micros + gross_realized_delta,
                name="gross_realized_pnl_micros",
            )
            new_fees = _require_int(
                self._fees_total_micros + total_fee_micros,
                name="fees_total_micros",
                minimum=0,
            )
            new_slippage = _require_int(
                self._slippage_total_micros + slippage_micros,
                name="slippage_total_micros",
                minimum=0,
            )

            self._cash_micros = new_cash
            self._realized_pnl_micros = new_realized
            self._gross_realized_pnl_micros = new_gross_realized
            self._fees_total_micros = new_fees
            self._slippage_total_micros = new_slippage

            meta = self._position_meta[order.instrument_id]
            meta.exit_proceeds_micros = _require_int(
                meta.exit_proceeds_micros + notional_micros,
                name="exit_proceeds_micros",
                minimum=0,
            )
            meta.exit_fees_micros = _require_int(
                meta.exit_fees_micros + total_fee_micros,
                name="exit_fees_micros",
                minimum=0,
            )
            meta.realized_pnl_micros = _require_int(
                meta.realized_pnl_micros + realized_delta,
                name="trade_realized_pnl_micros",
            )
            meta.gross_realized_pnl_micros = _require_int(
                meta.gross_realized_pnl_micros + gross_realized_delta,
                name="trade_gross_realized_pnl_micros",
            )

            if remaining_qty == 0:
                self._positions.pop(order.instrument_id, None)
                self._position_meta.pop(order.instrument_id, None)
                resolved_exit_reason: ExitReason = (
                    "signal" if order.exit_reason is None else order.exit_reason
                )
                trade_digest = canonical_hash(
                    "ledger_closed_trade",
                    {
                        "entry_ts": meta.entry_ts,
                        "event_seq": self._event_seq + 1,
                        "exit_reason": resolved_exit_reason,
                        "exit_ts": bar.bar_ts_open,
                        "instrument_id": order.instrument_id,
                        "qty_units": meta.entry_qty_units,
                    },
                )
                closed_trade_to_record = ClosedTrade(
                    trade_id=f"trade-{trade_digest[:16]}",
                    instrument_id=order.instrument_id,
                    entry_ts=meta.entry_ts,
                    exit_ts=bar.bar_ts_open,
                    qty_units=meta.entry_qty_units,
                    entry_cost_micros=meta.entry_cost_micros,
                    entry_gross_cost_micros=meta.entry_gross_cost_micros,
                    exit_proceeds_micros=meta.exit_proceeds_micros,
                    fees_micros=meta.entry_fees_micros + meta.exit_fees_micros,
                    realized_pnl_micros=meta.realized_pnl_micros,
                    gross_realized_pnl_micros=meta.gross_realized_pnl_micros,
                    bars_held=meta.bars_held,
                    exit_reason=resolved_exit_reason,
                )
            else:
                self._positions[order.instrument_id] = Position(
                    instrument_id=order.instrument_id,
                    qty_units=remaining_qty,
                    cost_basis_micros=remaining_basis,
                    gross_cost_basis_micros=remaining_gross_basis,
                    stop_micros=existing.stop_micros,
                    horizon_bars=existing.horizon_bars,
                )

        next_seq = self._event_seq + 1
        fill_digest = canonical_hash(
            "ledger_fill",
            {
                "bar_ts": bar.bar_ts_open,
                "client_order_id": order.client_order_id,
                "event_seq": next_seq,
                "exit_reason": order.exit_reason,
                "instrument_id": order.instrument_id,
                "px_micros": px_micros,
                "qty_units": fill_qty_units,
                "side": order.side,
            },
        )
        fill = Fill(
            fill_id=f"fill-{fill_digest[:16]}",
            client_order_id=order.client_order_id,
            instrument_id=order.instrument_id,
            side=order.side,
            bar_ts=bar.bar_ts_open,
            qty_units=fill_qty_units,
            ref_px_micros=ref_px_micros,
            px_micros=px_micros,
            notional_micros=notional_micros,
            commission_micros=commission_micros,
            reg_fee_micros=reg_fee_micros,
            slippage_micros=slippage_micros,
            partial=partial,
            liquidity=liquidity,
            exit_reason=order.exit_reason,
        )
        self._fills.append(fill)
        if closed_trade_to_record is not None:
            self._closed_trades.append(closed_trade_to_record)
        self._append_event(
            event_type="FILL",
            asof_ts=fill_event_ts,
            instrument_id=order.instrument_id,
            payload=fill.to_canonical(),
        )
        return fill

    def _record_reject(
        self,
        order: Order,
        *,
        asof_ts: int,
        reason: str,
        detail: str,
    ) -> OrderReject:
        reject = OrderReject(
            client_order_id=order.client_order_id,
            signal_id=order.signal_id,
            instrument_id=order.instrument_id,
            side=order.side,
            qty_units=order.qty_units,
            asof_ts=asof_ts,
            reason=reason,
            detail=detail,
        )
        self._rejects.append(reject)
        self._append_event(
            event_type="ORDER_REJECTED",
            asof_ts=asof_ts,
            instrument_id=order.instrument_id,
            payload=reject.to_canonical(),
        )
        return reject

    def _record_cancel(
        self,
        order: Order,
        *,
        cancelled_qty_units: int,
        filled_qty_units: int,
        asof_ts: int,
        reason: str,
        detail: str,
    ) -> OrderCancel:
        cancel = OrderCancel(
            client_order_id=order.client_order_id,
            signal_id=order.signal_id,
            instrument_id=order.instrument_id,
            side=order.side,
            cancelled_qty_units=cancelled_qty_units,
            filled_qty_units=filled_qty_units,
            asof_ts=asof_ts,
            reason=reason,
            exit_reason=order.exit_reason,
            detail=detail,
        )
        self._cancels.append(cancel)
        self._append_event(
            event_type="ORDER_CANCELLED",
            asof_ts=asof_ts,
            instrument_id=order.instrument_id,
            payload=cancel.to_canonical(),
        )
        return cancel

    def _append_event(
        self,
        *,
        event_type: LedgerEventType,
        asof_ts: int,
        instrument_id: str | None,
        payload: Mapping[str, PayloadInput],
    ) -> LedgerEvent:
        self._event_seq += 1
        event = LedgerEvent(
            event_seq=self._event_seq,
            event_type=event_type,
            asof_ts=asof_ts,
            instrument_id=instrument_id,
            payload=_freeze_payload_mapping(payload),
        )
        self._events.append(event)
        return event
