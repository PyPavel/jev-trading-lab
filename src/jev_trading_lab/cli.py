"""Safe command-line root for paper research workflows."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

import typer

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
        for name in _KALSHI_CLI_CREDENTIAL_VARS:
            if text.startswith(name):
                return f"kalshi collect failed: {name} is missing or invalid"
        if "series_ticker" in text or "event_ticker" in text:
            return (
                "kalshi collect failed: --series-ticker or --event-ticker is required"
            )
    return "kalshi collect failed: demo data or artifact error"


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

    from jev_trading_lab.exporter import MetricsExporter
    from jev_trading_lab.kalshi.client import KalshiDemoClient, load_credentials
    from jev_trading_lab.kalshi.collector import collect_markets

    exporter = MetricsExporter()
    try:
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
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "kalshi-metrics.prom").write_text(
            exporter.render(), encoding="utf-8"
        )
    except Exception as error:
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
            (output_dir / "kalshi-metrics.prom").write_text(
                exporter.render(), encoding="utf-8"
            )
        except OSError:
            pass
        typer.echo(_kalshi_cli_error(error), err=True)
        raise typer.Exit(code=1) from None
    typer.echo(
        json.dumps(
            {"collected": len(snapshots), "venue": "kalshi"},
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def main() -> None:
    """Run the paper research command-line application."""
    app()


if __name__ == "__main__":
    main()
