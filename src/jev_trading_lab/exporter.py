"""Phase-1 Prometheus exporter.

Prometheus names are ``trader_`` plus the dictionary name. Money stays integer
micros until ``money_usd`` at this boundary. ``trial_registry_rows`` is a
SELECT of the raw row count. ``trial_registry_rows_decrease_total`` increments
by 1, not by the size of the drop, when a later refresh in this process sees
a lower count.
"""

from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Callable, Mapping
from urllib.parse import quote

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily

from jev_trading_lab.metrics import money_usd

QUOTE_AGE_BUCKETS = (1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0)
LLM_LATENCY_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)
VENUES = frozenset({"stocks", "kalshi"})
BUDGETS = frozenset({"research", "live"})
LLM_OUTCOMES = frozenset(
    {"ok", "error", "rate_limited", "invalid_json", "out_of_mandate"}
)
COLLECTOR_REASONS = frozenset(
    {"timeout", "http_4xx", "http_5xx", "rate_limited", "parse"}
)
QUOTE_REJECTION_REASONS = frozenset(
    {
        "stale",
        "future",
        "naive_timestamp",
        "missing_timestamp",
        "invalid_timestamp",
        "outside_session",
        "missing_regular_market_time",
        "missing_fetch_time",
        "sentinel_timestamp",
        "empty_quote",
        "zero_quote",
        "crossed_quote",
    }
)
P1_METRIC_NAMES = frozenset(
    {
        "halt_state",
        "heartbeat_timestamp_seconds",
        "quote_age_seconds",
        "collector_errors_total",
        "collector_last_success_timestamp_seconds",
        "llm_cost_usd_total",
        "trial_registry_rows",
        "trial_registry_rows_decrease_total",
    }
)
_TRIAL_ROWS_SQL = "SELECT count(*)::bigint FROM public.trial_registry"
_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 9108
_DEFAULT_REFRESH_SECONDS = 15
_REFRESH_MIN = 5
_REFRESH_MAX = 300
_REGISTRY_ROLE = "trader_app"
_ROLE_ERROR = "connected role must be trader_app"
_LOG = logging.getLogger(__name__)


class _RegistryRowsCollector:
    """Emit the row gauge only after the latest refresh succeeded."""

    def __init__(self, exporter: MetricsExporter) -> None:
        self._exporter = exporter

    def describe(self) -> list[GaugeMetricFamily]:
        return [
            GaugeMetricFamily(
                "trader_trial_registry_rows",
                "raw trial_registry row count",
            )
        ]

    def collect(self) -> list[GaugeMetricFamily]:
        if not self._exporter.emit_registry_rows:
            return []
        metric = GaugeMetricFamily(
            "trader_trial_registry_rows",
            "raw trial_registry row count",
        )
        metric.add_metric([], float(self._exporter.registry_rows_value))
        return [metric]


