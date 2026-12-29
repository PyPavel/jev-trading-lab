"""Purely deterministic integer-micros risk layer (P3-2).

All sizing, drawdown, daily-loss, position-cap, gross-exposure, and quote-age
checks execute strictly in built-in ``int`` arithmetic (zero ``float`` and zero
broker/LLM imports):

- Latching ``HALT`` at ``-10%`` drawdown (``halt_drawdown_bps=1_000``): once
  triggered, stays ``HALTED`` even if equity recovers, until explicit operator
  reset (:meth:`DeterministicRiskLayer.reset_halt`). Blocks new entries while
  allowing strictly risk-reducing exits.
- Daily loss limit at ``-2%`` / day (``daily_loss_limit_bps=200``): blocks new
  entries while allowing strictly risk-reducing exits.
- Max position size ``<= 10%`` of equity per ticker (``max_position_bps=1_000``)
  checked via exact integer cross-multiplication.
- Max gross exposure ``<= 100%`` of equity (``max_gross_exposure_bps=10_000``)
  checked via exact integer cross-multiplication.
- Order-time stale-quote block at ``60 s`` (``max_quote_age_s=60``, C4):
  fail-closed on missing, non-positive, mismatched-symbol, stale
  (``age > 60 s``), or future (``quote_ts_us > now_ts_us + 2 s``) quotes
  when ``enforce_quote_freshness=True``. Strictly risk-reducing ``SELL``
  exits are not blocked by stale, future, or missing quotes; without a
  usable quote price the exit quantity is the full held ledger quantity.
- Deterministic, idempotent SHA-256 ``client_order_id`` deduplication
  preventing replayed signals from generating duplicate approved orders.
- Latched ``HALT`` and approved ids persist through :class:`RiskStateStore`.
  Store errors fail closed with ``RISK_STATE_UNAVAILABLE``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal

from jev_trading_lab.core.ids import CanonicalValue, canonical_hash
from jev_trading_lab.risk.config_env import read_max_quote_age_s
from jev_trading_lab.risk.contracts import (
    BPS_SCALE,
    MAX_FUTURE_SKEW_US,
    MAX_INT64,
    MICRO,
    PortfolioRiskState,
    QuoteSnapshot,
    RiskRejectionReason,
    RiskStatus,
    RiskVerdict,
    Signal,
    SignalSide,
    _require_int,
    _require_nonempty_str,
    _require_positive_utc_us,
    derive_client_order_id,
)
from jev_trading_lab.risk.state_store import (
    DuplicateClientOrderIdError,
    InMemoryRiskStateStore,
    RiskStateStore,
    RiskStateStoreError,
    StoredHaltEvent,
)

HaltAction = Literal["HALT_TRIGGERED", "HALT_RESET"]
_MAX_GROSS_BPS_LIMIT: Final[int] = 100_000


def _require_bool(value: object, *, name: str) -> bool:
    if type(value) is not bool:
        raise TypeError(f"{name} must be a bool")
    return value


def _round_half_to_even(numerator: int, denominator: int) -> int:
    sign = -1 if numerator < 0 else 1
    abs_num = -numerator if numerator < 0 else numerator
    quotient, remainder = divmod(abs_num, denominator)
    twice_remainder = remainder * 2
    if twice_remainder > denominator or (
        twice_remainder == denominator and (quotient & 1) == 1
    ):
        quotient += 1
    return sign * quotient


@dataclass(frozen=True, slots=True)
class RiskConfig:
    """Immutable deterministic risk policy configuration.

    Defaults align with ``PLAN.md`` and ``METRICS.md`` v1:
    - ``max_position_bps = 1_000`` (10% of equity per ticker)
    - ``max_gross_exposure_bps = 10_000`` (100% of equity gross exposure)
    - ``daily_loss_limit_bps = 200`` (-2% daily loss limit)
    - ``halt_drawdown_bps = 1_000`` (-10% drawdown triggers latching HALT)
    - ``max_quote_age_s = 60`` (C4 order-time stale-quote cutoff)
    - ``enforce_quote_freshness = True`` (fail-closed in paper/live mode)
    - ``allow_shorting = False`` (long-only default matching PortfolioLedger)
    """

    max_position_bps: int = 1_000
    max_gross_exposure_bps: int = 10_000
    daily_loss_limit_bps: int = 200
    halt_drawdown_bps: int = 1_000
    max_quote_age_s: int = 60
    enforce_quote_freshness: bool = True
    allow_shorting: bool = False

    def __post_init__(self) -> None:
        max_gross = _require_int(
            self.max_gross_exposure_bps,
            name="max_gross_exposure_bps",
            minimum=1,
            maximum=_MAX_GROSS_BPS_LIMIT,
        )
        _require_int(
            self.max_position_bps,
            name="max_position_bps",
            minimum=1,
            maximum=max_gross,
        )
        _require_int(
            self.daily_loss_limit_bps,
            name="daily_loss_limit_bps",
            minimum=1,
            maximum=BPS_SCALE,
        )
        _require_int(
            self.halt_drawdown_bps,
            name="halt_drawdown_bps",
            minimum=1,
            maximum=BPS_SCALE,
        )
        _require_int(
            self.max_quote_age_s,
            name="max_quote_age_s",
            minimum=0,
            maximum=MAX_INT64 // MICRO,
        )
        _require_bool(
            self.enforce_quote_freshness,
            name="enforce_quote_freshness",
        )
        _require_bool(self.allow_shorting, name="allow_shorting")

    @property
    def max_quote_age_us(self) -> int:
        """Return ``max_quote_age_s`` expressed in integer microseconds."""
        return self.max_quote_age_s * MICRO

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "allow_shorting": self.allow_shorting,
            "daily_loss_limit_bps": self.daily_loss_limit_bps,
            "enforce_quote_freshness": self.enforce_quote_freshness,
            "halt_drawdown_bps": self.halt_drawdown_bps,
            "max_gross_exposure_bps": self.max_gross_exposure_bps,
            "max_position_bps": self.max_position_bps,
            "max_quote_age_s": self.max_quote_age_s,
        }

    def canonical_hash(self) -> str:
        return canonical_hash("risk_config", self.to_canonical())


@dataclass(frozen=True, slots=True)
class HaltAuditEvent:
    """Immutable audit record for drawdown HALT triggers and operator resets."""

    action: HaltAction
    reason: str
    ts_us: int | None
    equity_micros: int | None = None
    peak_equity_micros: int | None = None

    def to_canonical(self) -> dict[str, CanonicalValue]:
        return {
            "action": self.action,
            "equity_micros": self.equity_micros,
            "peak_equity_micros": self.peak_equity_micros,
            "reason": self.reason,
            "ts_us": self.ts_us,
        }


class DeterministicRiskLayer:
    """Stateful, purely deterministic integer-micros risk gatekeeper.

    Tracks:
    - Latching drawdown ``HALT`` state (cleared only via :meth:`reset_halt`).
    - Approved ``client_order_id`` set for strict signal deduplication so a
      replayed signal never produces a duplicate approved order.
    """

    def __init__(
        self,
        config: RiskConfig | None = None,
        store: RiskStateStore | None = None,
    ) -> None:
        if config is None:
            resolved = RiskConfig(max_quote_age_s=read_max_quote_age_s())
        elif isinstance(config, RiskConfig):
            resolved = config
        else:
            raise TypeError("config must be a RiskConfig or None")
        self._config: RiskConfig = resolved
        self._store: RiskStateStore = (
            InMemoryRiskStateStore() if store is None else store
        )
        self._halted: bool = False
        self._halt_history: list[HaltAuditEvent] = []
        self._approved_client_order_ids: set[str] = set()
        self._store_unavailable: bool = False
        try:
            loaded = self._store.load()
        except Exception:
            self._store_unavailable = True
        else:
            self._halted = loaded.halted
            self._halt_history = [
                HaltAuditEvent(
                    action=event.action,
                    reason=event.reason,
                    ts_us=event.ts_us,
                    equity_micros=event.equity_micros,
                    peak_equity_micros=event.peak_equity_micros,
                )
                for event in loaded.halt_history
            ]
            self._approved_client_order_ids = set(loaded.approved_client_order_ids)

    @property
    def config(self) -> RiskConfig:
        """Return the immutable :class:`RiskConfig`."""
        return self._config

    @property
    def is_halted(self) -> bool:
        """Return whether the drawdown ``HALT`` latch is currently active."""
        return self._halted

    @property
    def halt_history(self) -> tuple[HaltAuditEvent, ...]:
        """Return immutable audit log of HALT trigger and reset events."""
        return tuple(self._halt_history)

    @property
    def approved_client_order_ids(self) -> frozenset[str]:
        """Return all ``client_order_id`` values previously approved."""
        return frozenset(self._approved_client_order_ids)

    def has_approved_client_order_id(self, client_order_id: str) -> bool:
        """Return whether ``client_order_id`` has already been approved."""
        _require_nonempty_str(client_order_id, name="client_order_id")
        return client_order_id in self._approved_client_order_ids

    def reset_halt(
        self,
        operator_reason: str,
        *,
        reset_ts_us: int | None = None,
    ) -> None:
        """Explicitly clear the latching drawdown ``HALT`` after operator review."""
        reason = _require_nonempty_str(operator_reason, name="operator_reason")
        ts_us = (
            None
            if reset_ts_us is None
            else _require_positive_utc_us(reset_ts_us, name="reset_ts_us")
        )
        event = HaltAuditEvent(
            action="HALT_RESET",
            reason=reason,
            ts_us=ts_us,
        )
        try:
            self._store.persist_halt_event(
                StoredHaltEvent(
                    action=event.action,
                    reason=event.reason,
                    ts_us=event.ts_us,
                    equity_micros=event.equity_micros,
                    peak_equity_micros=event.peak_equity_micros,
                )
            )
        except Exception as error:
            self._store_unavailable = True
            raise RiskStateStoreError("risk state store is unavailable") from error
        self._halted = False
        self._halt_history.append(event)

    def _update_drawdown_latch(
        self,
        state: PortfolioRiskState,
        eval_ts_us: int,
    ) -> None:
        if state.peak_equity_micros <= 0:
            return
        effective_peak = (
            state.peak_equity_micros
            if state.peak_equity_micros >= state.equity_micros
            else state.equity_micros
        )
        drawdown_micros = effective_peak - state.equity_micros
        if (
            drawdown_micros * BPS_SCALE
            >= effective_peak * self._config.halt_drawdown_bps
        ):
            if not self._halted:
                event = HaltAuditEvent(
                    action="HALT_TRIGGERED",
                    reason="drawdown_limit_breached",
                    ts_us=eval_ts_us,
                    equity_micros=state.equity_micros,
                    peak_equity_micros=effective_peak,
                )
                try:
                    self._store.persist_halt_event(
                        StoredHaltEvent(
                            action=event.action,
                            reason=event.reason,
                            ts_us=event.ts_us,
                            equity_micros=event.equity_micros,
                            peak_equity_micros=event.peak_equity_micros,
                        )
                    )
                except Exception:
                    self._store_unavailable = True
                self._halted = True
                self._halt_history.append(event)

    def _is_daily_loss_breached(self, state: PortfolioRiskState) -> bool:
        if state.day_start_equity_micros <= 0:
            return False
        daily_loss = state.day_start_equity_micros - state.equity_micros
        if daily_loss <= 0:
            return False
        return (
            daily_loss * BPS_SCALE
            >= state.day_start_equity_micros * self._config.daily_loss_limit_bps
        )

    def evaluate(
        self,
        signal: Signal,
        state: PortfolioRiskState,
        quote: QuoteSnapshot | None = None,
        *,
        now_ts_us: int | None = None,
    ) -> RiskVerdict:
        """Deterministically evaluate ``signal`` against all configured risk gates.

        Parameters
        ----------
        signal:
            Validated immutable :class:`Signal` (never an order).
        state:
            Current :class:`PortfolioRiskState` snapshot in integer micros.
        quote:
            Order-time :class:`QuoteSnapshot` for freshness (C4) and share
            conversion. Required when ``config.enforce_quote_freshness=True``
            or when ``signal.quantity_micros`` is specified.
        now_ts_us:
            Injected evaluation clock timestamp in UTC microseconds. Defaults
            to ``signal.asof_ts_us`` when omitted. Wall-clock time is never
            read.
        """
        if not isinstance(signal, Signal):
            raise TypeError("signal must be a Signal")
        if not isinstance(state, PortfolioRiskState):
            raise TypeError("state must be a PortfolioRiskState")
        if quote is not None and not isinstance(quote, QuoteSnapshot):
            raise TypeError("quote must be a QuoteSnapshot or None")

        eval_ts_us = (
            signal.asof_ts_us
            if now_ts_us is None
            else _require_positive_utc_us(now_ts_us, name="now_ts_us")
        )
        client_order_id = derive_client_order_id(signal)

        # Always evaluate and latch drawdown HALT first so recovery never clears it.
        self._update_drawdown_latch(state, eval_ts_us)

        if signal.side is SignalSide.HOLD:
            return RiskVerdict(
                status=RiskStatus.APPROVED,
                reasons=(),
                client_order_id=client_order_id,
                approved_quantity_micros=0,
                approved_notional_micros=0,
                asof_ts_us=eval_ts_us,
            )

        if self._store_unavailable:
            return RiskVerdict(
                status=RiskStatus.REJECTED,
                reasons=(RiskRejectionReason.RISK_STATE_UNAVAILABLE,),
                client_order_id=client_order_id,
                approved_quantity_micros=0,
                approved_notional_micros=0,
                asof_ts_us=eval_ts_us,
            )

        if client_order_id in self._approved_client_order_ids:
            return RiskVerdict(
                status=RiskStatus.REJECTED,
                reasons=(RiskRejectionReason.DUPLICATE_SIGNAL,),
                client_order_id=client_order_id,
                approved_quantity_micros=0,
                approved_notional_micros=0,
                asof_ts_us=eval_ts_us,
            )

        reasons: list[RiskRejectionReason] = []

        equity_valid = (
            state.equity_micros > 0
            and state.peak_equity_micros > 0
            and state.day_start_equity_micros > 0
        )
        if not equity_valid:
            reasons.append(RiskRejectionReason.NON_POSITIVE_EQUITY)

        current_pos = state.position_notional_micros(signal.symbol)
        qty_known = signal.symbol in state.positions_quantity_micros
        held_qty = state.position_quantity_micros(signal.symbol)
        sell_reduces_long = current_pos > 0 and signal.side is SignalSide.SELL

        # Quote validation and order-time freshness gate (C4).
        quote_price_usable = False
        quote_unusable_for_exit = False
        freshness_reasons: list[RiskRejectionReason] = []
        if quote is None:
            if self._config.enforce_quote_freshness or (
                signal.quantity_micros is not None
            ):
                freshness_reasons.append(RiskRejectionReason.MISSING_QUOTE)
                quote_unusable_for_exit = True
        else:
            symbol_matches = quote.symbol == signal.symbol
            if not symbol_matches:
                reasons.append(RiskRejectionReason.QUOTE_SYMBOL_MISMATCH)
            if not quote.is_valid_price:
                reasons.append(RiskRejectionReason.INVALID_QUOTE_PRICE)
            if symbol_matches and quote.is_valid_price:
                quote_price_usable = True
            if self._config.enforce_quote_freshness:
                if quote.quote_ts_us > eval_ts_us + MAX_FUTURE_SKEW_US:
                    freshness_reasons.append(RiskRejectionReason.FUTURE_QUOTE)
                    quote_unusable_for_exit = True
                elif eval_ts_us - quote.quote_ts_us > self._config.max_quote_age_us:
                    freshness_reasons.append(RiskRejectionReason.STALE_QUOTE)
                    quote_unusable_for_exit = True

        # Unknown ledger quantity may be inferred only from a fresh usable quote.
        # Round down so a derived holding never overstates inventory.
        if (
            not qty_known
            and quote_price_usable
            and not quote_unusable_for_exit
            and current_pos > 0
            and quote is not None
        ):
            held_qty = (current_pos * MICRO) // quote.price_micros

        oversell = False
        if sell_reduces_long:
            if signal.quantity_micros is not None:
                oversell = held_qty <= 0 or signal.quantity_micros > held_qty
            elif signal.target_notional_micros is not None:
                oversell = signal.target_notional_micros > current_pos
            elif signal.target_weight_bps is not None:
                oversell = (
                    state.equity_micros <= 0
                    or state.equity_micros * signal.target_weight_bps
                    > current_pos * BPS_SCALE
                )
        stale_exit_candidate = sell_reduces_long and not oversell
        stale_exit = stale_exit_candidate and quote_unusable_for_exit
        if not stale_exit:
            reasons.extend(freshness_reasons)
        elif held_qty <= 0:
            reasons.append(RiskRejectionReason.MISSING_QUOTE)
        if (
            oversell
            and not self._config.allow_shorting
            and RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED not in reasons
        ):
            reasons.append(RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED)

        # Exact integer sizing & post-trade exposure math.
        order_notional_micros: int | None = None
        approved_quantity_micros = 0
        scale: int | None = None
        order_scaled: int | None = None

        if stale_exit and held_qty > 0:
            # Never size a stale/missing/future exit from the quote price.
            approved_quantity_micros = held_qty
            order_notional_micros = current_pos
            scale = 1
            order_scaled = current_pos
            quote_price_usable = False
        elif signal.target_notional_micros is not None:
            order_notional_micros = signal.target_notional_micros
            scale = 1
            order_scaled = order_notional_micros
            if quote_price_usable:
                assert quote is not None
                approved_quantity_micros = (
                    order_notional_micros * MICRO
                ) // quote.price_micros
                if approved_quantity_micros <= 0:
                    reasons.append(RiskRejectionReason.ZERO_APPROVED_QUANTITY)
        elif signal.quantity_micros is not None:
            approved_quantity_micros = signal.quantity_micros
            if quote_price_usable:
                assert quote is not None
                order_notional_micros = _round_half_to_even(
                    approved_quantity_micros * quote.price_micros,
                    MICRO,
                )
                scale = MICRO
                order_scaled = approved_quantity_micros * quote.price_micros
                if order_notional_micros <= 0:
                    reasons.append(RiskRejectionReason.ZERO_APPROVED_QUANTITY)
        elif signal.target_weight_bps is not None:
            if state.equity_micros > 0:
                order_notional_micros = (
                    state.equity_micros * signal.target_weight_bps
                ) // BPS_SCALE
                scale = BPS_SCALE
                order_scaled = state.equity_micros * signal.target_weight_bps
                if order_notional_micros <= 0:
                    reasons.append(RiskRejectionReason.ZERO_APPROVED_QUANTITY)
                elif quote_price_usable:
                    assert quote is not None
                    approved_quantity_micros = (
                        order_notional_micros * MICRO
                    ) // quote.price_micros
                    if approved_quantity_micros <= 0:
                        reasons.append(RiskRejectionReason.ZERO_APPROVED_QUANTITY)

        if scale is not None and order_scaled is not None:
            current_pos_scaled = current_pos * scale
            delta_scaled = (
                order_scaled if signal.side is SignalSide.BUY else -order_scaled
            )
            post_pos_scaled = current_pos_scaled + delta_scaled

            is_risk_reducing = (
                current_pos > 0
                and signal.side is SignalSide.SELL
                and 0 <= post_pos_scaled < current_pos_scaled
            ) or (
                current_pos < 0
                and signal.side is SignalSide.BUY
                and current_pos_scaled < post_pos_scaled <= 0
            )

            if (
                not self._config.allow_shorting
                and post_pos_scaled < 0
                and not is_risk_reducing
                and RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED not in reasons
            ):
                reasons.append(RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED)

            if not is_risk_reducing:
                if self._halted:
                    reasons.append(RiskRejectionReason.HALTED_DRAWDOWN)
                if self._is_daily_loss_breached(state):
                    reasons.append(RiskRejectionReason.DAILY_LOSS_LIMIT)
                if state.equity_micros > 0:
                    if (
                        abs(post_pos_scaled) * BPS_SCALE
                        > state.equity_micros * self._config.max_position_bps * scale
                    ):
                        reasons.append(RiskRejectionReason.MAX_POSITION_SIZE)

                    other_gross = sum(
                        abs(val)
                        for sym, val in state.positions_notional_micros.items()
                        if sym != signal.symbol
                    )
                    post_gross_scaled = other_gross * scale + abs(post_pos_scaled)
                    if (
                        post_gross_scaled * BPS_SCALE
                        > state.equity_micros
                        * self._config.max_gross_exposure_bps
                        * scale
                    ):
                        reasons.append(RiskRejectionReason.MAX_GROSS_EXPOSURE)
        else:
            # Order notional could not be determined (missing/invalid quote or
            # non-positive equity). Still apply drawdown/daily-loss gates when
            # the signal is clearly not reducing an existing position.
            could_be_exit = (current_pos > 0 and signal.side is SignalSide.SELL) or (
                current_pos < 0 and signal.side is SignalSide.BUY
            )
            if not could_be_exit:
                if (
                    not self._config.allow_shorting
                    and signal.side is SignalSide.SELL
                    and current_pos <= 0
                    and RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED not in reasons
                ):
                    reasons.append(RiskRejectionReason.SHORT_SELLING_NOT_ALLOWED)
                if self._halted:
                    reasons.append(RiskRejectionReason.HALTED_DRAWDOWN)
                if self._is_daily_loss_breached(state):
                    reasons.append(RiskRejectionReason.DAILY_LOSS_LIMIT)

        if not reasons:
            assert order_notional_micros is not None
            if (
                order_notional_micros > MAX_INT64
                or approved_quantity_micros > MAX_INT64
            ):
                reasons.append(RiskRejectionReason.INVALID_SIGNAL)

        if not reasons:
            assert order_notional_micros is not None
            try:
                self._store.persist_approved_order(
                    client_order_id,
                    approved_quantity_micros=approved_quantity_micros,
                    approved_notional_micros=order_notional_micros,
                    asof_ts_us=eval_ts_us,
                )
            except DuplicateClientOrderIdError:
                self._approved_client_order_ids.add(client_order_id)
                return RiskVerdict(
                    status=RiskStatus.REJECTED,
                    reasons=(RiskRejectionReason.DUPLICATE_SIGNAL,),
                    client_order_id=client_order_id,
                    approved_quantity_micros=0,
                    approved_notional_micros=0,
                    asof_ts_us=eval_ts_us,
                )
            except Exception:
                self._store_unavailable = True
                return RiskVerdict(
                    status=RiskStatus.REJECTED,
                    reasons=(RiskRejectionReason.RISK_STATE_UNAVAILABLE,),
                    client_order_id=client_order_id,
                    approved_quantity_micros=0,
                    approved_notional_micros=0,
                    asof_ts_us=eval_ts_us,
                )
            self._approved_client_order_ids.add(client_order_id)
            return RiskVerdict(
                status=RiskStatus.APPROVED,
                reasons=(),
                client_order_id=client_order_id,
                approved_quantity_micros=approved_quantity_micros,
                approved_notional_micros=order_notional_micros,
                asof_ts_us=eval_ts_us,
            )

        status = (
            RiskStatus.HALTED
            if RiskRejectionReason.HALTED_DRAWDOWN in reasons
            else RiskStatus.REJECTED
        )
        return RiskVerdict(
            status=status,
            reasons=tuple(reasons),
            client_order_id=client_order_id,
            approved_quantity_micros=0,
            approved_notional_micros=0,
            asof_ts_us=eval_ts_us,
        )
