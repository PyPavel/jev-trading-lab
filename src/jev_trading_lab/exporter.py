"""Phase-1 Prometheus exporter.

Prometheus names are ``trader_`` plus the dictionary name. Money stays integer
micros until ``money_usd`` at this boundary. ``trial_registry_rows_total`` is a
SELECT only.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
)

from jev_trading_lab.metrics import money_usd
from jev_trading_lab.mlflow_params import MlflowParams

QUOTE_AGE_BUCKETS = (1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
VENUES = frozenset({"stocks", "kalshi"})
BUDGETS = frozenset({"research", "live"})
COLLECTOR_REASONS = frozenset(
    {"timeout", "http_4xx", "http_5xx", "rate_limited", "parse"}
)
MLFLOW_LLM_COST_NAME = "llm_cost_total_usd"
P1_METRIC_NAMES = frozenset(
    {
        "halt_state",
        "heartbeat_timestamp_seconds",
        "quote_age_seconds",
        "collector_errors_total",
        "collector_last_success_timestamp_seconds",
        "llm_cost_usd_total",
        "trial_registry_rows",
    }
)
_TRIAL_ROWS_SQL = "SELECT count(*)::bigint FROM public.trial_registry"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 9108


class MetricsExporter:
    """The seven phase-1 runtime metrics and their text exposition."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.halt_state = Gauge(
            "trader_halt_state",
            "1 if HALT is active else 0",
            registry=self.registry,
        )
        self.heartbeat_timestamp_seconds = Gauge(
            "trader_heartbeat_timestamp_seconds",
            "Unix time of the last successful loop",
            registry=self.registry,
        )
        self.quote_age_seconds = Histogram(
            "trader_quote_age_seconds",
            "Quote age in seconds",
            ["venue"],
            buckets=QUOTE_AGE_BUCKETS,
            registry=self.registry,
        )
        self.collector_errors_total = Counter(
            "trader_collector_errors_total",
            "Collector failures",
            ["venue", "reason"],
            registry=self.registry,
        )
        self.collector_last_success_timestamp_seconds = Gauge(
            "trader_collector_last_success_timestamp_seconds",
            "Unix time of the last successful collector pass",
            ["venue"],
            registry=self.registry,
        )
        self.llm_cost_usd_total = Counter(
            "trader_llm_cost_usd_total",
            "LLM spend in USD",
            ["model", "budget"],
            registry=self.registry,
        )
        self._trial_registry_rows_seen = 0
        self.trial_registry_rows = Gauge(
            "trader_trial_registry_rows",
            "trial_registry row count",
            registry=self.registry,
        )

    def set_halt(self, active: bool) -> None:
        if type(active) is not bool:
            raise ValueError("halt state must be a bool")
        self.halt_state.set(1 if active else 0)

    def set_heartbeat(self, unix_seconds: int) -> None:
        if type(unix_seconds) is not int:
            raise ValueError("heartbeat must be integer unix seconds")
        self.heartbeat_timestamp_seconds.set(unix_seconds)

    def observe_quote_age(self, venue: str, age_seconds: float) -> None:
        _venue(venue)
        if isinstance(age_seconds, bool) or not isinstance(age_seconds, (int, float)):
            raise ValueError("quote age must be a finite number of seconds")
        if not math.isfinite(age_seconds) or age_seconds < 0:
            raise ValueError("quote age must be a finite number of seconds >= 0")
        self.quote_age_seconds.labels(venue=venue).observe(age_seconds)

    def add_collector_error(self, venue: str, reason: str) -> None:
        _venue(venue)
        if reason not in COLLECTOR_REASONS:
            raise ValueError("collector error reason is not in the dictionary")
        self.collector_errors_total.labels(venue=venue, reason=reason).inc()

    def set_collector_success(self, venue: str, unix_seconds: int) -> None:
        _venue(venue)
        if type(unix_seconds) is not int:
            raise ValueError("collector success time must be integer unix seconds")
        self.collector_last_success_timestamp_seconds.labels(venue=venue).set(
            unix_seconds
        )

    def add_llm_cost_micros(self, model: str, budget: str, micros: int) -> float:
        if type(model) is not str or model == "":
            raise ValueError("model must be a non-empty string")
        if budget not in BUDGETS:
            raise ValueError("budget must be research or live")
        usd = money_usd(micros)
        self.llm_cost_usd_total.labels(model=model, budget=budget).inc(usd)
        return usd

    def refresh_trial_registry_rows(self, query: Callable[[str], str]) -> int:
        """Read the row count with SELECT only and set the gauge."""
        if not callable(query):
            raise ValueError("query must be callable")
        raw = query(_TRIAL_ROWS_SQL)
        if type(raw) is not str or not raw.strip().isdigit():
            raise ValueError("trial registry count must be a decimal integer")
        count = int(raw.strip())
        if count < self._trial_registry_rows_seen:
            count = self._trial_registry_rows_seen
        else:
            self._trial_registry_rows_seen = count
        self.trial_registry_rows.set(count)
        return count

    def render(self) -> str:
        return generate_latest(self.registry).decode()


def log_shared_metrics(
    params: MlflowParams,
    *,
    llm_cost_micros: int,
    tracking_uri: str,
) -> str:
    """Log the shared money metric on the MLflow tracking path. Returns the run id."""
    if not tracking_uri.startswith("file:"):
        raise ValueError("tracking URI must be a local file store")
    usd = money_usd(llm_cost_micros)
    os.environ["MLFLOW_ALLOW_FILE_STORE"] = "true"
    os.environ["MLFLOW_DISABLE_AGENT_HINT"] = "1"
    import mlflow

    mlflow.set_tracking_uri(tracking_uri)
    experiment = mlflow.set_experiment("jev-trading-lab")
    with mlflow.start_run(experiment_id=experiment.experiment_id) as active:
        mlflow.log_params(params.to_mlflow_params())
        mlflow.log_metric(MLFLOW_LLM_COST_NAME, usd)
        run_id = active.info.run_id
    if type(run_id) is not str or run_id == "":
        raise ValueError("mlflow did not assign a run id")
    return run_id


def serve(
    exporter: MetricsExporter, host: str | None = None, port: int | None = None
) -> None:
    """Serve ``/metrics`` on 127.0.0.1:9108 unless the environment overrides it."""
    if host is None:
        bound_host = os.environ.get("TRADER_METRICS_HOST", _DEFAULT_HOST)
    else:
        bound_host = host
    if port is None:
        raw_port = os.environ.get("TRADER_METRICS_PORT", str(_DEFAULT_PORT))
        if not raw_port.isdigit():
            raise ValueError("TRADER_METRICS_PORT must be an integer")
        bound_port = int(raw_port)
    else:
        if type(port) is not int:
            raise ValueError("port must be an integer")
        bound_port = port
    start_http_server(bound_port, addr=bound_host, registry=exporter.registry)


def _venue(venue: str) -> None:
    if venue not in VENUES:
        raise ValueError("venue must be stocks or kalshi")
