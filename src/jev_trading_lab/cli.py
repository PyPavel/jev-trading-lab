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


def main() -> None:
    """Run the paper research command-line application."""
    app()


if __name__ == "__main__":
    main()
