from __future__ import annotations

import pytest
from broker_helpers import TEST_CREDENTIALS, ScriptedTransport

from jev_trading_lab.broker.alpaca_paper import AlpacaPaperAdapter
from jev_trading_lab.broker.http import BrokerConfigError, validate_paper_base_url


@pytest.mark.parametrize(
    "url",
    (
        "https://api.alpaca.markets",
        "http://paper-api.alpaca.markets",
        "https://paper-api.alpaca.markets.evil.test",
        "https://paper-api.alpaca.markets.attacker",
        "https://not-paper-api.alpaca.markets",
        "https://user:pass@paper-api.alpaca.markets",
        "https://paper-api.alpaca.markets:444",
        "https://paper-api.alpaca.markets:443/v2",
        "https://paper-api.alpaca.markets/v2/orders",
        "https://paper-api.alpaca.markets/?x=1",
        "https://paper-api.alpaca.markets#frag",
        "ftp://paper-api.alpaca.markets",
    ),
)
def test_constructor_refuses_non_paper_base_urls_without_network(url: str) -> None:
    transport = ScriptedTransport([])
    with pytest.raises(BrokerConfigError, match="paper-only|invalid"):
        AlpacaPaperAdapter(
            base_url=url,
            transport=transport,
            credentials=TEST_CREDENTIALS,
        )
    assert transport.calls == []


def test_exact_paper_base_url_is_accepted() -> None:
    assert (
        validate_paper_base_url("https://paper-api.alpaca.markets")
        == "https://paper-api.alpaca.markets"
    )
    adapter = AlpacaPaperAdapter(
        transport=ScriptedTransport([]),
        credentials=TEST_CREDENTIALS,
    )
    assert "paper=True" in repr(adapter)
