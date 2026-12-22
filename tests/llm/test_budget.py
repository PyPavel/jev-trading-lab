from __future__ import annotations

import ast
import logging
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.llm.budget import (
    DEFAULT_ALERT_THRESHOLD_PCT,
    DEFAULT_MONTHLY_CAP_MICROS,
    BudgetAlertEvent,
    BudgetConfig,
    BudgetExceededError,
    LLMBudgetEnforcer,
    month_key_from_utc_us,
)
from jev_trading_lab.risk.contracts import MAX_INT64, MICRO

ROOT = Path(__file__).resolve().parents[2]
BUDGET_MODULE = ROOT / "src/jev_trading_lab/llm/budget.py"

JUNE_1_US = datetime_to_utc_us(datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC))
JUNE_30_US = datetime_to_utc_us(datetime(2026, 6, 30, 23, 59, 59, tzinfo=UTC))
JULY_1_US = datetime_to_utc_us(datetime(2026, 7, 1, 0, 0, 0, tzinfo=UTC))


def test_budget_config_defaults_immutability_and_validation() -> None:
    cfg = BudgetConfig()
    assert cfg.monthly_cap_micros == 100_000_000
    assert cfg.monthly_cap_micros == DEFAULT_MONTHLY_CAP_MICROS
    assert cfg.alert_threshold_pct == DEFAULT_ALERT_THRESHOLD_PCT == 80
    assert type(cfg.monthly_cap_micros) is int
    assert len(cfg.canonical_hash()) == 64

    with pytest.raises(FrozenInstanceError):
        cfg.monthly_cap_micros = 50_000_000  # type: ignore[misc]

    for bad_cap in (100.0, 100.5, True, False, "100"):
        with pytest.raises(TypeError):
            BudgetConfig(monthly_cap_micros=bad_cap)  # type: ignore[arg-type]

    for invalid_cap in (0, -1, -100_000_000, MAX_INT64 + 1):
        with pytest.raises(ValueError):
            BudgetConfig(monthly_cap_micros=invalid_cap)

    for bad_pct in (80.0, True, False):
        with pytest.raises(TypeError):
            BudgetConfig(alert_threshold_pct=bad_pct)  # type: ignore[arg-type]

    for invalid_pct in (0, -10, 101):
        with pytest.raises(ValueError):
            BudgetConfig(alert_threshold_pct=invalid_pct)


def test_shared_monthly_cap_across_live_and_research_buckets() -> None:
    enforcer = LLMBudgetEnforcer()  # $100.00/mo default

    snap1 = enforcer.record_spend(
        budget="research", cost_micros=35 * MICRO, ts_us=JUNE_1_US
    )
    assert snap1.month_key == "2026-06"
    assert snap1.research_spent_micros == 35 * MICRO
    assert snap1.live_spent_micros == 0
    assert snap1.total_spent_micros == 35 * MICRO
    assert snap1.remaining_micros == 65 * MICRO
    assert snap1.alert_triggered is False
    assert snap1.cap_reached is False

    snap2 = enforcer.record_spend(
        budget="live", cost_micros=40 * MICRO, ts_us=JUNE_30_US
    )
    assert snap2.research_spent_micros == 35 * MICRO
    assert snap2.live_spent_micros == 40 * MICRO
    assert snap2.total_spent_micros == 75 * MICRO
    assert snap2.remaining_micros == 25 * MICRO
    assert snap2.alert_triggered is False

    assert enforcer.spent_micros(ts_us=JUNE_1_US, budget="research") == 35 * MICRO
    assert enforcer.spent_micros(ts_us=JUNE_1_US, budget="live") == 40 * MICRO
    assert enforcer.spent_micros(ts_us=JUNE_1_US) == 75 * MICRO
    assert enforcer.remaining_micros(month_key="2026-06") == 25 * MICRO


def test_80_percent_alert_exact_boundary_and_single_callback_per_month() -> None:
    alerts: list[BudgetAlertEvent] = []
    enforcer = LLMBudgetEnforcer(alert_callback=alerts.append)

    # $79.999999 -> 1 micro below 80% threshold
    enforcer.record_spend(budget="research", cost_micros=79_999_999, ts_us=JUNE_1_US)
    assert enforcer.is_alert_triggered(ts_us=JUNE_1_US) is False
    assert alerts == []

    # +1 micro in live bucket -> combined hits exact $80.000000 (80%)
    snap = enforcer.record_spend(budget="live", cost_micros=1, ts_us=JUNE_30_US)
    assert snap.total_spent_micros == 80_000_000
    assert snap.alert_triggered is True
    assert enforcer.is_alert_triggered(month_key="2026-06") is True
    assert len(alerts) == 1
    assert alerts[0].month_key == "2026-06"
    assert alerts[0].spent_micros == 80_000_000
    assert alerts[0].cap_micros == 100_000_000
    assert alerts[0].threshold_pct == 80
    assert alerts[0].budget == "live"
    assert alerts[0].ts_us == JUNE_30_US
    assert len(alerts[0].canonical_hash()) == 64

    # Further spend in same month keeps flag True without duplicating callback
    enforcer.record_spend(budget="research", cost_micros=5 * MICRO, ts_us=JUNE_30_US)
    assert enforcer.is_alert_triggered(month_key="2026-06") is True
    assert len(alerts) == 1
    assert len(enforcer.alert_events) == 1


