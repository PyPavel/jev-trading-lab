from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone

import pytest

from jev_trading_lab.core.ids import canonical_json_bytes
from jev_trading_lab.risk import (
    BPS_SCALE,
    MAX_INT64,
    MICRO,
    PortfolioRiskState,
    QuoteSnapshot,
    RiskConfig,
    RiskRejectionReason,
    RiskStatus,
    RiskVerdict,
    Signal,
    SignalSide,
    derive_client_order_id,
)

ASOF_US = 1_760_000_000_000_000


def _valid_signal_dict(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "symbol": "AAPL",
        "side": "BUY",
        "asof_ts_us": ASOF_US,
        "strategy_id": "momentum-v1",
        "signal_id": "sig-001",
        "target_notional_micros": 1_000_000_000,
    }
    payload.update(overrides)
    return payload


def test_signal_valid_notional_quantity_weight_and_hold() -> None:
    by_notional = Signal(
        symbol="aapl",
        side=SignalSide.BUY,
        asof_ts_us=ASOF_US,
        strategy_id="strat-a",
        signal_id="sig-1",
        target_notional_micros=5_000_000_000,
        confidence_bps=7_500,
        horizon_bars=5,
        stop_loss_bps=300,
        rationale="Strong 12-1 momentum",
    )
    assert by_notional.symbol == "AAPL"
    assert by_notional.side is SignalSide.BUY

    by_qty = Signal(
        symbol="MSFT",
        side=SignalSide.SELL,
        asof_ts_us=ASOF_US,
        strategy_id="strat-a",
        signal_id="sig-2",
        quantity_micros=10 * MICRO,
    )
    assert by_qty.quantity_micros == 10 * MICRO

    by_weight = Signal(
        symbol="NVDA",
        side=SignalSide.BUY,
        asof_ts_us=ASOF_US,
        strategy_id="strat-a",
        signal_id="sig-3",
        target_weight_bps=500,
    )
    assert by_weight.target_weight_bps == 500

    hold = Signal(
        symbol="SPY",
        side=SignalSide.HOLD,
        asof_ts_us=ASOF_US,
        strategy_id="strat-a",
        signal_id="sig-4",
    )
    assert hold.side is SignalSide.HOLD
    assert hold.target_notional_micros is None
    assert hold.quantity_micros is None
    assert hold.target_weight_bps is None


def test_signal_immutability_and_slots() -> None:
    sig = Signal.from_dict(_valid_signal_dict())
    with pytest.raises(FrozenInstanceError):
        sig.symbol = "MSFT"  # type: ignore[misc]
    assert not hasattr(sig, "__dict__")


def test_signal_from_json_valid_str_and_bytes() -> None:
    raw = json.dumps(_valid_signal_dict(confidence_bps=8_000, rationale="test"))
    s_str = Signal.from_json(raw)
    s_bytes = Signal.from_json(raw.encode("utf-8"))
    assert s_str == s_bytes
    assert s_str.canonical_hash() == s_bytes.canonical_hash()


def test_signal_from_json_rejects_extra_keys() -> None:
    raw = json.dumps(_valid_signal_dict(unexpected_field=123))
    with pytest.raises(ValueError, match="unknown signal fields"):
        Signal.from_json(raw)


def test_signal_from_json_rejects_missing_required_keys() -> None:
    payload = _valid_signal_dict()
    del payload["signal_id"]
    with pytest.raises(ValueError, match="missing required signal fields"):
        Signal.from_json(json.dumps(payload))


def test_signal_from_json_rejects_duplicate_keys() -> None:
    raw = (
        '{"symbol":"AAPL","symbol":"MSFT","side":"BUY",'
        f'"asof_ts_us":{ASOF_US},"strategy_id":"s","signal_id":"1",'
        '"target_notional_micros":1000}'
    )
    with pytest.raises(ValueError, match="duplicate JSON key"):
        Signal.from_json(raw)


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_signal_from_json_rejects_non_finite_constants(token: str) -> None:
    raw = (
        '{"symbol":"AAPL","side":"BUY",'
        f'"asof_ts_us":{ASOF_US},"strategy_id":"s","signal_id":"1",'
        f'"target_notional_micros":{token}}}'
    )
    with pytest.raises(ValueError, match="non-finite JSON constant"):
        Signal.from_json(raw)


