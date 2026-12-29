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
from jev_trading_lab.broker.alpaca_paper import (
    AlpacaPaperAdapter,
    BrokerOrderAbsentError,
    BrokerRejectError,
)
from jev_trading_lab.broker.http import BrokerProtocolError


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


def test_duplicate_422_retries_lookup_404_then_returns_order() -> None:
    sleeps: list[float] = []
    transport = ScriptedTransport(
        [
            json_response(
                422,
                {"message": "client_order_id must be unique", "code": 42210000},
            ),
            json_response(404, {"message": "order not found"}),
            json_response(200, _order_payload()),
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=sleeps.append,
    )
    order = adapter.submit_order(_request())
    assert order.client_order_id == "cid-1"
    assert [call.method for call in transport.calls] == ["POST", "GET", "GET"]
    assert sleeps == [0.5]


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
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerOrderAbsentError, match="absent"):
        adapter.submit_order(_request("missing-1"))
    assert transport.methods[0] == "POST"
    assert transport.methods.count("POST") == 1
    assert transport.methods.count("GET") == 4


def _accept_then_fail(fake: FakeAlpaca, failure: object) -> object:
    class Transport:
        def __call__(self, request: object) -> object:
            from jev_trading_lab.broker.http import HttpRequest

            assert isinstance(request, HttpRequest)
            if request.method == "POST":
                fake(request)
                if isinstance(failure, Exception):
                    raise failure
                return failure
            return fake(request)

    return Transport()


@pytest.mark.parametrize(
    ("failure", "client_order_id"),
    (
        (json_response(500, {"message": "internal"}), "cid-500"),
        (json_response(429, {"message": "rate"}), "cid-429"),
        (ConnectionResetError("reset after accept"), "cid-reset"),
    ),
)
def test_ambiguous_submit_looks_up_without_second_post(
    failure: object, client_order_id: str
) -> None:
    fake = FakeAlpaca()
    adapter = AlpacaPaperAdapter(
        transport=_accept_then_fail(fake, failure),
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    order = adapter.submit_order(_request(client_order_id))
    assert order.client_order_id == client_order_id
    post_calls = [call for call in fake.calls if call.method == "POST"]
    assert len(post_calls) == 1
    assert fake.submit_count == 1
    assert any(call.method == "GET" for call in fake.calls)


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


def test_unknown_status_fails_closed() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {
                    "id": "ord-u",
                    "client_order_id": "cid-u",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "not-a-real-status",
                    "qty": "1",
                    "filled_qty": "0",
                },
            )
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerProtocolError, match="status"):
        adapter.get_order_by_client_id("cid-u")


def test_done_for_day_is_not_terminal() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {
                    "id": "ord-d",
                    "client_order_id": "cid-d",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "done_for_day",
                    "qty": "1",
                    "filled_qty": "0",
                },
            )
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    order = adapter.get_order_by_client_id("cid-d")
    assert order.status is BrokerOrderStatus.PENDING
    assert order.status is not BrokerOrderStatus.EXPIRED


def test_get_order_by_client_id_enforces_max_length() -> None:
    adapter = AlpacaPaperAdapter(
        transport=ScriptedTransport([]),
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(ValueError, match="client_order_id"):
        adapter.get_order_by_client_id("x" * 129)


def test_quantity_with_more_than_six_decimals_is_rejected() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {
                    "id": "ord-q",
                    "client_order_id": "cid-q",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "accepted",
                    "qty": "1.0000001",
                    "filled_qty": "0",
                },
            )
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerProtocolError):
        adapter.get_order_by_client_id("cid-q")


def test_price_finer_than_micros_rounds_half_even() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {
                    "id": "ord-p",
                    "client_order_id": "cid-p",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "filled",
                    "qty": "1",
                    "filled_qty": "1",
                    "filled_avg_price": "1.0000005",
                },
            )
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    order = adapter.get_order_by_client_id("cid-p")
    # 1.0000005 -> 1000000.5 micros -> ROUND_HALF_EVEN -> 1000000
    assert order.avg_fill_price_micros == 1_000_000