def test_80_percent_exact_integer_cross_multiplication_on_prime_cap() -> None:
    # Cap = 99 micros -> 80% = 79.2 micros
    # spent = 79 -> 79 * 100 = 7900 < 99 * 80 = 7920 (no alert)
    # spent = 80 -> 80 * 100 = 8000 >= 99 * 80 = 7920 (alert)
    alerts: list[BudgetAlertEvent] = []
    enforcer = LLMBudgetEnforcer(
        BudgetConfig(monthly_cap_micros=99, alert_threshold_pct=80),
        alert_callback=alerts.append,
    )
    enforcer.record_spend(budget="live", cost_micros=79, ts_us=JUNE_1_US)
    assert enforcer.is_alert_triggered(ts_us=JUNE_1_US) is False
    assert alerts == []

    enforcer.record_spend(budget="research", cost_micros=1, ts_us=JUNE_1_US)
    assert enforcer.is_alert_triggered(ts_us=JUNE_1_US) is True
    assert len(alerts) == 1


def test_100_percent_hard_stop_pre_call_fail_closed() -> None:
    enforcer = LLMBudgetEnforcer()
    enforcer.record_spend(budget="research", cost_micros=60 * MICRO, ts_us=JUNE_1_US)
    enforcer.record_spend(budget="live", cost_micros=39 * MICRO, ts_us=JUNE_1_US)

    # Exactly remaining $1.00 is permitted pre-call
    snap = enforcer.check_pre_call(
        budget="live", estimated_cost_micros=1 * MICRO, ts_us=JUNE_30_US
    )
    assert snap.remaining_micros == 1 * MICRO

    # $1.00 + 1 micro breaches cap -> blocked pre-call
    with pytest.raises(BudgetExceededError) as exc_info:
        enforcer.check_pre_call(
            budget="live", estimated_cost_micros=1 * MICRO + 1, ts_us=JUNE_30_US
        )
    assert exc_info.value.month_key == "2026-06"
    assert exc_info.value.budget == "live"
    assert exc_info.value.spent_micros == 99 * MICRO
    assert exc_info.value.estimated_cost_micros == 1 * MICRO + 1
    assert exc_info.value.cap_micros == 100 * MICRO

    # Record final $1.00 -> cap reached (100%)
    final_snap = enforcer.record_spend(
        budget="live", cost_micros=1 * MICRO, ts_us=JUNE_30_US
    )
    assert final_snap.cap_reached is True
    assert final_snap.remaining_micros == 0
    assert enforcer.is_cap_reached(ts_us=JUNE_30_US) is True

    # Once spent >= cap, even estimated_cost_micros=0 is blocked for BOTH buckets
    for bucket in ("live", "research"):
        with pytest.raises(BudgetExceededError):
            enforcer.check_pre_call(
                budget=bucket,  # type: ignore[arg-type]
                estimated_cost_micros=0,
                ts_us=JUNE_30_US,
            )


def test_month_scoping_isolates_spend_and_alerts_across_utc_months() -> None:
    alerts: list[BudgetAlertEvent] = []
    enforcer = LLMBudgetEnforcer(alert_callback=alerts.append)

    assert month_key_from_utc_us(JUNE_30_US) == "2026-06"
    assert month_key_from_utc_us(JULY_1_US) == "2026-07"

    enforcer.record_spend(budget="live", cost_micros=100 * MICRO, ts_us=JUNE_30_US)
    assert enforcer.is_cap_reached(month_key="2026-06") is True
    assert len(alerts) == 1

    # Next UTC month starts fresh at 0 spend
    july_snap = enforcer.check_pre_call(
        budget="research", estimated_cost_micros=10 * MICRO, ts_us=JULY_1_US
    )
    assert july_snap.month_key == "2026-07"
    assert july_snap.total_spent_micros == 0
    assert july_snap.remaining_micros == 100 * MICRO
    assert july_snap.alert_triggered is False
    assert july_snap.cap_reached is False

    # Alert triggers independently in July
    enforcer.record_spend(budget="research", cost_micros=80 * MICRO, ts_us=JULY_1_US)
    assert len(alerts) == 2
    assert alerts[1].month_key == "2026-07"


