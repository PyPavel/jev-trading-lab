"""Deterministic smoke backtest -> trial_registry + MLflow run + gate report.

Execution sequence (fail-closed):
1. Validate ``MlflowParams`` whitelist, provenance (``thresholds_version="v1"``,
   ``git_commit``, ``data_snapshot_hash``), and reject extra/secret/DSN values
   before writing anything to PostgreSQL or MLflow.
2. Append and commit the starting row in ``trial_registry`` via
   ``public.trial_registry_append`` as ``trader_app`` before running the
   backtest or MLflow logging. Once committed, the row is never rolled back
   or deleted even if later steps fail.
3. Run the deterministic smoke backtest and compute dictionary-approved
   metrics via ``jev_trading_lab.metrics``.
4. Create and finish exactly one MLflow run containing only whitelisted
   ``MlflowParams`` parameters, the smoke metrics, and a ``trial_id`` tag.
5. Append and commit ``trial_registry_event`` with ``event="mlflow_linked"``
   and the MLflow ``run_id``.
6. Invoke ``jev_trading_lab.gate_report.run`` so the gate report is written
   atomically only when Prometheus passes; on refusal, remove any stale
   regular report, record a ``failed`` event, preserve the ``trial_registry``
   row, and exit non-zero.
7. Append and commit ``trial_registry_event`` with ``event="finished"`` and
   the MLflow ``run_id``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import random
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from jev_trading_lab import gate_report
from jev_trading_lab.core.ids import canonical_hash
from jev_trading_lab.exporter import registry_dsn, require_trader_app
from jev_trading_lab.gate_report import AlertsFetcher, GateReportError
from jev_trading_lab.metrics import (
    METRIC_NAMES,
    fees_total_usd,
    hit_rate,
    llm_cost_total_usd,
    max_drawdown,
    money_usd,
    net_return,
    sharpe,
    slippage_total_usd,
    trades,
)
from jev_trading_lab.mlflow_params import (
    MLFLOW_PARAM_KEYS,
    MlflowParams,
    _reject_secret,
    reject_extra_or_secret_params,
    validate_logged_params,
    validate_mlflow_param_mapping,
)

DEFAULT_EXPERIMENT_ID = "jev-trading-lab"
DEFAULT_ROLE = "candidate"
_SMOKE_KIND = "backtest"
_VALID_ROLES = frozenset({"candidate", "baseline"})
_START_EQUITY_MICROS = 10_000_000_000
_BASE_BPS_SERIES: tuple[int, ...] = (110, -45, 85, -30, 125, -55, 95, -25, 105, -40)
_FEE_PER_TRADE_MICROS = 125_000
_SLIPPAGE_PER_TRADE_MICROS = 50_000
_ENV_PG_DSN = "TRADER_PG_DSN"
_ENV_TRACKING_URI = "MLFLOW_TRACKING_URI"
_LOG = logging.getLogger(__name__)


class SmokeBacktestError(Exception):
    """The smoke backtest run was rejected or failed."""

    def __init__(
        self,
        reason: str,
        *,
        trial_id: int | None = None,
        mlflow_run_id: str | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.trial_id = trial_id
        self.mlflow_run_id = mlflow_run_id


@dataclass(frozen=True, slots=True)
class SmokeBacktestResult:
    """Verified outcome of a completed smoke backtest run."""

    trial_id: int
    mlflow_run_id: str
    experiment_id: str
    trial_key: str
    params_hash: str
    thresholds_version: str
    metrics: dict[str, float]
    gate_report_path: Path


class TrialRegistryWriter(Protocol):
    """Append-only writer interface for ``trial_registry`` and events."""

    def append_trial(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Persist and commit one starting row in ``trial_registry``."""
        ...

    def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Persist and commit one lifecycle event in ``trial_registry_event``."""
        ...


BacktestRunner = Callable[[MlflowParams], Mapping[str, float]]
MlflowRunLogger = Callable[
    [str, str, Mapping[str, str], Mapping[str, float], int],
    str,
]


class PostgresTrialRegistry:
    """Append-only PostgreSQL writer using ``trader_app`` and SECURITY DEFINER RPCs."""

    def __init__(
        self,
        dsn: str,
        *,
        assume_role: str | None = None,
        connect_timeout: int = 5,
    ) -> None:
        if type(dsn) is not str or dsn.strip() == "":
            raise ValueError("registry DSN must be a non-empty string")
        if assume_role is not None and assume_role != "trader_app":
            raise ValueError("assume_role may only be 'trader_app'")
        if type(connect_timeout) is not int or not 1 <= connect_timeout <= 30:
            raise ValueError("connect_timeout must be an integer between 1 and 30")
        self._dsn = dsn
        self._assume_role = assume_role
        self._connect_timeout = connect_timeout

    def __repr__(self) -> str:
        return "PostgresTrialRegistry(<redacted>)"

    def append_trial(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Commit one starting row via ``public.trial_registry_append``."""
        sql = """
            SELECT public.trial_registry_append(
                experiment_id => %s,
                trial_key => %s,
                kind => %s,
                role => %s,
                strategy_id => %s,
                strategy_version => %s,
                git_commit => %s,
                data_snapshot_hash => %s,
                model_name_version => %s,
                prompt_hash => %s,
                cost_model_version => %s,
                thresholds_version => %s,
                seed => %s,
                window_start => %s,
                window_end => %s,
                params_hash => %s
            )::text
        """
        params = (
            _require_text(fields.get("experiment_id"), "experiment_id"),
            _require_text(fields.get("trial_key"), "trial_key"),
            _require_text(fields.get("kind"), "kind"),
            _require_text(fields.get("role"), "role"),
            _require_text(fields.get("strategy_id"), "strategy_id"),
            _require_text(fields.get("strategy_version"), "strategy_version"),
            _require_text(fields.get("git_commit"), "git_commit"),
            _require_text(fields.get("data_snapshot_hash"), "data_snapshot_hash"),
            _require_text(fields.get("model_name_version"), "model_name_version"),
            _require_text(fields.get("prompt_hash"), "prompt_hash"),
            _require_text(fields.get("cost_model_version"), "cost_model_version"),
            _require_text(fields.get("thresholds_version"), "thresholds_version"),
            _require_int(fields.get("seed"), "seed"),
            _require_date(fields.get("window_start"), "window_start"),
            _require_date(fields.get("window_end"), "window_end"),
            _require_text(fields.get("params_hash"), "params_hash"),
        )
        return self._execute_json(sql, params)

    def append_event(self, fields: Mapping[str, object]) -> dict[str, object]:
        """Commit one event row via ``public.trial_registry_event_append``."""
        trial_id = _require_int(fields.get("trial_id"), "trial_id")
        event = _require_text(fields.get("event"), "event")
        mlflow_run_id = fields.get("mlflow_run_id", None)
        if mlflow_run_id is not None and (
            type(mlflow_run_id) is not str or "\x00" in mlflow_run_id
        ):
            raise ValueError("mlflow_run_id must be a string or None")
        detail = fields.get("detail", "")
        if type(detail) is not str or "\x00" in detail:
            raise ValueError("detail must be a string")
        sql = """
            SELECT public.trial_registry_event_append(
                trial_id => %s,
                event => %s,
                mlflow_run_id => %s,
                detail => %s
            )::text
        """
        return self._execute_json(sql, (trial_id, event, mlflow_run_id, detail))

    def _execute_json(self, sql: str, params: Sequence[object]) -> dict[str, object]:
        import psycopg2  # type: ignore[import-untyped]

        try:
            connection = psycopg2.connect(
                self._dsn,
                connect_timeout=self._connect_timeout,
                options="-c statement_timeout=10000",
            )
        except Exception as error:
            _LOG.error("trial registry connect failed: %s", type(error).__name__)
            raise SmokeBacktestError("trial registry connection failed") from None
        try:
            with connection.cursor() as cursor:
                if self._assume_role is not None:
                    cursor.execute("SET ROLE trader_app")
                cursor.execute("SELECT current_user")
                role = cursor.fetchone()
                require_trader_app(None if role is None else role[0])
                cursor.execute(sql, tuple(params))
                row = cursor.fetchone()
            connection.commit()
        except ValueError as error:
            connection.rollback()
            raise SmokeBacktestError(str(error)) from None
        except Exception as error:
            connection.rollback()
            _LOG.error("trial registry write failed: %s", type(error).__name__)
            raise SmokeBacktestError("trial registry write failed") from None
        finally:
            connection.close()
        if row is None or type(row[0]) is not str:
            raise SmokeBacktestError("trial registry returned an empty row")
        parsed = json.loads(row[0])
        if type(parsed) is not dict:
            raise SmokeBacktestError("trial registry returned a non-object row")
        return parsed