def test_price_half_even_rounds_odd_micro_up() -> None:
    transport = ScriptedTransport(
        [
            json_response(
                200,
                {
                    "id": "ord-p2",
                    "client_order_id": "cid-p2",
                    "symbol": "AAPL",
                    "side": "buy",
                    "status": "filled",
                    "qty": "1",
                    "filled_qty": "1",
                    "filled_avg_price": "1.0000015",
                },
            )
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    order = adapter.get_order_by_client_id("cid-p2")
    # 1.0000015 -> 1000001.5 micros -> ROUND_HALF_EVEN -> 1000002
    assert order.avg_fill_price_micros == 1_000_002


@pytest.mark.parametrize(
    "broker_order_id",
    ("../positions", "../orders", "123?status=all", "%2e%2e"),
)
def test_cancel_order_rejects_path_injection(broker_order_id: str) -> None:
    transport = ScriptedTransport([])
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(ValueError, match="broker_order_id"):
        adapter.cancel_order(broker_order_id)
    assert transport.calls == []


def _order_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": "ord-match",
        "client_order_id": "cid-1",
        "symbol": "AAPL",
        "side": "buy",
        "status": "accepted",
        "qty": "1.5",
        "filled_qty": "0",
        "filled_avg_price": None,
    }
    payload.update(overrides)
    return payload


def test_lookup_retries_404_then_returns_order() -> None:
    sleeps: list[float] = []
    transport = ScriptedTransport(
        [
            TimeoutError("timeout"),
            json_response(404, {"message": "order not found"}),
            json_response(404, {"message": "order not found"}),
            json_response(200, _order_payload()),
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=sleeps.append,
    )
    order = adapter.submit_order(_request())
    assert order.client_order_id == "cid-1"
    assert [call.method for call in transport.calls] == ["POST", "GET", "GET", "GET"]
    assert sleeps == [0.5, 1.0]


def test_lookup_all_404_declares_absent_after_bounded_retries() -> None:
    sleeps: list[float] = []
    transport = ScriptedTransport(
        [
            TimeoutError("timeout"),
            json_response(404, {"message": "order not found"}),
            json_response(404, {"message": "order not found"}),
            json_response(404, {"message": "order not found"}),
            json_response(404, {"message": "order not found"}),
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=sleeps.append,
    )
    with pytest.raises(BrokerOrderAbsentError, match="absent"):
        adapter.submit_order(_request())
    assert [call.method for call in transport.calls] == [
        "POST",
        "GET",
        "GET",
        "GET",
        "GET",
    ]
    assert sleeps == [0.5, 1.0, 1.0]


@pytest.mark.parametrize(
    "overrides",
    (
        {"client_order_id": "zzz"},
        {"symbol": "MSFT"},
        {"side": "sell"},
        {"qty": "2"},
    ),
)
def test_post_response_must_match_request(overrides: dict[str, object]) -> None:
    transport = ScriptedTransport([json_response(200, _order_payload(**overrides))])
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerProtocolError, match="does not match request") as error:
        adapter.submit_order(_request())
    assert TEST_CREDENTIALS.secret_key not in str(error.value)
    assert TEST_CREDENTIALS.key_id not in str(error.value)


@pytest.mark.parametrize(
    "overrides",
    (
        {"client_order_id": "zzz"},
        {"symbol": "MSFT"},
        {"side": "sell"},
        {"qty": "2"},
    ),
)
def test_lookup_response_must_match_request(overrides: dict[str, object]) -> None:
    transport = ScriptedTransport(
        [
            TimeoutError("timeout"),
            json_response(200, _order_payload(**overrides)),
        ]
    )
    adapter = AlpacaPaperAdapter(
        transport=transport,
        credentials=TEST_CREDENTIALS,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(BrokerProtocolError, match="does not match request") as error:
        adapter.submit_order(_request())
    assert TEST_CREDENTIALS.secret_key not in str(error.value)
    assert [call.method for call in transport.calls] == ["POST", "GET"]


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
