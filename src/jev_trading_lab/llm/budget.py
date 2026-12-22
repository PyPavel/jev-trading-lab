"""Hard monthly LLM budget cap enforcer in strict integer microdollars (P3-3).

Enforces the shared monthly LLM budget cap across both ``live`` and ``research``
accounting buckets (Q4/C6 in ``METRICS.md`` v1):

- Default monthly cap is ``100_000_000`` integer microdollars (``$100.00/mo``).
- All amounts and thresholds use strict built-in ``int`` arithmetic
  (``type(x) is int``, never ``float`` or ``bool``).
- 80% alert is checked via exact integer cross-multiplication
  (``spent_micros * 100 >= cap_micros * alert_threshold_pct``).
- 100% hard stop is enforced fail-closed **pre-call** before any transport
  invocation (``spent >= cap`` or ``spent + estimated_cost_micros > cap``).
- Month scoping uses ``YYYY-MM`` derived from injected UTC microsecond
  timestamps; wall-clock time is never read.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final, Literal

from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.core.time import utc_us_to_datetime
from jev_trading_lab.risk.contracts import MAX_INT64, MICRO

DEFAULT_MONTHLY_CAP_MICROS: Final[int] = 100 * MICRO  # $100.00/mo
DEFAULT_ALERT_THRESHOLD_PCT: Final[int] = 80
BudgetKind = Literal["live", "research"]
VALID_BUDGETS: Final[frozenset[str]] = frozenset({"live", "research"})
_MONTH_KEY_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9]{4}-(?:0[1-9]|1[0-2])\Z")


def _require_int(
    value: object,
    *,
    name: str,
    minimum: int = 0,
    maximum: int = MAX_INT64,
) -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _require_positive_utc_us(value: object, *, name: str = "ts_us") -> int:
    if type(value) is not int:
        raise TypeError(f"{name} must be a built-in int UTC microsecond timestamp")
    if value <= 0:
        raise ValueError(f"{name} must be > 0")
    utc_us_to_datetime(value)
    return value


def _require_budget(value: object) -> BudgetKind:
    if type(value) is not str or value not in VALID_BUDGETS:
        raise ValueError("budget must be 'live' or 'research'")
    return value  # type: ignore[return-value]


def _validate_month_key(value: object) -> str:
    if type(value) is not str or _MONTH_KEY_RE.fullmatch(value) is None:
        raise ValueError("month_key must match YYYY-MM with month 01..12")
    return value


def month_key_from_utc_us(ts_us: int) -> str:
    """Derive a UTC ``YYYY-MM`` month key from an integer microsecond timestamp."""
    validated = _require_positive_utc_us(ts_us, name="ts_us")
    dt = utc_us_to_datetime(validated)
    return f"{dt.year:04d}-{dt.month:02d}"


class BudgetExceededError(RuntimeError):
    """Raised fail-closed when an LLM call would breach the monthly cap."""

    def __init__(
        self,
        *,
        month_key: str,
        budget: BudgetKind,
        spent_micros: int,
        estimated_cost_micros: int,
        cap_micros: int,
    ) -> None:
        self.month_key = month_key
        self.budget = budget
        self.spent_micros = spent_micros
        self.estimated_cost_micros = estimated_cost_micros
        self.cap_micros = cap_micros
        super().__init__(
            f"monthly LLM budget cap exceeded for {month_key} "
            f"(budget={budget}, spent_micros={spent_micros}, "
            f"estimated_cost_micros={estimated_cost_micros}, "
            f"cap_micros={cap_micros})"
        )


@dataclass(frozen=True, slots=True)
class BudgetConfig:
    """Immutable monthly LLM budget cap configuration in strict integer micros."""

    monthly_cap_micros: int = DEFAULT_MONTHLY_CAP_MICROS
    alert_threshold_pct: int = DEFAULT_ALERT_THRESHOLD_PCT

    def __post_init__(self) -> None:
        _require_int(
            self.monthly_cap_micros,
            name="monthly_cap_micros",
            minimum=1,
            maximum=MAX_INT64,
        )
        _require_int(
            self.alert_threshold_pct,
            name="alert_threshold_pct",
            minimum=1,
            maximum=100,
        )

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "alert_threshold_pct": self.alert_threshold_pct,
            "monthly_cap_micros": self.monthly_cap_micros,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("llm_budget_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class BudgetAlertEvent:
    """Immutable audit record emitted when combined spend crosses the alert level."""

    month_key: str
    spent_micros: int
    cap_micros: int
    threshold_pct: int
    budget: BudgetKind
    ts_us: int

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "budget": self.budget,
            "cap_micros": self.cap_micros,
            "month_key": self.month_key,
            "spent_micros": self.spent_micros,
            "threshold_pct": self.threshold_pct,
            "ts_us": self.ts_us,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("llm_budget_alert_event", self.to_canonical())


@dataclass(frozen=True, slots=True)
class MonthlyBudgetSnapshot:
    """Immutable point-in-time view of monthly LLM spend across buckets."""

    month_key: str
    live_spent_micros: int
    research_spent_micros: int
    total_spent_micros: int
    cap_micros: int
    remaining_micros: int
    alert_triggered: bool
    cap_reached: bool

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "alert_triggered": self.alert_triggered,
            "cap_micros": self.cap_micros,
            "cap_reached": self.cap_reached,
            "live_spent_micros": self.live_spent_micros,
            "month_key": self.month_key,
            "remaining_micros": self.remaining_micros,
            "research_spent_micros": self.research_spent_micros,
            "total_spent_micros": self.total_spent_micros,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("llm_monthly_budget_snapshot", self.to_canonical())


class LLMBudgetEnforcer:
    """Tracks ``live`` and ``research`` LLM spend under a shared monthly cap."""

    def __init__(
        self,
        config: BudgetConfig | None = None,
        *,
        alert_callback: Callable[[BudgetAlertEvent], None] | None = None,
    ) -> None:
        if config is None:
            resolved = BudgetConfig()
        elif isinstance(config, BudgetConfig):
            resolved = config
        else:
            raise TypeError("config must be a BudgetConfig or None")
        if alert_callback is not None and not callable(alert_callback):
            raise TypeError("alert_callback must be callable or None")
        self._config: BudgetConfig = resolved
        self._alert_callback: Callable[[BudgetAlertEvent], None] | None = alert_callback
        self._spend: dict[str, dict[BudgetKind, int]] = {}
        self._alerted_months: set[str] = set()
        self._alert_events: list[BudgetAlertEvent] = []

    @property
    def config(self) -> BudgetConfig:
        """Return the immutable :class:`BudgetConfig`."""
        return self._config

    @property
    def alert_events(self) -> tuple[BudgetAlertEvent, ...]:
        """Return immutable history of emitted 80% threshold alerts."""
        return tuple(self._alert_events)

    def _resolve_month_key(
        self,
        *,
        ts_us: int | None = None,
        month_key: str | None = None,
    ) -> str:
        if (ts_us is None) == (month_key is None):
            raise ValueError("specify exactly one of ts_us or month_key")
        if ts_us is not None:
            return month_key_from_utc_us(ts_us)
        return _validate_month_key(month_key)

    def _month_buckets(self, month_key: str) -> dict[BudgetKind, int]:
        buckets = self._spend.get(month_key)
        if buckets is None:
            buckets = {"live": 0, "research": 0}
            self._spend[month_key] = buckets
        return buckets

    def _is_alert_level(self, total_spent: int) -> bool:
        return (
            total_spent * 100
            >= self._config.monthly_cap_micros * self._config.alert_threshold_pct
        )

    def _build_snapshot(self, month_key: str) -> MonthlyBudgetSnapshot:
        buckets = self._spend.get(month_key)
        live = 0 if buckets is None else buckets["live"]
        research = 0 if buckets is None else buckets["research"]
        total = live + research
        cap = self._config.monthly_cap_micros
        remaining = cap - total if total < cap else 0
        return MonthlyBudgetSnapshot(
            month_key=month_key,
            live_spent_micros=live,
            research_spent_micros=research,
            total_spent_micros=total,
            cap_micros=cap,
            remaining_micros=remaining,
            alert_triggered=(
                month_key in self._alerted_months or self._is_alert_level(total)
            ),
            cap_reached=total >= cap,
        )

    def check_pre_call(
        self,
        *,
        budget: BudgetKind,
        estimated_cost_micros: int = 0,
        ts_us: int,
    ) -> MonthlyBudgetSnapshot:
        """Fail-closed pre-call check before invoking any LLM transport."""
        resolved_budget = _require_budget(budget)
        estimated = _require_int(
            estimated_cost_micros,
            name="estimated_cost_micros",
            minimum=0,
            maximum=MAX_INT64,
        )
        month_key = month_key_from_utc_us(ts_us)
        snap = self._build_snapshot(month_key)
        cap = self._config.monthly_cap_micros
        if snap.total_spent_micros >= cap or snap.total_spent_micros + estimated > cap:
            raise BudgetExceededError(
                month_key=month_key,
                budget=resolved_budget,
                spent_micros=snap.total_spent_micros,
                estimated_cost_micros=estimated,
                cap_micros=cap,
            )
        return snap

    def record_spend(
        self,
        *,
        budget: BudgetKind,
        cost_micros: int,
        ts_us: int,
    ) -> MonthlyBudgetSnapshot:
        """Record actual LLM spend in integer micros and trigger 80% alert if met."""
        resolved_budget = _require_budget(budget)
        cost = _require_int(
            cost_micros,
            name="cost_micros",
            minimum=0,
            maximum=MAX_INT64,
        )
        validated_ts = _require_positive_utc_us(ts_us, name="ts_us")
        month_key = month_key_from_utc_us(validated_ts)
        buckets = self._month_buckets(month_key)
        new_total = buckets["live"] + buckets["research"] + cost
        if new_total > MAX_INT64:
            raise ValueError("monthly spend exceeds signed 64-bit integer range")
        buckets[resolved_budget] += cost

        if self._is_alert_level(new_total) and month_key not in self._alerted_months:
            self._alerted_months.add(month_key)
            event = BudgetAlertEvent(
                month_key=month_key,
                spent_micros=new_total,
                cap_micros=self._config.monthly_cap_micros,
                threshold_pct=self._config.alert_threshold_pct,
                budget=resolved_budget,
                ts_us=validated_ts,
            )
            self._alert_events.append(event)
            if self._alert_callback is not None:
                self._alert_callback(event)

        return self._build_snapshot(month_key)

    def snapshot(
        self,
        *,
        ts_us: int | None = None,
        month_key: str | None = None,
    ) -> MonthlyBudgetSnapshot:
        """Return an immutable spend snapshot for the specified UTC month."""
        resolved_month = self._resolve_month_key(ts_us=ts_us, month_key=month_key)
        return self._build_snapshot(resolved_month)

    def spent_micros(
        self,
        *,
        ts_us: int | None = None,
        month_key: str | None = None,
        budget: BudgetKind | None = None,
    ) -> int:
        """Return spend in integer micros for one bucket or combined monthly total."""
        snap = self.snapshot(ts_us=ts_us, month_key=month_key)
        if budget is None:
            return snap.total_spent_micros
        resolved_budget = _require_budget(budget)
        if resolved_budget == "live":
            return snap.live_spent_micros
        return snap.research_spent_micros

    def remaining_micros(
        self,
        *,
        ts_us: int | None = None,
        month_key: str | None = None,
    ) -> int:
        """Return remaining combined monthly budget in integer micros (>= 0)."""
        return self.snapshot(ts_us=ts_us, month_key=month_key).remaining_micros

    def is_alert_triggered(
        self,
        *,
        ts_us: int | None = None,
        month_key: str | None = None,
    ) -> bool:
        """Return whether combined spend has reached the alert threshold."""
        return self.snapshot(ts_us=ts_us, month_key=month_key).alert_triggered

    def is_cap_reached(
        self,
        *,
        ts_us: int | None = None,
        month_key: str | None = None,
    ) -> bool:
        """Return whether combined spend has reached or exceeded the monthly cap."""
        return self.snapshot(ts_us=ts_us, month_key=month_key).cap_reached
