"""PortfolioLedger.apply_broker_fill updates cash and long-only quantity."""

from __future__ import annotations

from jev_trading_lab.ledger import PortfolioLedger

NOW = 1_760_000_000_000_000
QTY = 1_000_000
PRICE = 100_000_000


def test_apply_broker_fill_buy_then_sell() -> None:
    ledger = PortfolioLedger(1_000_000_000)
    ledger.apply_broker_fill(
        client_order_id="cid-buy",
        instrument_id="AAPL",
        side="BUY",
        qty_units=QTY,
        px_micros=PRICE,
        asof_ts=NOW,
    )
    assert ledger.get_position("AAPL").qty_units == QTY
    assert ledger.cash_micros == 1_000_000_000 - 100_000_000
    ledger.apply_broker_fill(
        client_order_id="cid-sell",
        instrument_id="AAPL",
        side="SELL",
        qty_units=QTY,
        px_micros=PRICE,
        asof_ts=NOW + 1,
    )
    assert ledger.get_position("AAPL").qty_units == 0
    assert ledger.cash_micros == 1_000_000_000
