from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from jev_trading_lab.core.time import datetime_to_utc_us
from jev_trading_lab.exporter import MetricsExporter
from jev_trading_lab.llm import (
    BudgetAlertEvent,
    BudgetConfig,
    BudgetExceededError,
    InvalidSignalJsonError,
    LLMBudgetEnforcer,
    LLMRateLimitError,
    LLMRequest,
    LLMSignalClient,
    LLMTimeoutError,
    LLMTransportError,
    OfflineMockTransport,
    OutOfMandateError,
    ReplayCache,
    RetryPolicy,
    SignalMandate,
    TransportResponse,
    normalize_rationale,
    parse_signal_json,
)
from jev_trading_lab.risk.contracts import MICRO, Signal, SignalSide

ROOT = Path(__file__).resolve().parents[2]
LLM_DIR = ROOT / "src/jev_trading_lab/llm"

JUNE_1_US = datetime_to_utc_us(datetime(2026, 6, 1, 14, 30, 0, tzinfo=UTC))


def _signal_dict(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "symbol": "AAPL",
        "side": "BUY",
        "asof_ts_us": JUNE_1_US,
        "strategy_id": "llm-swing-v1",
        "signal_id": "sig-001",
        "target_notional_micros": 5_000 * MICRO,
        "confidence_bps": 7_500,
        "horizon_bars": 5,
        "stop_loss_bps": 300,
        "rationale": "Strong momentum breakout above 50d average.",
    }
    payload.update(overrides)
    return payload


def _request(**overrides: object) -> LLMRequest:
    kwargs: dict[str, object] = {
        "model": "mock-llm",
        "model_version": "2026-12-01",
        "prompt": "Analyze daily OHLCV bars and emit strict JSON signal.",
        "input_payload": {"symbol": "AAPL", "close_micros": 210 * MICRO},
        "asof_ts_us": JUNE_1_US,
        "schema_version": "signal.v1",
        "budget": "research",
        "estimated_cost_micros": 100_000,
    }
    kwargs.update(overrides)
    return LLMRequest(**kwargs)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Rationale normalization & strict JSON parsing
# ---------------------------------------------------------------------------


def test_normalize_rationale_strips_multiline_tabs_and_collapses_spaces() -> None:
    raw = "  \n\tLine 1:\r\n   strong earnings   beat\t\tand\n\nguidance raise.\t \r\n"
    normalized = normalize_rationale(raw)
    assert normalized == "Line 1: strong earnings beat and guidance raise."
    assert "\n" not in normalized
    assert "\r" not in normalized
    assert "\t" not in normalized
    assert normalized == normalized.strip()


def test_parse_signal_json_normalizes_multiline_rationale_into_valid_signal() -> None:
    raw = json.dumps(
        _signal_dict(
            symbol="aapl",
            rationale="\n  First line.\r\n\tSecond   line.\n  ",
        )
    )
    signal = parse_signal_json(raw)
    assert isinstance(signal, Signal)
    assert signal.symbol == "AAPL"
    assert signal.side is SignalSide.BUY
    assert signal.rationale == "First line. Second line."
    assert signal.target_notional_micros == 5_000 * MICRO


@pytest.mark.parametrize(
    "bad_raw",
    [
        "{not valid json",
        "",
        "[]",
        '"hello"',
        "123",
        "null",
        b"\xff\xfe",
        # Duplicate JSON key
        (
            '{"symbol":"AAPL","symbol":"MSFT","side":"BUY",'
            f'"asof_ts_us":{JUNE_1_US},"strategy_id":"s","signal_id":"1",'
            '"target_notional_micros":1000}'
        ),
        # Non-finite JSON constants
        (
            '{"symbol":"AAPL","side":"BUY",'
            f'"asof_ts_us":{JUNE_1_US},"strategy_id":"s","signal_id":"1",'
            '"target_notional_micros":NaN}'
        ),
        (
            '{"symbol":"AAPL","side":"BUY",'
            f'"asof_ts_us":{JUNE_1_US},"strategy_id":"s","signal_id":"1",'
            '"target_notional_micros":Infinity}'
        ),
        # Extra / unknown key
        json.dumps(_signal_dict(order_type="MARKET")),
        # Missing required key
        json.dumps({k: v for k, v in _signal_dict().items() if k != "signal_id"}),
        # Float in integer micros field
        json.dumps(_signal_dict(target_notional_micros=5000.5)),
        json.dumps(_signal_dict(asof_ts_us=float(JUNE_1_US))),
        json.dumps(_signal_dict(confidence_bps=7500.0)),
        # Bool in integer field
        json.dumps(_signal_dict(target_notional_micros=True)),
        json.dumps(_signal_dict(horizon_bars=False)),
        # Wrong type for string field
        json.dumps(_signal_dict(symbol=123)),
        json.dumps(_signal_dict(rationale=["not", "a", "str"])),
    ],
)
def test_parse_signal_json_rejects_malformed_and_schema_violations(
    bad_raw: str | bytes,
) -> None:
    with pytest.raises(InvalidSignalJsonError):
        parse_signal_json(bad_raw)


