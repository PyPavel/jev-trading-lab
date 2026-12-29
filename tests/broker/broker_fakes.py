"""In-memory Alpaca paper stand-in keyed by client_order_id."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

from jev_trading_lab.broker.http import HttpRequest, HttpResponse


class FakeAlpaca:
    def __init__(self) -> None:
        self.orders: dict[str, dict[str, object]] = {}
        self.by_id: dict[str, dict[str, object]] = {}
        self.calls: list[HttpRequest] = []
        self.submit_count = 0
        self._next_id = 1

    def __call__(self, request: HttpRequest) -> HttpResponse:
        self.calls.append(request)
        parsed = urlsplit(request.url)
        path = parsed.path
        if request.method == "POST" and path == "/v2/orders":
            return self._submit(request)
        if request.method == "GET" and path == "/v2/orders:by_client_order_id":
            query = parse_qs(parsed.query)
            client_id = query.get("client_order_id", [""])[0]
            order = self.orders.get(client_id)
            if order is None:
                return _json(404, {"message": "order not found"})
            return _json(200, order)
        if request.method == "GET" and path == "/v2/orders":
            open_orders = [
                order
                for order in self.orders.values()
                if order.get("status") in {"new", "accepted", "partially_filled"}
            ]
            return _json(200, open_orders)
        if request.method == "GET" and path.startswith("/v2/orders/"):
            order_id = path.rsplit("/", 1)[-1]
            order = self.by_id.get(order_id)
            if order is None:
                return _json(404, {"message": "order not found"})
            return _json(200, order)
        if request.method == "DELETE" and path.startswith("/v2/orders/"):
            order_id = path.rsplit("/", 1)[-1]
            order = self.by_id.get(order_id)
            if order is None:
                return _json(404, {"message": "order not found"})
            order["status"] = "canceled"
            return HttpResponse(status_code=204, headers={}, body=b"")
        if request.method == "GET" and path == "/v2/positions":
            return _json(
                200,
                [
                    {
                        "symbol": "AAPL",
                        "qty": "1.5",
                        "market_value": "150.25",
                        "avg_entry_price": "100.10",
                    }
                ],
            )
        if request.method == "GET" and path == "/v2/account":
            return _json(
                200,
                {
                    "cash": "1000.50",
                    "equity": "1150.75",
                    "buying_power": "2000.00",
                },
            )
        return _json(404, {"message": "not found"})

    def _submit(self, request: HttpRequest) -> HttpResponse:
        assert request.body is not None
        payload = json.loads(request.body.decode("utf-8"))
        client_id = str(payload["client_order_id"])
        if client_id in self.orders:
            return _json(
                422,
                {"message": "client_order_id must be unique", "code": 42210000},
            )
        self.submit_count += 1
        order_id = f"ord-{self._next_id}"
        self._next_id += 1
        order = {
            "id": order_id,
            "client_order_id": client_id,
            "symbol": payload["symbol"],
            "side": payload["side"],
            "status": "accepted",
            "qty": payload["qty"],
            "filled_qty": "0",
            "filled_avg_price": None,
        }
        self.orders[client_id] = order
        self.by_id[order_id] = order
        return _json(200, order)


def _json(status: int, payload: object) -> HttpResponse:
    return HttpResponse(
        status_code=status,
        headers={"content-type": "application/json"},
        body=json.dumps(payload).encode("utf-8"),
    )