def test_budget_enforcer_rejects_float_bool_and_invalid_inputs() -> None:
    enforcer = LLMBudgetEnforcer()

    for bad_cost in (1.0, 0.5, True, False, "100"):
        with pytest.raises(TypeError):
            enforcer.record_spend(
                budget="live",
                cost_micros=bad_cost,  # type: ignore[arg-type]
                ts_us=JUNE_1_US,
            )
        with pytest.raises(TypeError):
            enforcer.check_pre_call(
                budget="live",
                estimated_cost_micros=bad_cost,  # type: ignore[arg-type]
                ts_us=JUNE_1_US,
            )

    with pytest.raises(ValueError):
        enforcer.record_spend(budget="live", cost_micros=-1, ts_us=JUNE_1_US)
    with pytest.raises(ValueError):
        enforcer.check_pre_call(
            budget="live", estimated_cost_micros=-1, ts_us=JUNE_1_US
        )
    with pytest.raises(ValueError, match="budget"):
        enforcer.record_spend(
            budget="Live",  # type: ignore[arg-type]
            cost_micros=10,
            ts_us=JUNE_1_US,
        )
    with pytest.raises(TypeError):
        enforcer.record_spend(
            budget="live",
            cost_micros=10,
            ts_us=float(JUNE_1_US),  # type: ignore[arg-type]
        )
    with pytest.raises(TypeError):
        enforcer.record_spend(budget="live", cost_micros=10, ts_us=True)
    with pytest.raises(ValueError):
        enforcer.snapshot()
    with pytest.raises(ValueError):
        enforcer.snapshot(ts_us=JUNE_1_US, month_key="2026-06")
    with pytest.raises(ValueError):
        enforcer.snapshot(month_key="2026-13")


def test_alert_callback_exception_is_logged_and_never_breaks_record_spend(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def exploding_callback(_event: BudgetAlertEvent) -> None:
        raise RuntimeError("alert webhook offline")

    enforcer = LLMBudgetEnforcer(alert_callback=exploding_callback)

    with caplog.at_level(logging.ERROR, logger="jev_trading_lab.llm.budget"):
        snap = enforcer.record_spend(
            budget="research", cost_micros=85 * MICRO, ts_us=JUNE_1_US
        )

    assert snap.total_spent_micros == 85 * MICRO
    assert snap.alert_triggered is True
    assert enforcer.spent_micros(ts_us=JUNE_1_US) == 85 * MICRO
    assert len(enforcer.alert_events) == 1
    assert enforcer.alert_events[0].kind == "threshold"
    assert any(
        "alert_callback raised an exception" in r.message for r in caplog.records
    )


def test_overshoot_logs_warning_and_emits_overshoot_alert(
    caplog: pytest.LogCaptureFixture,
) -> None:
    alerts: list[BudgetAlertEvent] = []
    enforcer = LLMBudgetEnforcer(alert_callback=alerts.append)

    enforcer.record_spend(budget="research", cost_micros=90 * MICRO, ts_us=JUNE_1_US)
    assert len(alerts) == 1
    assert alerts[0].kind == "threshold"
    assert enforcer.overshoot_events == ()

    with caplog.at_level(logging.WARNING, logger="jev_trading_lab.llm.budget"):
        snap = enforcer.record_spend(
            budget="live", cost_micros=20 * MICRO, ts_us=JUNE_30_US
        )

    assert snap.total_spent_micros == 110 * MICRO
    assert snap.cap_reached is True
    assert snap.remaining_micros == 0
    assert len(alerts) == 2
    assert alerts[1].kind == "overshoot"
    assert alerts[1].threshold_pct == 100
    assert alerts[1].spent_micros == 110 * MICRO
    assert alerts[1].cap_micros == 100 * MICRO
    assert len(enforcer.overshoot_events) == 1
    assert any("cap overshot" in r.message for r in caplog.records)


def test_require_positive_estimate_reservation_and_billing_clock() -> None:
    enforcer = LLMBudgetEnforcer(billing_clock=lambda: JUNE_1_US)

    with pytest.raises(ValueError, match="estimated_cost_micros must be > 0"):
        enforcer.check_pre_call(
            budget="live",
            estimated_cost_micros=0,
            require_positive_estimate=True,
        )

    reserved = enforcer.reserve_pre_call(
        budget="live",
        estimated_cost_micros=60 * MICRO,
        require_positive_estimate=True,
    )
    assert reserved == 60 * MICRO
    assert enforcer.remaining_micros(month_key="2026-06") == 40 * MICRO

    # Second concurrent $60 reservation breaches the $100 cap
    with pytest.raises(BudgetExceededError):
        enforcer.reserve_pre_call(
            budget="research",
            estimated_cost_micros=60 * MICRO,
            require_positive_estimate=True,
        )

    snap = enforcer.settle_reservation(
        budget="live",
        reserved_micros=reserved,
        actual_cost_micros=55 * MICRO,
    )
    assert snap.total_spent_micros == 55 * MICRO
    assert snap.remaining_micros == 45 * MICRO


def test_budget_module_uses_zero_floats_and_zero_wall_clock() -> None:
    tree = ast.parse(
        BUDGET_MODULE.read_text(encoding="utf-8"), filename=str(BUDGET_MODULE)
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant):
            assert type(node.value) is not float, (
                f"budget.py contains float literal {node.value!r}"
            )
        elif isinstance(node, ast.BinOp):
            assert not isinstance(node.op, ast.Div), (
                "budget.py uses float true-division '/'"
            )
        elif isinstance(node, ast.Name):
            assert node.id != "float", "budget.py references builtin float"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"now", "utcnow"}