def resolve_registry_dsn(environ: Mapping[str, str]) -> str:
    """Resolve the PostgreSQL DSN from ``TRADER_PG_DSN`` or ``TRADER_APP_PASSWORD``."""
    direct = environ.get(_ENV_PG_DSN, "")
    if type(direct) is not str:
        raise SmokeBacktestError("registry database configuration is invalid")
    if direct.strip() != "":
        return direct.strip()
    try:
        return registry_dsn(environ)
    except ValueError as error:
        raise SmokeBacktestError(str(error)) from None


def validate_tracking_uri(raw: str) -> str:
    """Accept ``file://``, ``http://``, or ``https://`` URIs without credentials."""
    if type(raw) is not str or raw == "" or raw != raw.strip():
        raise SmokeBacktestError("mlflow tracking uri is invalid")
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError:
        raise SmokeBacktestError("mlflow tracking uri is invalid") from None
    if parts.scheme not in {"file", "http", "https"}:
        raise SmokeBacktestError("mlflow tracking uri scheme is not supported")
    if parts.username is not None or parts.password is not None:
        raise SmokeBacktestError("mlflow tracking uri must not embed credentials")
    if parts.query or parts.fragment:
        raise SmokeBacktestError("mlflow tracking uri is invalid")
    if parts.scheme == "file":
        if not parts.path:
            raise SmokeBacktestError("mlflow file tracking uri must include a path")
    elif not parts.hostname:
        raise SmokeBacktestError("mlflow tracking uri must include a host")
    return raw