@pytest.mark.parametrize(
    "out_of_mandate_payload",
    [
        # Invalid side value
        _signal_dict(side="SHORT"),
        # Non-positive sizing
        _signal_dict(target_notional_micros=0),
        _signal_dict(target_notional_micros=-500),
        # Ambiguous sizing (two sizing fields)
        _signal_dict(quantity_micros=10 * MICRO),
        # HOLD with sizing field
        {
            "symbol": "AAPL",
            "side": "HOLD",
            "asof_ts_us": JUNE_1_US,
            "strategy_id": "s",
            "signal_id": "1",
            "target_notional_micros": 1_000_000,
        },
        # SELL with stop_loss_bps
        _signal_dict(side="SELL", horizon_bars=None, stop_loss_bps=300),
        # Out of range confidence_bps
        _signal_dict(confidence_bps=10_001),
        _signal_dict(confidence_bps=-1),
        # Whitespace-only rationale after normalization
        _signal_dict(rationale="  \n\t\r  "),
        # Disallowed control character in rationale
        _signal_dict(rationale="ok\x07bell"),
        # Rationale exceeding MAX_RATIONALE_LENGTH
        _signal_dict(rationale="x" * 2_001),
    ],
)
def test_parse_signal_json_classifies_contract_violations_as_out_of_mandate(
    out_of_mandate_payload: dict[str, object],
) -> None:
    with pytest.raises(OutOfMandateError):
        parse_signal_json(json.dumps(out_of_mandate_payload))


def test_parse_signal_json_enforces_explicit_signal_mandate() -> None:
    mandate = SignalMandate(
        allowed_symbols=frozenset({"AAPL", "MSFT"}),
        allowed_sides=frozenset({SignalSide.BUY, SignalSide.HOLD}),
        max_target_notional_micros=10_000 * MICRO,
        max_target_weight_bps=1_000,
        min_confidence_bps=6_000,
        expected_strategy_id="llm-swing-v1",
    )
    ok_signal = parse_signal_json(json.dumps(_signal_dict()), mandate=mandate)
    assert ok_signal.symbol == "AAPL"

    for violation in (
        _signal_dict(symbol="TSLA"),
        _signal_dict(side="SELL", horizon_bars=None, stop_loss_bps=None),
        _signal_dict(target_notional_micros=10_000 * MICRO + 1),
        _signal_dict(target_notional_micros=None, target_weight_bps=1_001),
        _signal_dict(confidence_bps=5_999),
        _signal_dict(strategy_id="other-strat"),
    ):
        with pytest.raises(OutOfMandateError):
            parse_signal_json(json.dumps(violation), mandate=mandate)


# ---------------------------------------------------------------------------
# Default OfflineMockTransport & client outcomes + metrics
# ---------------------------------------------------------------------------


def test_default_client_uses_offline_mock_transport_and_emits_valid_signal() -> None:
    exporter = MetricsExporter()
    client = LLMSignalClient(exporter=exporter)
    assert isinstance(client.transport, OfflineMockTransport)

    result = client.generate_signal(_request())
    assert result.ok is True
    assert result.outcome == "ok"
    assert result.signal is not None
    assert result.signal.side is SignalSide.HOLD
    assert result.signal.symbol == "AAPL"
    assert result.cache_hit is False
    assert result.attempts == 1
    assert result.cost_micros == 0
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total",
            {"model": "mock-llm", "outcome": "ok"},
        )
        == 1.0
    )