@pytest.mark.parametrize("bad_json", ["[]", '"hello"', "42", "null", "{bad"])
def test_signal_from_json_rejects_non_object_or_malformed(bad_json: str) -> None:
    with pytest.raises(ValueError):
        Signal.from_json(bad_json)


def test_signal_from_json_rejects_bad_utf8_and_non_str_bytes() -> None:
    with pytest.raises(ValueError, match="UTF-8"):
        Signal.from_json(b"\xff\xfe")
    with pytest.raises(TypeError):
        Signal.from_json(123)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("target_notional_micros", 1000.0),
        ("target_notional_micros", 1000.5),
        ("target_notional_micros", True),
        ("target_notional_micros", False),
        ("asof_ts_us", float(ASOF_US)),
        ("asof_ts_us", True),
        ("asof_ts_us", datetime(2026, 1, 1, 12, 0)),
        ("asof_ts_us", datetime(2026, 1, 1, 12, 0, tzinfo=UTC)),
        ("asof_ts_us", "2026-01-01T12:00:00Z"),
        ("confidence_bps", 5000.0),
        ("confidence_bps", True),
        ("horizon_bars", 5.0),
        ("horizon_bars", True),
        ("stop_loss_bps", 250.0),
        ("stop_loss_bps", False),
    ],
)
def test_signal_rejects_float_bool_and_datetime_in_int_fields(
    field: str, bad_value: object
) -> None:
    payload = _valid_signal_dict(**{field: bad_value})
    with pytest.raises(TypeError):
        Signal.from_dict(payload)


def test_signal_rejects_float_and_bool_in_json_numeric_fields() -> None:
    for field in (
        "target_notional_micros",
        "asof_ts_us",
        "confidence_bps",
        "horizon_bars",
        "stop_loss_bps",
    ):
        with pytest.raises(TypeError):
            Signal.from_json(json.dumps(_valid_signal_dict(**{field: 1.5})))
        with pytest.raises(TypeError):
            Signal.from_json(json.dumps(_valid_signal_dict(**{field: True})))


def test_signal_rejects_float_and_bool_in_quantity_and_weight() -> None:
    base = {
        "symbol": "AAPL",
        "side": "BUY",
        "asof_ts_us": ASOF_US,
        "strategy_id": "s",
        "signal_id": "1",
    }
    for field in ("quantity_micros", "target_weight_bps"):
        for bad in (10.0, True, False):
            with pytest.raises(TypeError):
                Signal.from_dict({**base, field: bad})


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("symbol", ""),
        ("symbol", "   "),
        ("symbol", " AAPL"),
        ("symbol", "AAPL "),
        ("symbol", "AA PL"),
        ("symbol", "AAPL\x00"),
        ("strategy_id", ""),
        ("strategy_id", "   "),
        ("strategy_id", " strat"),
        ("signal_id", ""),
        ("signal_id", "\t\n"),
        ("rationale", ""),
        ("rationale", "   "),
        ("rationale", "line1\nline2"),
        ("side", "buy"),
        ("side", "SHORT"),
        ("asof_ts_us", 0),
        ("asof_ts_us", -1),
        ("target_notional_micros", 0),
        ("target_notional_micros", -100),
        ("target_notional_micros", MAX_INT64 + 1),
        ("confidence_bps", -1),
        ("confidence_bps", BPS_SCALE + 1),
        ("horizon_bars", 0),
        ("stop_loss_bps", 0),
        ("stop_loss_bps", BPS_SCALE),
    ],
)
def test_signal_rejects_out_of_range_and_whitespace_values(
    field: str, bad_value: object
) -> None:
    with pytest.raises(ValueError):
        Signal.from_dict(_valid_signal_dict(**{field: bad_value}))


