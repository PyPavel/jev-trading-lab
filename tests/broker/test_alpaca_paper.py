from __future__ import annotations

import pytest
from broker_fakes import FakeAlpaca
from broker_helpers import TEST_CREDENTIALS, ScriptedTransport, json_response

from jev_trading_lab.broker.adapter import (
    BrokerOrderStatus,
    BrokerRejectReason,
    OrderRequest,
    OrderSide,
)
from jev_trading_lab.broker.alpaca_paper import AlpacaPaperAdapter, BrokerRejectError
from jev_trading_lab.broker.http import BrokerProtocolError, BrokerTimeoutError


def _request(client_order_id: str = "cid-1") -> OrderRequest:
    return OrderRequest(
        client_order_id=client_order_id,
        symbol="aapl",
        side=OrderSide.BUY,
        quantity_micros=1_500_000,
    )


def test_submit_and_lookup_round_trip_on_fake_broker() -> None:
    fake = FakeAlpaca()
    adapter = AlpacaPaperAdapter(transport=fake, credentials=TEST_CREDENTIALS)
    submitted = adapter.submit_order(_request())
    assert submitted.symbol == "AAPL"
    assert submitted.quantity_micros == 1_500_000
    assert submitted.status is BrokerOrderStatus.ACCEPTED
    looked_up = adapter.get_order_by_client_id("cid-1")
    assert looked_up.broker_order_id == submitted.broker_order_id
    account = adapter.get_account()
    assert account.cash_micros == 1_000_500_000
    positions = adapter.list_positions()
    assert positions[0].quantity_micros == 1_500_000
    assert positions[0].avg_entry_price_micros == 100_100_000
    open_orders = adapter.list_open_orders()
    assert len(open_orders) == 1
    canceled = adapter.cancel_order(submitted.broker_order_id)
    assert canceled.status is BrokerOrderStatus.CANCELED


def test_duplicate_client_order_id_returns_the_same_broker_order() -> None:
    fake = FakeAlpaca()
    adapter = AlpacaPaperAdapter(transport=fake, credentials=TEST_CREDENTIALS)
    first = adapter.submit_order(_request("dup-1"))
    second = adapter.submit_order(_request("dup-1"))
    assert first.broker_order_id == second.broker_order_id
    assert fake.submit_count == 1
    assert len(fake.orders) == 1


def test_timeout_after_send_looks_up_instead_of_resubmitting() -> None:
    fake = FakeAlpaca()

    class TimeoutThenLookup:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, request: object) -> object:
            self.calls += 1
            from jev_trading_lab.broker.http import HttpRequest

            assert isinstance(request, HttpRequest)
            if request.method == "POST":
                fake(request)
                raise TimeoutError("lost response after send")
            return fake(request)

    transport = TimeoutThenLookup()
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    order = adapter.submit_order(_request("timeout-1"))
    assert order.client_order_id == "timeout-1"
    assert fake.submit_count == 1
    post_calls = [call for call in fake.calls if call.method == "POST"]
    assert len(post_calls) == 1


def test_timeout_lookup_miss_does_not_blindly_resend() -> None:
    class AlwaysTimeout:
        def __init__(self) -> None:
            self.methods: list[str] = []

        def __call__(self, request: object) -> object:
            from jev_trading_lab.broker.http import HttpRequest

            assert isinstance(request, HttpRequest)
            self.methods.append(request.method)
            if request.method == "POST":
                raise TimeoutError("timeout")
            return json_response(404, {"message": "order not found"})

    transport = AlwaysTimeout()
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    with pytest.raises(BrokerTimeoutError):
        adapter.submit_order(_request("missing-1"))
    assert transport.methods == ["POST", "GET"]


def test_partial_fill_parses_to_int_micros() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {
                    "id": "ord-9",
                    "client_order_id": "cid-partial",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "partially_filled",
                    "qty": "2.000000",
                    "filled_qty": "0.750000",
                    "filled_avg_price": "10.125000",
                },
            )
        ]
    )
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    order = adapter.get_order_by_client_id("cid-partial")
    assert order.status is BrokerOrderStatus.PARTIALLY_FILLED
    assert order.quantity_micros == 2_000_000
    assert order.filled_quantity_micros == 750_000
    assert order.avg_fill_price_micros == 10_125_000
    assert order.fills[0].quantity_micros == 750_000
    assert type(order.filled_quantity_micros) is int


def test_4xx_reject_mapping() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                403,
                {"message": "insufficient buying power"},
            )
        ]
    )
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    with pytest.raises(BrokerRejectError) as rejected:
        adapter.submit_order(_request("bp-1"))
    assert rejected.value.reason is BrokerRejectReason.INSUFFICIENT_BUYING_POWER


def test_malformed_json_fails_closed() -> None:
    from jev_trading_lab.broker.http import HttpResponse

    transport = ScriptedTransport(
        [HttpResponse(200, {"content-type": "application/json"}, b"{not-json")]
    )
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    with pytest.raises(BrokerProtocolError, match="JSON"):
        adapter.get_account()


def test_float_json_numbers_are_rejected() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {"cash": 1000.5, "equity": "1.00", "buying_power": "1.00"},
            )
        ]
    )
    adapter = AlpacaPaperAdapter(transport=transport, credentials=TEST_CREDENTIALS)
    with pytest.raises(BrokerProtocolError):
        adapter.get_account()