def test_client_fail_closed_records_invalid_json_and_out_of_mandate_metrics() -> None:
    exporter = MetricsExporter()
    transport = OfflineMockTransport(
        responses=[
            TransportResponse(
                raw_output="{broken json",
                cost_micros=150_000,
                latency_seconds=0.4,
            ),
            TransportResponse(
                raw_output=json.dumps(_signal_dict(symbol="TSLA")),
                cost_micros=200_000,
                latency_seconds=0.6,
            ),
        ]
    )
    budget = LLMBudgetEnforcer()
    client = LLMSignalClient(
        transport=transport,
        budget_enforcer=budget,
        exporter=exporter,
        mandate=SignalMandate(allowed_symbols=frozenset({"AAPL"})),
    )

    res_bad = client.generate_signal(_request(budget="research"))
    assert res_bad.ok is False
    assert res_bad.outcome == "invalid_json"
    assert res_bad.signal is None
    assert res_bad.cost_micros == 150_000
    assert client.cache.size == 0  # invalid outputs never populate cache

    res_oom = client.generate_signal(_request(budget="live"))
    assert res_oom.ok is False
    assert res_oom.outcome == "out_of_mandate"
    assert res_oom.signal is None
    assert res_oom.cost_micros == 200_000
    assert client.cache.size == 0

    # Both calls billed spend to their respective buckets
    assert budget.spent_micros(ts_us=JUNE_1_US, budget="research") == 150_000
    assert budget.spent_micros(ts_us=JUNE_1_US, budget="live") == 200_000
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total",
            {"model": "mock-llm", "outcome": "invalid_json"},
        )
        == 1.0
    )
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total",
            {"model": "mock-llm", "outcome": "out_of_mandate"},
        )
        == 1.0
    )
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_latency_seconds_count",
            {"model": "mock-llm"},
        )
        == 2.0
    )
    assert exporter.registry.get_sample_value(
        "trader_llm_cost_usd_total",
        {"model": "mock-llm", "budget": "research"},
    ) == pytest.approx(0.15)
    assert exporter.registry.get_sample_value(
        "trader_llm_cost_usd_total",
        {"model": "mock-llm", "budget": "live"},
    ) == pytest.approx(0.20)


# ---------------------------------------------------------------------------
# 429 & timeout retry with fake sleep (zero real sleeping)
# ---------------------------------------------------------------------------


def test_retry_backoff_on_429_and_timeout_succeeds_with_fake_sleep() -> None:
    sleeps: list[float] = []
    exporter = MetricsExporter()
    raw_ok = json.dumps(_signal_dict(rationale="Line A\n\tLine B"))
    transport = OfflineMockTransport(
        responses=[
            LLMRateLimitError("429 too many requests", latency_seconds=0.1),
            LLMTimeoutError("gateway timeout", latency_seconds=0.2),
            TransportResponse(
                raw_output=raw_ok,
                cost_micros=500_000,
                latency_seconds=0.35,
            ),
        ]
    )
    client = LLMSignalClient(
        transport=transport,
        exporter=exporter,
        retry_policy=RetryPolicy(
            max_retries=3,
            initial_backoff_seconds=1.0,
            backoff_multiplier=2.0,
            max_backoff_seconds=10.0,
        ),
        sleep_fn=sleeps.append,
    )

    result = client.generate_signal(_request())
    assert result.ok is True
    assert result.outcome == "ok"
    assert result.attempts == 3
    assert result.signal is not None
    assert result.signal.rationale == "Line A Line B"
    assert sleeps == [1.0, 2.0]
    assert transport.call_count == 3
    assert result.latency_seconds == pytest.approx(0.65)
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total",
            {"model": "mock-llm", "outcome": "ok"},
        )
        == 1.0
    )


def test_retry_exhaustion_on_429_and_timeout_and_retry_after() -> None:
    sleeps_429: list[float] = []
    exporter = MetricsExporter()
    transport_429 = OfflineMockTransport(
        responses=[
            LLMRateLimitError("429", retry_after_seconds=3.0, latency_seconds=0.05),
            LLMRateLimitError("429", latency_seconds=0.05),
            LLMRateLimitError("429", latency_seconds=0.05),
        ]
    )
    client_429 = LLMSignalClient(
        transport=transport_429,
        exporter=exporter,
        retry_policy=RetryPolicy(
            max_retries=2,
            initial_backoff_seconds=1.0,
            backoff_multiplier=2.0,
            max_backoff_seconds=5.0,
        ),
        sleep_fn=sleeps_429.append,
    )
    res_429 = client_429.generate_signal(_request())
    assert res_429.ok is False
    assert res_429.outcome == "rate_limited"
    assert res_429.signal is None
    assert res_429.attempts == 3
    assert sleeps_429 == [3.0, 2.0]
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total",
            {"model": "mock-llm", "outcome": "rate_limited"},
        )
        == 1.0
    )

    sleeps_to: list[float] = []
    transport_to = OfflineMockTransport(
        responses=[
            LLMTimeoutError("timeout 1"),
            LLMTimeoutError("timeout 2"),
            LLMTimeoutError("timeout 3"),
        ]
    )
    client_to = LLMSignalClient(
        transport=transport_to,
        exporter=exporter,
        retry_policy=RetryPolicy(max_retries=2, initial_backoff_seconds=0.5),
        sleep_fn=sleeps_to.append,
    )
    res_to = client_to.generate_signal(_request())
    assert res_to.ok is False
    assert res_to.outcome == "error"
    assert res_to.signal is None
    assert res_to.attempts == 3
    assert sleeps_to == [0.5, 1.0]
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total",
            {"model": "mock-llm", "outcome": "error"},
        )
        == 1.0
    )

    # Non-retryable transport error fails immediately without sleeping
    sleeps_err: list[float] = []
    client_err = LLMSignalClient(
        transport=OfflineMockTransport(responses=[LLMTransportError("500 internal")]),
        retry_policy=RetryPolicy(max_retries=3),
        sleep_fn=sleeps_err.append,
    )
    res_err = client_err.generate_signal(_request())
    assert res_err.outcome == "error"
    assert res_err.attempts == 1
    assert sleeps_err == []