class MetricsExporter:
    """The phase-1 runtime metrics and their text exposition."""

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
        self.quote_rejections_total = Counter(
            "trader_quote_rejections_total",
            "Rejected quotes by venue and reason",
            ["venue", "reason"],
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
        self.llm_calls_total = Counter(
            "trader_llm_calls_total",
            "LLM calls by model and outcome",
            ["model", "outcome"],
            registry=self.registry,
        )
        self.llm_latency_seconds = Histogram(
            "trader_llm_latency_seconds",
            "LLM call latency in seconds",
            ["model"],
            buckets=LLM_LATENCY_BUCKETS,
            registry=self.registry,
        )
        self.llm_cost_usd_total = Counter(
            "trader_llm_cost_usd_total",
            "LLM spend in USD",
            ["model", "budget"],
            registry=self.registry,
        )
        self._previous_trial_registry_rows: int | None = None
        self.emit_registry_rows = False
        self.registry_rows_value = 0
        self.registry.register(_RegistryRowsCollector(self))
        self.trial_registry_rows_decrease_total = Counter(
            "trader_trial_registry_rows_decrease_total",
            "Increments by 1 when a refresh sees fewer rows than the previous one",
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

    def add_quote_rejection(self, venue: str, reason: str) -> None:
        _venue(venue)
        if reason not in QUOTE_REJECTION_REASONS:
            raise ValueError("quote rejection reason is not in the dictionary")
        self.quote_rejections_total.labels(venue=venue, reason=reason).inc()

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

    def add_llm_call(self, model: str, outcome: str) -> None:
        _require_model(model)
        if type(outcome) is not str or outcome not in LLM_OUTCOMES:
            raise ValueError("llm call outcome is not in the dictionary")
        self.llm_calls_total.labels(model=model, outcome=outcome).inc()

    def observe_llm_latency(self, model: str, latency_seconds: float) -> None:
        _require_model(model)
        if isinstance(latency_seconds, bool) or not isinstance(
            latency_seconds, (int, float)
        ):
            raise ValueError("llm latency must be a finite number of seconds")
        if not math.isfinite(latency_seconds) or latency_seconds < 0:
            raise ValueError("llm latency must be a finite number of seconds >= 0")
        self.llm_latency_seconds.labels(model=model).observe(latency_seconds)

    def add_llm_cost_micros(self, model: str, budget: str, micros: int) -> float:
        _require_model(model)
        if budget not in BUDGETS:
            raise ValueError("budget must be research or live")
        usd = money_usd(micros)
        if micros < 0:
            raise ValueError("llm cost must be non-negative integer micros")
        self.llm_cost_usd_total.labels(model=model, budget=budget).inc(usd)
        return usd

    def refresh_trial_registry_rows(self, query: Callable[[str], str]) -> int:
        """Read the row count with SELECT only and set the gauge."""
        if not callable(query):
            raise ValueError("query must be callable")
        raw = query(_TRIAL_ROWS_SQL)
        text = raw.strip() if type(raw) is str else ""
        if type(raw) is not str or not text.isascii() or not text.isdigit():
            raise ValueError("trial registry count must be a decimal integer")
        count = int(text)
        previous = self._previous_trial_registry_rows
        if previous is not None and count < previous:
            self.trial_registry_rows_decrease_total.inc()
        self._previous_trial_registry_rows = count
        self.registry_rows_value = count
        self.emit_registry_rows = True
        return count

    def suppress_trial_registry_rows(self) -> None:
        """Drop the row series without touching the decrease counter."""
        self.emit_registry_rows = False

    def render(self) -> str:
        return generate_latest(self.registry).decode()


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
    else:
        if type(port) is not int:
            raise ValueError("port must be an integer")
        raw_port = str(port)
    bound_port = _metrics_port(raw_port)
    start_http_server(bound_port, addr=bound_host, registry=exporter.registry)


def _metrics_port(raw: str) -> int:
    if type(raw) is not str or not raw.isascii() or not raw.isdigit():
        raise ValueError("TRADER_METRICS_PORT must be an integer from 1 to 65535")
    parsed = int(raw)
    if parsed < 1 or parsed > 65535:
        raise ValueError("TRADER_METRICS_PORT must be an integer from 1 to 65535")
    return parsed


def _venue(venue: str) -> None:
    if venue not in VENUES:
        raise ValueError("venue must be stocks or kalshi")


def _require_model(model: str) -> None:
    if (
        type(model) is not str
        or model == ""
        or model != model.strip()
        or "\x00" in model
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in model)
    ):
        raise ValueError("model must be a non-empty string")


def refresh_seconds(raw: str) -> int:
    """Parse ``TRADER_METRICS_REFRESH_SECONDS``. Allowed range is 5..300."""
    if type(raw) is not str or not raw.isascii() or not raw.isdigit():
        raise ValueError(
            "TRADER_METRICS_REFRESH_SECONDS must be an integer from 5 to 300"
        )
    parsed = int(raw)
    if parsed < _REFRESH_MIN or parsed > _REFRESH_MAX:
        raise ValueError(
            "TRADER_METRICS_REFRESH_SECONDS must be an integer from 5 to 300"
        )
    return parsed


def registry_dsn(env: Mapping[str, str]) -> str:
    """Build the trader_app URL from env. The password is not logged."""
    password = env.get("TRADER_APP_PASSWORD", "")
    if type(password) is not str or password == "":
        raise ValueError("TRADER_APP_PASSWORD is required")
    host = env.get("TRADER_PG_HOST", "postgres")
    port = env.get("TRADER_PG_PORT", "5432")
    database = env.get("TRADER_PG_DATABASE", "trader")
    if (
        type(host) is not str
        or host == ""
        or type(port) is not str
        or not port.isascii()
        or not port.isdigit()
        or type(database) is not str
        or database == ""
    ):
        raise ValueError("registry database target is invalid")
    user = quote(_REGISTRY_ROLE, safe="")
    secret = quote(password, safe="")
    return f"postgresql://{user}:{secret}@{host}:{port}/{database}"


def require_trader_app(role: object) -> None:
    """Refuse a connection whose session user is not ``trader_app``."""
    if role != _REGISTRY_ROLE:
        raise ValueError(_ROLE_ERROR)


def registry_query(dsn: str) -> Callable[[str], str]:
    """SELECT-only read of the registry as ``trader_app``."""
    if type(dsn) is not str or dsn == "":
        raise ValueError("TRADER_APP_PASSWORD is required")

    def query(sql: str) -> str:
        if not sql.lstrip().upper().startswith("SELECT"):
            raise ValueError("registry refresh is SELECT only")
        import psycopg2  # type: ignore[import-untyped]

        connection = psycopg2.connect(
            dsn,
            connect_timeout=5,
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute("SELECT current_user")
                role = cursor.fetchone()
                require_trader_app(None if role is None else role[0])
                cursor.execute(sql)
                row = cursor.fetchone()
            connection.rollback()
        finally:
            connection.close()
        if row is None or row[0] is None:
            raise RuntimeError("registry count missing")
        return str(row[0])

    return query


def check_registry_role(dsn: str) -> None:
    """Open one read-only session and require ``current_user`` to be trader_app."""
    registry_query(dsn)("SELECT 1")


def refresh_registry(exporter: MetricsExporter, query: Callable[[str], str]) -> None:
    """Update the row series, or stop emitting it when the read fails."""
    try:
        exporter.refresh_trial_registry_rows(query)
    except Exception as exc:
        if isinstance(exc, ValueError) and str(exc) == _ROLE_ERROR:
            raise
        exporter.suppress_trial_registry_rows()
        _LOG.error("trial registry refresh failed: %s", type(exc).__name__)


def main(
    *,
    environ: Mapping[str, str] | None = None,
    query: Callable[[str], str] | None = None,
    check_role: Callable[[], None] | None = None,
    serve_metrics: Callable[..., None] | None = None,
    sleep: Callable[[float], None] | None = None,
    cycles: int | None = None,
) -> None:
    """Serve /metrics and refresh the registry count on a fixed interval."""
    env = os.environ if environ is None else environ
    raw_seconds = env.get(
        "TRADER_METRICS_REFRESH_SECONDS", str(_DEFAULT_REFRESH_SECONDS)
    )
    seconds = refresh_seconds(raw_seconds)
    dsn = registry_dsn(env)
    exporter = MetricsExporter()
    if serve_metrics is None:
        if environ is None:
            serve(exporter)
        else:
            host = env.get("TRADER_METRICS_HOST", _DEFAULT_HOST)
            raw_port = env.get("TRADER_METRICS_PORT", str(_DEFAULT_PORT))
            serve(exporter, host=host, port=_metrics_port(raw_port))
    else:
        serve_metrics(exporter)
    if check_role is not None:
        check_role()
    elif query is None:
        try:
            check_registry_role(dsn)
        except Exception as exc:
            if isinstance(exc, ValueError):
                raise
            _LOG.error("trial registry refresh failed: %s", type(exc).__name__)
    reader = query if query is not None else registry_query(dsn)
    pause = time.sleep if sleep is None else sleep
    step = 0
    while cycles is None or step < cycles:
        refresh_registry(exporter, reader)
        step += 1
        pause(seconds)


if __name__ == "__main__":
    main()
