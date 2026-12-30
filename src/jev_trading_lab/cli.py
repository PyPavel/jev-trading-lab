"""Safe command-line root for paper research workflows."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from jev_trading_lab.exporter import COLLECTOR_REASONS, MetricsExporter
from jev_trading_lab.polymarket.client import PublicDataError
from jev_trading_lab.polymarket.metrics_render import ExpositionError
from jev_trading_lab.polymarket.pipeline import observe_markets, replay_fixture
from jev_trading_lab.polymarket.store import (
    StoreConflictError,
    StoreCorruptError,
    StoreSecurityError,
)
from jev_trading_lab.stocks.slice import observe_public
from jev_trading_lab.stocks.slice import replay_fixture as replay_stocks

app = typer.Typer(
    help="Jev Trading Lab paper research tools.",
    no_args_is_help=True,
)
polymarket = typer.Typer(
    help="Offline Polymarket research tools.", no_args_is_help=True
)
app.add_typer(polymarket, name="polymarket")
stocks = typer.Typer(help="Paper-only stock observation tools.", no_args_is_help=True)
app.add_typer(stocks, name="stocks")
kalshi = typer.Typer(
    help="Read-only Kalshi demo market collector.", no_args_is_help=True
)
app.add_typer(kalshi, name="kalshi")
paper = typer.Typer(help="Paper execution loop controls.", no_args_is_help=True)
app.add_typer(paper, name="paper")


@app.callback()
def research() -> None:
    """Access paper research workflows."""


@polymarket.command("replay")
def replay(
    fixture: Annotated[
        Path,
        typer.Option("--fixture", help="Strict canned feasibility fixture."),
    ],
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", help="Private replay artifact directory."),
    ],
) -> None:
    """Replay a canned fixture without network access or credentials."""

    try:
        summary = replay_fixture(fixture, output_dir)
    except Exception:
        typer.echo("replay failed: invalid input or artifact state", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summary, sort_keys=True, separators=(",", ":")))


@polymarket.command("observe")
def observe(
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", help="Private paper observation directory."),
    ],
    limit: Annotated[
        int,
        typer.Option("--limit", min=1, max=20, help="Maximum candidate observations."),
    ] = 1,
) -> None:
    """Run one bounded public-data and model observation pass; never place orders."""

    try:
        summaries = observe_markets(limit=limit, output_dir=output_dir)
    except Exception as error:
        category = next(
            (
                label
                for kind, label in (
                    (StoreConflictError, "store_conflict"),
                    (StoreCorruptError, "store_corrupt"),
                    (StoreSecurityError, "artifact_screening"),
                    (ExpositionError, "metrics_exposition"),
                    (PublicDataError, "public_data"),
                    (OSError, "io"),
                    (ValueError, "validation"),
                )
                if isinstance(error, kind)
            ),
            "internal",
        )
        typer.echo(f"observe failed: {category}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summaries, sort_keys=True, separators=(",", ":")))


@stocks.command("replay")
def stocks_replay(
    fixture: Annotated[
        Path, typer.Option("--fixture", help="Offline stock observation fixture.")
    ],
    output_dir: Annotated[
        Path, typer.Option("--output-dir", help="Append-only paper result directory.")
    ],
) -> None:
    """Replay one offline, paper-only stock observation."""

    try:
        summary = replay_stocks(fixture, output_dir)
    except Exception:
        typer.echo("stocks replay failed: invalid input or artifact state", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summary, sort_keys=True, separators=(",", ":")))


@stocks.command("observe")
def stocks_observe(
    output_dir: Annotated[
        Path, typer.Option("--output-dir", help="Append-only paper result directory.")
    ],
    symbols: Annotated[
        str, typer.Option("--symbols", help="Comma-separated subset of AAPL,MSFT,NVDA.")
    ] = "AAPL,MSFT,NVDA",
) -> None:
    """Observe one public Yahoo snapshot and simulate paper fills."""

    try:
        summary = observe_public(symbols, output_dir)
    except Exception:
        typer.echo("stocks observe failed: public data or artifact error", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summary, sort_keys=True, separators=(",", ":")))


@stocks.command("observe-swing")
def stocks_observe_swing(
    output_dir: Annotated[Path, typer.Option("--output-dir")],
    symbol: Annotated[str, typer.Option("--symbol")] = "AAPL",
) -> None:
    """Record one completed session in an isolated paper stock book."""
    from http.client import HTTPException
    from sqlite3 import Error as DatabaseError

    from jev_trading_lab.stocks.swing_live import observe_swing

    try:
        summary = observe_swing(symbol, output_dir)
    except (OSError, ValueError, TypeError, HTTPException, DatabaseError):
        typer.echo("stocks swing observation failed; paper book not advanced", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summary, sort_keys=True, separators=(",", ":")))


@stocks.command("replay-swing")
def stocks_replay_swing(
    fixture: Annotated[Path, typer.Option("--fixture", help="Offline swing fixture.")],
) -> None:
    """Compare recorded signals and the benchmark with offline paper accounting."""
    from jev_trading_lab.stocks.swing_replay import replay_fixture as replay_swing

    try:
        summary = replay_swing(fixture)
    except (OSError, ValueError, TypeError, RecursionError):
        typer.echo("stocks swing replay failed: invalid fixture", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summary, sort_keys=True, separators=(",", ":")))


@stocks.command("eval")
def stocks_eval(
    output_dir: Annotated[
        Path,
        typer.Option(
            "--output-dir",
            help="Directory for append-only decision journal and eval artifacts.",
        ),
    ],
    fixture: Annotated[
        Path | None,
        typer.Option(
            "--fixture",
            help="Optional offline JSON bars fixture (uses built-in XNYS bars).",
        ),
    ] = None,
    strategy_id: Annotated[
        str,
        typer.Option("--strategy-id", help="Candidate strategy identifier."),
    ] = "llm-swing-offline",
    model_name: Annotated[
        str,
        typer.Option("--model-name", help="Offline mock LLM model identifier."),
    ] = "offline-mock-llm",
    model_cutoff_date: Annotated[
        str,
        typer.Option(
            "--model-cutoff-date",
            help="Model knowledge cutoff date (ISO-8601 UTC).",
        ),
    ] = "2024-06-01",
    seed: Annotated[
        int,
        typer.Option("--seed", help="Deterministic evaluation seed."),
    ] = 7,
    train_bars: Annotated[
        int,
        typer.Option("--train-bars", min=1, help="Walk-forward train window in bars."),
    ] = 30,
    test_bars: Annotated[
        int,
        typer.Option("--test-bars", min=1, help="Walk-forward OOS test bars."),
    ] = 15,
    step_bars: Annotated[
        int,
        typer.Option("--step-bars", min=1, help="Walk-forward step size in bars."),
    ] = 15,
    embargo_bars: Annotated[
        int,
        typer.Option("--embargo-bars", min=1, help="Embargo gap in bars."),
    ] = 5,
    initial_cash_usd: Annotated[
        int,
        typer.Option("--initial-cash-usd", min=1, help="Initial paper cash in USD."),
    ] = 100_000,
    run_stability: Annotated[
        bool,
        typer.Option(
            "--run-stability/--no-stability",
            help="Run G6 uncached stability check (research budget).",
        ),
    ] = False,
) -> None:
    """Run deterministic offline walk-forward stock evaluation and journal replay."""
    from jev_trading_lab.eval.runner import run_offline_cli_eval

    try:
        summary = run_offline_cli_eval(
            output_dir=output_dir,
            fixture=fixture,
            strategy_id=strategy_id,
            model_name=model_name,
            model_cutoff_date=model_cutoff_date,
            seed=seed,
            train_bars=train_bars,
            test_bars=test_bars,
            step_bars=step_bars,
            embargo_bars=embargo_bars,
            initial_cash_usd=initial_cash_usd,
            run_stability=run_stability,
        )
    except Exception:
        typer.echo("stocks eval failed: invalid input or artifact state", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(json.dumps(summary, sort_keys=True, separators=(",", ":")))


_KALSHI_CLI_CREDENTIAL_VARS = (
    "KALSHI_DEMO_KEY_ID_FILE",
    "KALSHI_DEMO_PRIVATE_KEY_FILE",
    "KALSHI_DEMO_KEY_ID",
    "KALSHI_DEMO_PRIVATE_KEY",
)


def _kalshi_cli_error(error: BaseException) -> str:
    if isinstance(error, ValueError):
        text = str(error)
        if text == "KALSHI_DEMO_KEY_ID is set; use KALSHI_DEMO_KEY_ID_FILE":
            return (
                "kalshi collect failed: KALSHI_DEMO_KEY_ID is set; "
                "use KALSHI_DEMO_KEY_ID_FILE"
            )
        if text == "KALSHI_DEMO_PRIVATE_KEY is set; use KALSHI_DEMO_PRIVATE_KEY_FILE":
            return (
                "kalshi collect failed: KALSHI_DEMO_PRIVATE_KEY is set; "
                "use KALSHI_DEMO_PRIVATE_KEY_FILE"
            )
        for name in _KALSHI_CLI_CREDENTIAL_VARS:
            if text.startswith(name):
                return f"kalshi collect failed: {name} is missing or invalid"
        if "series_ticker" in text or "event_ticker" in text:
            return (
                "kalshi collect failed: --series-ticker or --event-ticker is required"
            )
    return "kalshi collect failed: demo data or artifact error"


_KALSHI_METRICS_NAME = "kalshi-metrics.prom"
_LAST_SUCCESS_LINE = re.compile(
    r'^trader_collector_last_success_timestamp_seconds\{venue="kalshi"\} (\S+)$'
)
_ERROR_LINE = re.compile(
    r'^trader_collector_errors_total\{reason="([^"]+)",venue="kalshi"\} (\S+)$'
)
_SAMPLE_LINE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})? \S+$")


def _require_safe_kalshi_metrics_target(path: Path) -> os.stat_result | None:
    try:
        metadata = os.lstat(path)
    except FileNotFoundError:
        return None
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_nlink != 1
    ):
        raise OSError("kalshi metrics path is unsafe")
    return metadata


def _parse_prom_number(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError("kalshi metrics value is invalid") from error
    if not math.isfinite(value):
        raise ValueError("kalshi metrics value is invalid")
    return value


def _load_kalshi_metrics_state(path: Path) -> tuple[int | None, dict[str, int]]:
    metadata = _require_safe_kalshi_metrics_target(path)
    if metadata is None:
        return None, {}
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as error:
        raise OSError("kalshi metrics path is unsafe") from error
    try:
        fd_meta = os.fstat(fd)
        if (
            not stat.S_ISREG(fd_meta.st_mode)
            or fd_meta.st_nlink != 1
            or fd_meta.st_ino != metadata.st_ino
            or fd_meta.st_dev != metadata.st_dev
        ):
            raise OSError("kalshi metrics path is unsafe")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            text = stream.read()
    finally:
        if fd >= 0:
            os.close(fd)
    last_success: int | None = None
    errors: dict[str, int] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if not _SAMPLE_LINE.fullmatch(line):
            raise ValueError("kalshi metrics file is invalid")
        success_match = _LAST_SUCCESS_LINE.fullmatch(line)
        if success_match is not None:
            if last_success is not None:
                raise ValueError("kalshi metrics file is invalid")
            value = _parse_prom_number(success_match.group(1))
            if value < 0 or value != int(value):
                raise ValueError("kalshi metrics file is invalid")
            last_success = int(value)
            continue
        if line.startswith("trader_collector_last_success_timestamp_seconds"):
            raise ValueError("kalshi metrics file is invalid")
        error_match = _ERROR_LINE.fullmatch(line)
        if error_match is not None:
            reason = error_match.group(1)
            if reason not in COLLECTOR_REASONS or reason in errors:
                raise ValueError("kalshi metrics file is invalid")
            value = _parse_prom_number(error_match.group(2))
            if value < 0 or value != int(value):
                raise ValueError("kalshi metrics file is invalid")
            errors[reason] = int(value)
            continue
        if line.startswith("trader_collector_errors_total"):
            raise ValueError("kalshi metrics file is invalid")
    return last_success, errors


def _restore_kalshi_metrics(exporter: MetricsExporter, path: Path) -> None:
    last_success, errors = _load_kalshi_metrics_state(path)
    if last_success is not None:
        exporter.set_collector_success("kalshi", last_success)
    for reason, count in errors.items():
        if count:
            exporter.collector_errors_total.labels(venue="kalshi", reason=reason).inc(
                count
            )


def _write_kalshi_metrics(output_dir: Path, text: str) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / _KALSHI_METRICS_NAME
    _require_safe_kalshi_metrics_target(target)
    fd, tmp_name = tempfile.mkstemp(
        prefix=".kalshi-metrics.", suffix=".tmp", dir=output_dir
    )
    temporary = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        payload = text.encode("utf-8")
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("kalshi metrics write made no progress")
            view = view[written:]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        temporary.unlink(missing_ok=True)
        raise
    os.close(fd)
    try:
        _require_safe_kalshi_metrics_target(target)
        os.replace(temporary, target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    directory = os.open(
        output_dir,
        os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW,
    )
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


@kalshi.command("collect")
def kalshi_collect(
    output_dir: Annotated[
        Path,
        typer.Option("--output-dir", help="Append-only Kalshi snapshot directory."),
    ],
    series_ticker: Annotated[
        str | None,
        typer.Option("--series-ticker", help="Kalshi series ticker scope."),
    ] = None,
    event_ticker: Annotated[
        str | None,
        typer.Option("--event-ticker", help="Kalshi event ticker scope."),
    ] = None,
) -> None:
    """Collect one Kalshi demo markets snapshot; never place orders."""
    from datetime import UTC, datetime

    from jev_trading_lab.kalshi.client import KalshiDemoClient, load_credentials
    from jev_trading_lab.kalshi.collector import collect_markets

    exporter = MetricsExporter()
    metrics_path = output_dir / _KALSHI_METRICS_NAME
    restored = False
    try:
        output_dir.mkdir(parents=True, exist_ok=True)
        _restore_kalshi_metrics(exporter, metrics_path)
        restored = True
        if not (series_ticker or "").strip() and not (event_ticker or "").strip():
            raise ValueError("series_ticker or event_ticker is required")
        credentials = load_credentials()
        client = KalshiDemoClient(credentials)
        write_time = datetime.now(UTC)
        snapshots = collect_markets(
            client,
            store_path=output_dir / "kalshi-snapshots.jsonl",
            write_time=write_time,
            exporter=exporter,
            series_ticker=series_ticker,
            event_ticker=event_ticker,
        )
        _write_kalshi_metrics(output_dir, exporter.render())
    except Exception as error:
        if restored:
            try:
                _write_kalshi_metrics(output_dir, exporter.render())
            except Exception as write_error:
                typer.echo(_kalshi_cli_error(write_error), err=True)
                raise typer.Exit(code=1) from None
        typer.echo(_kalshi_cli_error(error), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(
        json.dumps(
            {"collected": len(snapshots), "venue": "kalshi"},
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def _resolve_paper_pg_dsn() -> str:
    from urllib.parse import quote

    dsn = os.environ.get("TRADER_PG_DSN", "").strip()
    if dsn:
        return dsn
    password_file = os.environ.get(
        "TRADER_APP_PASSWORD_FILE", "/run/secrets/trader_app_password"
    )
    try:
        password = Path(password_file).read_text(encoding="utf-8").strip()
    except OSError:
        password = ""
    if not password:
        return ""
    host = os.environ.get("TRADER_PG_HOST", "postgres")
    port = os.environ.get("TRADER_PG_PORT", "5432")
    database = os.environ.get("TRADER_PG_DATABASE", "trader")
    return (
        f"postgresql://{quote('trader_app', safe='')}:"
        f"{quote(password, safe='')}@{host}:{port}/{database}"
    )


def _paper_halt_controller() -> object:
    from jev_trading_lab.paper.halt import (
        InMemoryHaltStore,
        PaperHaltController,
        PostgresHaltStore,
    )

    halt_file = os.environ.get("JEV_PAPER_HALT_FILE")
    dsn = _resolve_paper_pg_dsn()
    if dsn:
        return PaperHaltController(PostgresHaltStore(dsn), halt_file=halt_file)
    return PaperHaltController(InMemoryHaltStore(), halt_file=halt_file)


@paper.command("halt")
def paper_halt(
    reason: Annotated[str, typer.Option("--reason", help="Operator halt reason.")],
) -> None:
    """Latch operator HALT. Takes effect on the next loop poll."""
    controller = _paper_halt_controller()
    controller.halt(reason, source="operator")  # type: ignore[attr-defined]
    typer.echo(json.dumps({"halted": True}, sort_keys=True, separators=(",", ":")))


@paper.command("resume")
def paper_resume(
    reason: Annotated[str, typer.Option("--reason", help="Operator resume reason.")],
    ack_reconcile: Annotated[
        bool,
        typer.Option(
            "--ack-reconcile",
            help="Acknowledge a reconcile HALT before clearing the latch.",
        ),
    ] = False,
) -> None:
    """Clear the operator HALT latch."""
    from jev_trading_lab.paper.halt import HaltResumeError, HaltStoreError

    controller = _paper_halt_controller()
    try:
        stored = controller.resume(  # type: ignore[attr-defined]
            reason, source="operator", ack_reconcile=ack_reconcile
        )
    except (HaltResumeError, HaltStoreError) as error:
        typer.echo(f"paper resume failed: {error}", err=True)
        raise typer.Exit(code=1) from None
    if stored is None:
        typer.echo("paper resume: no active HALT")
        return
    typer.echo(json.dumps({"halted": False}, sort_keys=True, separators=(",", ":")))


@paper.command("status")
def paper_status() -> None:
    """Print halt state and the latest heartbeat if present."""
    from jev_trading_lab.paper.loop import read_heartbeat

    controller = _paper_halt_controller()
    payload: dict[str, object] = {
        "halted": controller.is_halted(),  # type: ignore[attr-defined]
    }
    heartbeat = os.environ.get("JEV_PAPER_HEARTBEAT_FILE")
    if heartbeat:
        try:
            payload["heartbeat"] = dict(read_heartbeat(heartbeat))
        except OSError:
            payload["heartbeat"] = None
    typer.echo(json.dumps(payload, sort_keys=True, separators=(",", ":")))


@paper.command("run")
def paper_run(
    symbol: Annotated[
        list[str] | None,
        typer.Option("--symbol", help="Symbols to trade. Repeatable."),
    ] = None,
    strategy: Annotated[
        str,
        typer.Option("--strategy", help="baseline or llm."),
    ] = "llm",
    live_llm: Annotated[
        bool,
        typer.Option("--live-llm", help="Allow a live LLM call. Off by default."),
    ] = False,
    cycles: Annotated[
        int | None,
        typer.Option("--cycles", min=1, help="Optional finite poll count."),
    ] = None,
    mlflow_run_id: Annotated[
        str,
        typer.Option("--mlflow-run-id", help="Strategy MLflow run id."),
    ] = "",
) -> None:
    """Run the paper loop. LLM defaults to mock/replay; live calls need --live-llm."""
    from datetime import UTC, datetime

    from jev_trading_lab.broker.alpaca_paper import AlpacaPaperAdapter
    from jev_trading_lab.paper.equity import PostgresEquityStore
    from jev_trading_lab.paper.halt import PaperHaltController, PostgresHaltStore
    from jev_trading_lab.paper.journal import PostgresPaperJournal
    from jev_trading_lab.paper.lock import PaperLoopLock, PaperLoopLockError
    from jev_trading_lab.paper.loop import (
        BaselineSignalProvider,
        PaperLoop,
        PaperLoopConfig,
        PaperLoopError,
        QuoteProvider,
    )
    from jev_trading_lab.risk.contracts import QuoteSnapshot, Signal
    from jev_trading_lab.risk.layer import DeterministicRiskLayer
    from jev_trading_lab.risk.state_store import PostgresRiskStateStore
    from jev_trading_lab.stocks.alpaca_quotes import fetch_paper_snapshot

    if live_llm:
        typer.echo("paper run failed: live LLM is not configured", err=True)
        raise typer.Exit(code=1)
    run_id = mlflow_run_id or os.environ.get("JEV_MLFLOW_RUN_ID", "")
    if not run_id:
        typer.echo("paper run failed: mlflow_run_id is required", err=True)
        raise typer.Exit(code=1)
    dsn = _resolve_paper_pg_dsn()
    if not dsn:
        typer.echo("paper run failed: database secret file is required", err=True)
        raise typer.Exit(code=1)
    from jev_trading_lab.paper.schema import PaperSchemaError, require_paper_schema

    try:
        require_paper_schema(dsn)
    except PaperSchemaError as error:
        typer.echo(f"paper run failed: {error}", err=True)
        raise typer.Exit(code=1) from None
    symbols = tuple(symbol) if symbol else ("AAPL",)
    strategy_id = os.environ.get("JEV_PAPER_STRATEGY_ID", "paper-swing")

    def clock() -> datetime:
        return datetime.now(UTC)

    class _SharedClockQuotes:
        def get_snapshot(self, requested: str) -> QuoteSnapshot | None:
            return fetch_paper_snapshot(requested, clock=clock)

    class _LlmSignals:
        def __init__(self) -> None:
            from jev_trading_lab.llm.client import LLMRequest, LLMSignalClient

            self._client = LLMSignalClient()
            self._request_cls = LLMRequest

        def generate(
            self,
            *,
            symbol: str,
            asof_ts_us: int,
            quote: QuoteSnapshot | None,
        ) -> Signal | None:
            if quote is None:
                return None
            request = self._request_cls(
                model="offline-mock",
                model_version="v1",
                prompt="Emit one strict JSON paper signal.",
                input_payload={
                    "asof_ts_us": asof_ts_us,
                    "strategy_id": strategy_id,
                    "symbol": symbol,
                },
                asof_ts_us=asof_ts_us,
            )
            result = self._client.generate_signal(request)
            return result.signal

    quotes: QuoteProvider = _SharedClockQuotes()
    if strategy == "baseline":
        signals: object = BaselineSignalProvider(strategy_id=strategy_id)
    elif strategy == "llm":
        signals = _LlmSignals()
    else:
        typer.echo("paper run failed: strategy must be baseline or llm", err=True)
        raise typer.Exit(code=1)

    halt_file = os.environ.get("JEV_PAPER_HALT_FILE")
    heartbeat = os.environ.get(
        "JEV_PAPER_HEARTBEAT_FILE", "/var/lib/jev-trading-lab/paper-heartbeat.json"
    )
    lock = PaperLoopLock(dsn)
    try:
        lock.acquire()
    except PaperLoopLockError as error:
        typer.echo(f"paper run failed: {error}", err=True)
        raise typer.Exit(code=1) from None
    try:
        loop = PaperLoop(
            config=PaperLoopConfig(
                symbols=symbols,
                strategy_id=strategy_id,
                mlflow_run_id=run_id,
                heartbeat_path=heartbeat,
                poll_interval_s=int(os.environ.get("JEV_PAPER_POLL_INTERVAL_S", "1")),
                reconcile_interval_s=int(
                    os.environ.get("JEV_PAPER_RECONCILE_INTERVAL_S", "300")
                ),
            ),
            clock=clock,
            quotes=quotes,
            signals=signals,  # type: ignore[arg-type]
            broker=AlpacaPaperAdapter(),
            journal=PostgresPaperJournal(dsn),
            halt=PaperHaltController(PostgresHaltStore(dsn), halt_file=halt_file),
            risk=DeterministicRiskLayer(store=PostgresRiskStateStore(dsn)),
            equity_store=PostgresEquityStore(dsn),
        )
        loop.run_forever(cycles=cycles)
    except PaperLoopError as error:
        typer.echo(f"paper run failed: {error}", err=True)
        raise typer.Exit(code=1) from None
    finally:
        lock.release()


def main() -> None:
    """Run the paper research command-line application."""
    app()


if __name__ == "__main__":
    main()