# ---------------------------------------------------------------------------
# Replay cache integration & bypass_cache=True (G6 stability reruns)
# ---------------------------------------------------------------------------


def test_cache_hit_skips_transport_and_cost_while_bypass_forces_fresh_call(
    tmp_path: Path,
) -> None:
    exporter = MetricsExporter()
    budget = LLMBudgetEnforcer()
    cache = ReplayCache(cache_dir=tmp_path / "cache")

    raw_first = json.dumps(_signal_dict(signal_id="sig-first", rationale="First\nrun"))
    raw_second = json.dumps(
        _signal_dict(signal_id="sig-second", rationale="Second\trun")
    )
    transport = OfflineMockTransport(
        responses=[
            TransportResponse(
                raw_output=raw_first, cost_micros=1_000_000, latency_seconds=0.5
            ),
            TransportResponse(
                raw_output=raw_second, cost_micros=1_000_000, latency_seconds=0.7
            ),
        ]
    )
    client = LLMSignalClient(
        transport=transport,
        cache=cache,
        budget_enforcer=budget,
        exporter=exporter,
    )
    req = _request(budget="research")

    # 1. Cache miss -> invokes transport, bills $1.00, populates cache
    r1 = client.generate_signal(req)
    assert r1.ok is True
    assert r1.cache_hit is False
    assert r1.cost_micros == 1_000_000
    assert transport.call_count == 1
    assert budget.spent_micros(ts_us=JUNE_1_US) == 1_000_000

    # 2. Cache hit -> skips transport, byte-identical raw_output, $0 billed
    r2 = client.generate_signal(req)
    assert r2.ok is True
    assert r2.cache_hit is True
    assert r2.attempts == 0
    assert r2.cost_micros == 0
    assert r2.raw_output == raw_first
    assert r2.signal == r1.signal
    assert transport.call_count == 1
    assert budget.spent_micros(ts_us=JUNE_1_US) == 1_000_000
    assert exporter.registry.get_sample_value(
        "trader_llm_cost_usd_total", {"model": "mock-llm", "budget": "research"}
    ) == pytest.approx(1.0)
    assert (
        exporter.registry.get_sample_value(
            "trader_llm_calls_total", {"model": "mock-llm", "outcome": "ok"}
        )
        == 1.0
    )

    # 3. bypass_cache=True -> forces fresh transport call (G6 stability rerun)
    r3 = client.generate_signal(req, bypass_cache=True)
    assert r3.ok is True
    assert r3.cache_hit is False
    assert r3.attempts == 1
    assert r3.cost_micros == 1_000_000
    assert r3.raw_output == raw_second
    assert r3.signal is not None
    assert r3.signal.signal_id == "sig-second"
    assert transport.call_count == 2
    assert budget.spent_micros(ts_us=JUNE_1_US) == 2_000_000

    # 4. Subsequent normal read still replays original cached response cleanly
    r4 = client.generate_signal(req, bypass_cache=False)
    assert r4.cache_hit is True
    assert r4.raw_output == raw_first
    assert transport.call_count == 2


# ---------------------------------------------------------------------------
# Budget cap integration (80% alert + 100% pre-call hard stop)
# ---------------------------------------------------------------------------