def run_deterministic_smoke_backtest(params: MlflowParams) -> dict[str, float]:
    """Run an offline, seeded deterministic smoke backtest using ``metrics.py``."""
    if not isinstance(params, MlflowParams):
        raise ValueError("params must be an MlflowParams instance")
    rng = random.Random(params.seed)
    equity_curve: list[int] = [_START_EQUITY_MICROS]
    daily_returns: list[Decimal] = []
    for base_bps in _BASE_BPS_SERIES:
        jitter = rng.randint(-15, 15)
        bps = base_bps + jitter
        previous = equity_curve[-1]
        delta = (previous * bps) // 10_000
        current = previous + delta
        if current <= 0:
            raise ValueError("smoke backtest equity must remain positive")
        equity_curve.append(current)
        daily_returns.append(Decimal(delta) / Decimal(previous))
    filled_trades = 4 + rng.randrange(5)
    winning_trades = 2 + rng.randrange(filled_trades - 1)
    fees_micros = fees_total_usd((_FEE_PER_TRADE_MICROS,) * filled_trades)
    slippage_micros = slippage_total_usd((_SLIPPAGE_PER_TRADE_MICROS,) * filled_trades)
    llm_cost_micros = llm_cost_total_usd((0,))
    return {
        "net_return": float(net_return(_START_EQUITY_MICROS, equity_curve[-1])),
        "sharpe": float(sharpe(daily_returns)),
        "max_drawdown": float(max_drawdown(equity_curve)),
        "trades": float(trades(filled_trades)),
        "hit_rate": float(hit_rate(winning_trades, filled_trades)),
        "fees_total_usd": money_usd(fees_micros),
        "slippage_total_usd": money_usd(slippage_micros),
        "llm_cost_total_usd": money_usd(llm_cost_micros),
    }