def test_signal_sizing_mutual_exclusivity_and_side_rules() -> None:
    # BUY with no sizing field
    with pytest.raises(ValueError, match="exactly one"):
        Signal(
            symbol="AAPL",
            side=SignalSide.BUY,
            asof_ts_us=ASOF_US,
            strategy_id="s",
            signal_id="1",
        )
    # BUY with two sizing fields
    with pytest.raises(ValueError, match="exactly one"):
        Signal(
            symbol="AAPL",
            side=SignalSide.BUY,
            asof_ts_us=ASOF_US,
            strategy_id="s",
            signal_id="1",
            target_notional_micros=1_000_000,
            quantity_micros=1_000_000,
        )
    # HOLD with sizing field
    with pytest.raises(ValueError, match="HOLD signal must not specify sizing"):
        Signal(
            symbol="AAPL",
            side=SignalSide.HOLD,
            asof_ts_us=ASOF_US,
            strategy_id="s",
            signal_id="1",
            target_notional_micros=1_000_000,
        )
    # SELL with horizon_bars or stop_loss_bps
    with pytest.raises(ValueError, match="only BUY"):
        Signal(
            symbol="AAPL",
            side=SignalSide.SELL,
            asof_ts_us=ASOF_US,
            strategy_id="s",
            signal_id="1",
            target_notional_micros=1_000_000,
            horizon_bars=5,
        )
    with pytest.raises(ValueError, match="only BUY"):
        Signal(
            symbol="AAPL",
            side=SignalSide.SELL,
            asof_ts_us=ASOF_US,
            strategy_id="s",
            signal_id="1",
            target_notional_micros=1_000_000,
            stop_loss_bps=500,
        )


def test_signal_canonical_and_client_order_id_determinism() -> None:
    s1 = Signal.from_dict(_valid_signal_dict(symbol="aapl"))
    s2 = Signal.from_dict(_valid_signal_dict(symbol="AAPL"))
    assert s1 == s2
    assert canonical_json_bytes(s1.to_canonical()) == canonical_json_bytes(
        s2.to_canonical()
    )

    coid1 = derive_client_order_id(s1)
    coid2 = derive_client_order_id(s2)
    assert coid1 == coid2
    assert len(coid1) == 64
    assert all(ch in "0123456789abcdef" for ch in coid1)

    # Different identity fields produce different client_order_id
    for change in (
        {"symbol": "MSFT"},
        {"side": "SELL"},
        {"asof_ts_us": ASOF_US + 1},
        {"strategy_id": "momentum-v2"},
        {"signal_id": "sig-002"},
    ):
        other = Signal.from_dict(_valid_signal_dict(**change))
        assert derive_client_order_id(other) != coid1


def test_quote_snapshot_validation_and_from_datetime() -> None:
    utc_dt = datetime(2026, 6, 15, 14, 30, 0, tzinfo=UTC)
    q = QuoteSnapshot.from_datetime(
        symbol="msft",
        price_micros=420_000_000,
        quote_ts_utc=utc_dt,
        source="yahoo_chart_v8",
    )
    assert q.symbol == "MSFT"
    assert q.is_valid_price is True
    assert q.quote_ts_us == int(utc_dt.timestamp()) * MICRO

    # Naive datetime rejected fail-closed
    with pytest.raises(ValueError, match="UTC-aware"):
        QuoteSnapshot.from_datetime(
            symbol="MSFT",
            price_micros=420_000_000,
            quote_ts_utc=datetime(2026, 6, 15, 14, 30, 0),
        )

    # Non-UTC offset datetime rejected fail-closed
    est = timezone(timedelta(hours=-5))
    with pytest.raises(ValueError, match="UTC offset zero"):
        QuoteSnapshot.from_datetime(
            symbol="MSFT",
            price_micros=420_000_000,
            quote_ts_utc=datetime(2026, 6, 15, 9, 30, 0, tzinfo=est),
        )

    # Float and bool rejected
    with pytest.raises(TypeError):
        QuoteSnapshot(symbol="MSFT", price_micros=420.0, quote_ts_us=ASOF_US)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        QuoteSnapshot(symbol="MSFT", price_micros=True, quote_ts_us=ASOF_US)
    with pytest.raises(TypeError):
        QuoteSnapshot(symbol="MSFT", price_micros=420_000_000, quote_ts_us=True)

    # Non-positive price is representable with is_valid_price == False
    zero_q = QuoteSnapshot(symbol="MSFT", price_micros=0, quote_ts_us=ASOF_US)
    assert zero_q.is_valid_price is False