def test_client_enforces_shared_budget_alert_and_pre_call_hard_stop() -> None:
    alerts: list[BudgetAlertEvent] = []
    budget = LLMBudgetEnforcer(
        BudgetConfig(monthly_cap_micros=100 * MICRO, alert_threshold_pct=80),
        alert_callback=alerts.append,
    )
    transport = OfflineMockTransport(
        responses=[
            TransportResponse(
                raw_output=json.dumps(_signal_dict(signal_id="s1")),
                cost_micros=50 * MICRO,
                latency_seconds=0.2,
            ),
            TransportResponse(
                raw_output=json.dumps(_signal_dict(signal_id="s2")),
                cost_micros=35 * MICRO,
                latency_seconds=0.2,
            ),
            TransportResponse(
                raw_output=json.dumps(_signal_dict(signal_id="s3")),
                cost_micros=15 * MICRO,
                latency_seconds=0.2,
            ),
        ]
    )
    client = LLMSignalClient(transport=transport, budget_enforcer=budget)

    # $50 research -> below 80%
    r1 = client.generate_signal(
        _request(
            input_payload={"k": 1},
            budget="research",
            estimated_cost_micros=50 * MICRO,
        )
    )
    assert r1.ok is True
    assert alerts == []

    # +$35 live -> combined $85 (>= 80% alert fires)
    r2 = client.generate_signal(
        _request(
            input_payload={"k": 2},
            budget="live",
            estimated_cost_micros=35 * MICRO,
        )
    )
    assert r2.ok is True
    assert len(alerts) == 1
    assert alerts[0].spent_micros == 85 * MICRO

    # Estimated $16 would breach $100 cap -> raises BEFORE transport is called
    with pytest.raises(BudgetExceededError):
        client.generate_signal(
            _request(
                input_payload={"k": 3},
                budget="research",
                estimated_cost_micros=16 * MICRO,
            )
        )
    assert transport.call_count == 2  # NOT called!

    # Estimated $15 hits exact $100 cap -> succeeds
    r3 = client.generate_signal(
        _request(
            input_payload={"k": 3},
            budget="research",
            estimated_cost_micros=15 * MICRO,
        )
    )
    assert r3.ok is True
    assert transport.call_count == 3
    assert budget.is_cap_reached(ts_us=JUNE_1_US) is True

    # Any further uncached call is blocked pre-call even with estimated_cost=0
    with pytest.raises(BudgetExceededError):
        client.generate_signal(
            _request(
                input_payload={"k": 4},
                budget="live",
                estimated_cost_micros=0,
            )
        )
    assert transport.call_count == 3  # STILL not called!

    # Already-cached call still replays at $0 without invoking transport
    replayed = client.generate_signal(
        _request(
            input_payload={"k": 1},
            budget="research",
            estimated_cost_micros=50 * MICRO,
        )
    )
    assert replayed.cache_hit is True
    assert replayed.cost_micros == 0
    assert transport.call_count == 3


def test_llm_request_forbids_float_in_input_payload() -> None:
    with pytest.raises(TypeError, match="canonical JSON"):
        _request(input_payload={"price": 123.45})  # type: ignore[dict-item]


# ---------------------------------------------------------------------------
# Architecture boundary AST tests (ADR-2 & offline-only guarantees)
# ---------------------------------------------------------------------------


def test_llm_package_has_zero_broker_execution_network_or_wall_clock_imports() -> None:
    py_files = sorted(LLM_DIR.rglob("*.py"))
    assert py_files, "expected Python files under src/jev_trading_lab/llm/"

    forbidden_modules = (
        # Broker / execution modules (ADR-2)
        "alpaca",
        "ib_insync",
        "ccxt",
        "py_clob_client",
        "jev_trading_lab.stocks",
        "jev_trading_lab.polymarket",
        "jev_trading_lab.broker",
        "jev_trading_lab.execution",
        # Network / HTTP / provider SDK libraries (offline default)
        "httpx",
        "requests",
        "urllib",
        "urllib3",
        "aiohttp",
        "http",
        "socket",
        "ssl",
        "openai",
        "anthropic",
        # Direct wall-clock / blocking sleep module
        "time",
    )

    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for forbidden in forbidden_modules:
                        assert not (
                            alias.name == forbidden
                            or alias.name.startswith(f"{forbidden}.")
                        ), f"{path.name} imports forbidden module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                for forbidden in forbidden_modules:
                    assert not (
                        module == forbidden or module.startswith(f"{forbidden}.")
                    ), f"{path.name} imports from forbidden module {module!r}"
            elif isinstance(node, ast.Attribute):
                assert node.attr not in {"now", "utcnow"}, (
                    f"{path.name} references wall-clock attribute .{node.attr}"
                )