def log_mlflow_smoke_run(
    tracking_uri: str,
    experiment_name: str,
    params: Mapping[str, str],
    metrics: Mapping[str, float],
    trial_id: int,
) -> str:
    """Create and finish exactly one MLflow run with whitelisted params and metrics."""
    clean_uri = validate_tracking_uri(tracking_uri)
    _validate_identifier(experiment_name, "experiment_id")
    if type(trial_id) is not int or trial_id <= 0:
        raise SmokeBacktestError("trial_id must be a positive integer")
    try:
        validated_params = validate_logged_params(params)
        validated_metrics = _validate_smoke_metrics(metrics)
    except ValueError as error:
        raise SmokeBacktestError(str(error)) from None

    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
    if clean_uri.startswith("file:"):
        os.environ["MLFLOW_ALLOW_FILE_STORE"] = "true"

    run_id: str | None = None
    client: object | None = None
    try:
        with contextlib.redirect_stdout(sys.stderr):
            from mlflow.entities import Metric, Param
            from mlflow.tracking import MlflowClient

            mlflow_client = MlflowClient(tracking_uri=clean_uri)
            client = mlflow_client
            existing = mlflow_client.get_experiment_by_name(experiment_name)
            if existing is None:
                mlflow_experiment_id = mlflow_client.create_experiment(experiment_name)
            else:
                mlflow_experiment_id = existing.experiment_id
            created = mlflow_client.create_run(
                experiment_id=mlflow_experiment_id,
                tags={"trial_id": str(trial_id)},
            )
            run_id = created.info.run_id
            if type(run_id) is not str or run_id == "":
                raise RuntimeError("mlflow did not assign a run id")
            timestamp_ms = int(time.time() * 1000)
            mlflow_client.log_batch(
                run_id=run_id,
                metrics=[
                    Metric(key=key, value=value, timestamp=timestamp_ms, step=0)
                    for key, value in sorted(validated_metrics.items())
                ],
                params=[
                    Param(key=key, value=value)
                    for key, value in sorted(validated_params.items())
                ],
            )
            mlflow_client.set_terminated(run_id, status="FINISHED")
    except Exception as error:
        if client is not None and run_id:
            try:
                from mlflow.tracking import MlflowClient

                if isinstance(client, MlflowClient):
                    with contextlib.redirect_stdout(sys.stderr):
                        client.set_terminated(run_id, status="FAILED")
            except Exception:
                pass
        _LOG.error("mlflow run logging failed: %s", type(error).__name__)
        raise SmokeBacktestError("mlflow run logging failed") from None
    return run_id