def test_portfolio_risk_state_immutability_and_gross_exposure() -> None:
    mutable_positions = {"aapl": 10_000_000_000, "MSFT": -5_000_000_000}
    state = PortfolioRiskState(
        equity_micros=100_000_000_000,
        peak_equity_micros=105_000_000_000,
        day_start_equity_micros=101_000_000_000,
        positions_notional_micros=mutable_positions,
    )
    mutable_positions["NVDA"] = 99_000_000_000
    assert state.position_notional_micros("AAPL") == 10_000_000_000
    assert state.position_notional_micros("MSFT") == -5_000_000_000
    assert state.position_notional_micros("NVDA") == 0
    assert state.gross_exposure_micros == 15_000_000_000

    with pytest.raises(TypeError):
        state.positions_notional_micros["NVDA"] = 1  # type: ignore[index]

    # Duplicate normalized symbols rejected
    with pytest.raises(ValueError, match="duplicate normalized symbol"):
        PortfolioRiskState(
            equity_micros=100_000_000_000,
            peak_equity_micros=100_000_000_000,
            day_start_equity_micros=100_000_000_000,
            positions_notional_micros={"aapl": 1, "AAPL": 2},
        )

    # Float / bool rejected
    with pytest.raises(TypeError):
        PortfolioRiskState(
            equity_micros=100.0,  # type: ignore[arg-type]
            peak_equity_micros=100,
            day_start_equity_micros=100,
        )
    with pytest.raises(TypeError):
        PortfolioRiskState(
            equity_micros=True,
            peak_equity_micros=100,
            day_start_equity_micros=100,
        )


def test_risk_verdict_invariants_and_canonical_hash() -> None:
    approved = RiskVerdict(
        status=RiskStatus.APPROVED,
        reasons=(),
        client_order_id="a" * 64,
        approved_quantity_micros=10 * MICRO,
        approved_notional_micros=1_000_000_000,
        asof_ts_us=ASOF_US,
    )
    assert approved.approved is True
    assert approved.to_canonical()["approved"] is True
    assert len(approved.canonical_hash()) == 64

    # APPROVED with reasons fails
    with pytest.raises(ValueError, match="empty reasons"):
        RiskVerdict(
            status=RiskStatus.APPROVED,
            reasons=(RiskRejectionReason.STALE_QUOTE,),
            client_order_id="a" * 64,
            approved_quantity_micros=0,
            approved_notional_micros=0,
            asof_ts_us=ASOF_US,
        )

    # REJECTED without reasons fails
    with pytest.raises(ValueError, match="at least one reason"):
        RiskVerdict(
            status=RiskStatus.REJECTED,
            reasons=(),
            client_order_id="a" * 64,
            approved_quantity_micros=0,
            approved_notional_micros=0,
            asof_ts_us=ASOF_US,
        )

    # REJECTED with non-zero qty/notional fails
    with pytest.raises(ValueError, match="zero approved"):
        RiskVerdict(
            status=RiskStatus.REJECTED,
            reasons=(RiskRejectionReason.MAX_POSITION_SIZE,),
            client_order_id="a" * 64,
            approved_quantity_micros=1,
            approved_notional_micros=0,
            asof_ts_us=ASOF_US,
        )

    # HALTED without HALTED_DRAWDOWN fails
    with pytest.raises(ValueError, match="HALTED_DRAWDOWN"):
        RiskVerdict(
            status=RiskStatus.HALTED,
            reasons=(RiskRejectionReason.DAILY_LOSS_LIMIT,),
            client_order_id="a" * 64,
            approved_quantity_micros=0,
            approved_notional_micros=0,
            asof_ts_us=ASOF_US,
        )


def test_risk_config_defaults_and_validation() -> None:
    cfg = RiskConfig()
    assert cfg.max_position_bps == 1_000
    assert cfg.max_gross_exposure_bps == 10_000
    assert cfg.daily_loss_limit_bps == 200
    assert cfg.halt_drawdown_bps == 1_000
    assert cfg.max_quote_age_s == 60
    assert cfg.enforce_quote_freshness is True
    assert cfg.max_quote_age_us == 60 * MICRO
    assert len(cfg.canonical_hash()) == 64

    with pytest.raises(TypeError):
        RiskConfig(max_position_bps=1000.0)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        RiskConfig(max_position_bps=True)
    with pytest.raises(TypeError):
        RiskConfig(enforce_quote_freshness=1)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        RiskConfig(max_position_bps=2_000, max_gross_exposure_bps=1_000)
    with pytest.raises(ValueError):
        RiskConfig(max_quote_age_s=-1)
    with pytest.raises(ValueError):
        RiskConfig(daily_loss_limit_bps=0)
    with pytest.raises(ValueError):
        RiskConfig(halt_drawdown_bps=BPS_SCALE + 1)