def run_smoke_backtest(
    params: MlflowParams | Mapping[str, object],
    *,
    registry: TrialRegistryWriter,
    tracking_uri: str,
    gate_report_output: Path,
    prometheus_url: str,
    prometheus_timeout: float = 5.0,
    experiment_id: str = DEFAULT_EXPERIMENT_ID,
    trial_key: str | None = None,
    role: str = DEFAULT_ROLE,
    extra_params: Mapping[str, object] | None = None,
    backtest_fn: BacktestRunner | None = None,
    mlflow_logger: MlflowRunLogger | None = None,
    alerts_client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    rules_dir: Path | None = None,
) -> SmokeBacktestResult:
    """Execute the full P2-1b smoke pipeline with append-only trial_registry guards."""
    output_path = Path(gate_report_output)
    try:
        validated_params = _validate_inputs(params, extra_params)
        clean_uri = validate_tracking_uri(tracking_uri)
        _validate_identifier(experiment_id, "experiment_id")
        if role not in _VALID_ROLES:
            raise SmokeBacktestError("role must be candidate or baseline")
        exported_params = _checked_exported_params(validated_params)
        params_hash = canonical_hash("mlflow_params", exported_params)
        resolved_trial_key = (
            f"smoke-{params_hash[:16]}" if trial_key is None else trial_key
        )
        _validate_identifier(resolved_trial_key, "trial_key")
        trial_row = registry.append_trial(
            {
                "experiment_id": experiment_id,
                "trial_key": resolved_trial_key,
                "kind": _SMOKE_KIND,
                "role": role,
                "strategy_id": validated_params.strategy_id,
                "strategy_version": validated_params.strategy_version,
                "git_commit": validated_params.git_commit,
                "data_snapshot_hash": validated_params.data_snapshot_hash,
                "model_name_version": (
                    f"{validated_params.model_name}:{validated_params.model_version}"
                ),
                "prompt_hash": validated_params.prompt_hash,
                "cost_model_version": validated_params.cost_model_version,
                "thresholds_version": validated_params.thresholds_version,
                "seed": validated_params.seed,
                "window_start": validated_params.window_start,
                "window_end": validated_params.window_end,
                "params_hash": params_hash,
            }
        )
    except SmokeBacktestError:
        _discard_stale_report(output_path)
        raise
    except Exception:
        _discard_stale_report(output_path)
        raise
    raw_trial_id = trial_row.get("trial_id")
    if type(raw_trial_id) is not int or raw_trial_id <= 0:
        _discard_stale_report(output_path)
        raise SmokeBacktestError("trial registry did not return a valid trial_id")
    trial_id = raw_trial_id

    runner = run_deterministic_smoke_backtest if backtest_fn is None else backtest_fn
    try:
        computed_metrics = _validate_smoke_metrics(runner(validated_params))
    except Exception as error:
        _discard_stale_report(output_path)
        _record_failed_event(
            registry,
            trial_id=trial_id,
            mlflow_run_id=None,
            detail="smoke backtest execution failed",
        )
        _LOG.error("smoke backtest execution failed: %s", type(error).__name__)
        raise SmokeBacktestError(
            "smoke backtest execution failed", trial_id=trial_id
        ) from None

    logger = log_mlflow_smoke_run if mlflow_logger is None else mlflow_logger
    try:
        run_id = logger(
            clean_uri,
            experiment_id,
            exported_params,
            computed_metrics,
            trial_id,
        )
        if type(run_id) is not str or run_id.strip() == "":
            raise RuntimeError("mlflow did not assign a run id")
    except SmokeBacktestError as error:
        _discard_stale_report(output_path)
        _record_failed_event(
            registry,
            trial_id=trial_id,
            mlflow_run_id=None,
            detail=error.reason,
        )
        raise SmokeBacktestError(error.reason, trial_id=trial_id) from None
    except Exception as error:
        _discard_stale_report(output_path)
        _record_failed_event(
            registry,
            trial_id=trial_id,
            mlflow_run_id=None,
            detail="mlflow run logging failed",
        )
        _LOG.error("mlflow run logging failed: %s", type(error).__name__)
        raise SmokeBacktestError(
            "mlflow run logging failed", trial_id=trial_id
        ) from None

    try:
        registry.append_event(
            {
                "trial_id": trial_id,
                "event": "mlflow_linked",
                "mlflow_run_id": run_id,
                "detail": "",
            }
        )
    except SmokeBacktestError as error:
        _discard_stale_report(output_path)
        raise SmokeBacktestError(
            error.reason, trial_id=trial_id, mlflow_run_id=run_id
        ) from None
    except Exception:
        _discard_stale_report(output_path)
        raise

    try:
        gate_report.run(
            output_path,
            url=prometheus_url,
            timeout=prometheus_timeout,
            client=alerts_client,
            clock=clock,
            rules_dir=rules_dir,
        )
    except GateReportError as error:
        _discard_stale_report(output_path)
        reason = f"gate report refused: {error.reason}"
        _record_failed_event(
            registry,
            trial_id=trial_id,
            mlflow_run_id=run_id,
            detail=reason,
        )
        raise SmokeBacktestError(
            reason, trial_id=trial_id, mlflow_run_id=run_id
        ) from None
    except Exception as error:
        _discard_stale_report(output_path)
        reason = "gate report refused: unexpected error"
        _record_failed_event(
            registry,
            trial_id=trial_id,
            mlflow_run_id=run_id,
            detail=reason,
        )
        _LOG.error("gate report failed unexpectedly: %s", type(error).__name__)
        raise SmokeBacktestError(
            reason, trial_id=trial_id, mlflow_run_id=run_id
        ) from None

    try:
        registry.append_event(
            {
                "trial_id": trial_id,
                "event": "finished",
                "mlflow_run_id": run_id,
                "detail": "",
            }
        )
    except SmokeBacktestError as error:
        _discard_stale_report(output_path)
        raise SmokeBacktestError(
            error.reason, trial_id=trial_id, mlflow_run_id=run_id
        ) from None
    except Exception:
        _discard_stale_report(output_path)
        raise

    return SmokeBacktestResult(
        trial_id=trial_id,
        mlflow_run_id=run_id,
        experiment_id=experiment_id,
        trial_key=resolved_trial_key,
        params_hash=params_hash,
        thresholds_version=validated_params.thresholds_version,
        metrics=computed_metrics,
        gate_report_path=output_path,
    )


def main(
    argv: list[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    registry: TrialRegistryWriter | None = None,
    backtest_fn: BacktestRunner | None = None,
    mlflow_logger: MlflowRunLogger | None = None,
    alerts_client: AlertsFetcher | None = None,
    clock: Callable[[], datetime] | None = None,
    assume_role: str | None = None,
) -> int:
    """CLI entry: ``python -m jev_trading_lab.smoke_backtest``."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(levelname)s %(message)s",
            stream=sys.stderr,
        )
    env = os.environ if environ is None else environ
    try:
        raw_params = _params_from_args(args)
        tracking_uri = (
            args.tracking_uri
            if args.tracking_uri is not None
            else env.get(_ENV_TRACKING_URI, "")
        )
        gate_config = _gate_config_from_args(args)
        try:
            prom_url, prom_timeout = gate_report.resolve_request(env, gate_config)
        except GateReportError as error:
            _discard_stale_report(args.gate_report_output)
            raise SmokeBacktestError(f"gate report refused: {error.reason}") from None
        resolved_rules_dir = _resolve_rules_dir(args.rules_dir, gate_config)
        writer: TrialRegistryWriter
        if registry is not None:
            writer = registry
        else:
            dsn = resolve_registry_dsn(env)
            writer = PostgresTrialRegistry(dsn, assume_role=assume_role)
        result = run_smoke_backtest(
            raw_params,
            registry=writer,
            tracking_uri=tracking_uri,
            gate_report_output=args.gate_report_output,
            prometheus_url=prom_url,
            prometheus_timeout=prom_timeout,
            experiment_id=args.experiment_id,
            trial_key=args.trial_key,
            role=args.role,
            backtest_fn=backtest_fn,
            mlflow_logger=mlflow_logger,
            alerts_client=alerts_client,
            clock=clock,
            rules_dir=resolved_rules_dir,
        )
    except SmokeBacktestError as error:
        _discard_stale_report(args.gate_report_output)
        _LOG.error("smoke backtest failed: %s", error.reason)
        return 1
    except Exception as error:
        _discard_stale_report(args.gate_report_output)
        _LOG.error("smoke backtest failed: %s", type(error).__name__)
        return 1
    summary = {
        "experiment_id": result.experiment_id,
        "gate_report_path": str(result.gate_report_path),
        "metrics": result.metrics,
        "mlflow_run_id": result.mlflow_run_id,
        "params_hash": result.params_hash,
        "thresholds_version": result.thresholds_version,
        "trial_id": result.trial_id,
        "trial_key": result.trial_key,
    }
    sys.stdout.write(
        json.dumps(summary, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        + "\n"
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="smoke-backtest",
        description=(
            "Run a deterministic smoke backtest, record trial_registry + MLflow, "
            "and publish a fail-closed gate report."
        ),
    )
    parser.add_argument("--gate-report-output", required=True, type=Path)
    parser.add_argument("--params-file", type=Path)
    parser.add_argument("--tracking-uri", type=str)
    parser.add_argument("--experiment-id", type=str, default=DEFAULT_EXPERIMENT_ID)
    parser.add_argument("--trial-key", type=str)
    parser.add_argument(
        "--role",
        type=str,
        default=DEFAULT_ROLE,
        choices=sorted(_VALID_ROLES),
    )
    parser.add_argument("--prometheus-url", type=str)
    parser.add_argument("--prometheus-timeout", type=float)
    parser.add_argument("--gate-config", type=Path)
    parser.add_argument("--rules-dir", type=Path)
    parser.add_argument("--strategy-id", type=str, default="smoke_swing")
    parser.add_argument("--strategy-version", type=str, default="1")
    parser.add_argument("--git-commit", type=str, default="")
    parser.add_argument("--data-snapshot-hash", type=str, default="")
    parser.add_argument("--model-name", type=str, default="none")
    parser.add_argument("--model-version", type=str, default="0")
    parser.add_argument("--prompt-hash", type=str, default="none")
    parser.add_argument("--cost-model-version", type=str, default="v1")
    parser.add_argument("--thresholds-version", type=str, default="v1")
    parser.add_argument("--window-start", type=str, default="2026-01-01")
    parser.add_argument("--window-end", type=str, default="2026-01-15")
    parser.add_argument("--seed", type=int, default=7)
    return parser


def _params_from_args(args: argparse.Namespace) -> dict[str, object]:
    if args.params_file is not None:
        return _read_json_mapping(args.params_file, "params file")
    return {
        "strategy_id": args.strategy_id,
        "strategy_version": args.strategy_version,
        "git_commit": args.git_commit,
        "data_snapshot_hash": args.data_snapshot_hash,
        "model_name": args.model_name,
        "model_version": args.model_version,
        "prompt_hash": args.prompt_hash,
        "cost_model_version": args.cost_model_version,
        "thresholds_version": args.thresholds_version,
        "window_start": args.window_start,
        "window_end": args.window_end,
        "seed": args.seed,
    }


def _gate_config_from_args(args: argparse.Namespace) -> dict[str, object] | None:
    config: dict[str, object] = {}
    if args.gate_config is not None:
        config.update(_read_json_mapping(args.gate_config, "gate config"))
    if args.prometheus_url is not None:
        config["prometheus_url"] = args.prometheus_url
    if args.prometheus_timeout is not None:
        config["prometheus_timeout_seconds"] = args.prometheus_timeout
    return config if config else None


def _resolve_rules_dir(
    cli: Path | None, config: Mapping[str, object] | None
) -> Path | None:
    if cli is not None:
        return cli
    if config is None or "rules_dir" not in config:
        return None
    raw = config["rules_dir"]
    if type(raw) is not str or raw.strip() == "":
        raise SmokeBacktestError("gate report refused: rules directory is invalid")
    return Path(raw)


def _read_json_mapping(path: Path, label: str) -> dict[str, object]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as error:
        raise SmokeBacktestError(f"{label} is unreadable") from error
    try:
        data = json.loads(text)
    except json.JSONDecodeError as error:
        raise SmokeBacktestError(f"{label} is malformed") from error
    if type(data) is not dict:
        raise SmokeBacktestError(f"{label} has an unexpected schema")
    return data


def _validate_identifier(value: object, name: str) -> str:
    if type(value) is not str or value.strip() == "":
        raise SmokeBacktestError(f"{name} must be a non-empty string")
    try:
        _reject_secret(value)
    except ValueError as error:
        raise SmokeBacktestError(f"{name} rejected: {error}") from None
    return value


def _validate_inputs(
    params: MlflowParams | Mapping[str, object],
    extra_params: Mapping[str, object] | None,
) -> MlflowParams:
    try:
        if extra_params is not None:
            reject_extra_or_secret_params(extra_params)
        if isinstance(params, MlflowParams):
            return params
        if isinstance(params, Mapping):
            return validate_mlflow_param_mapping(params)
        raise ValueError("params must be MlflowParams or a mapping")
    except ValueError as error:
        raise SmokeBacktestError(str(error)) from None


def _checked_exported_params(params: MlflowParams) -> dict[str, str]:
    try:
        exported = validate_logged_params(params.to_mlflow_params())
    except ValueError as error:
        raise SmokeBacktestError(str(error)) from None
    if set(exported) != MLFLOW_PARAM_KEYS:
        raise SmokeBacktestError("mlflow params do not match whitelist")
    return exported


def _validate_smoke_metrics(raw: Mapping[str, float]) -> dict[str, float]:
    if not isinstance(raw, Mapping) or len(raw) == 0:
        raise ValueError("smoke backtest must return at least one metric")
    validated: dict[str, float] = {}
    for key, value in raw.items():
        if type(key) is not str or key not in METRIC_NAMES:
            raise ValueError(f"metric {key!r} is not in the metric dictionary")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"metric {key} must be a finite number")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"metric {key} must be finite")
        validated[key] = number
    return validated


def _record_failed_event(
    registry: TrialRegistryWriter,
    *,
    trial_id: int,
    mlflow_run_id: str | None,
    detail: str,
) -> None:
    try:
        registry.append_event(
            {
                "trial_id": trial_id,
                "event": "failed",
                "mlflow_run_id": mlflow_run_id,
                "detail": detail,
            }
        )
    except Exception as error:
        _LOG.error("failed to record trial failure event: %s", type(error).__name__)


def _discard_stale_report(path: Path) -> None:
    """Drop a previous regular report without following symlinks."""
    if path.is_symlink():
        _LOG.error("gate report refused: report path is a symlink")
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _LOG.error("gate report refused: could not remove stale report")


def _require_text(value: object, name: str) -> str:
    if type(value) is not str or value == "" or "\x00" in value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_int(value: object, name: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")
    return value


def _require_date(value: object, name: str) -> date:
    if type(value) is date:
        return value
    if type(value) is str:
        return date.fromisoformat(value)
    raise ValueError(f"{name} must be a date")


if __name__ == "__main__":
    raise SystemExit(main())
