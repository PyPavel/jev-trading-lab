"""Paper-only Alpaca adapter with fail-closed credentials and idempotent submit."""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Mapping
from typing import Final
from urllib.parse import quote, urlencode

from jev_trading_lab.broker.adapter import (
    MAX_CLIENT_ORDER_ID_LENGTH,
    Account,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerRejectReason,
    Fill,
    OrderRequest,
    OrderSide,
    OrderType,
    Position,
    micros_to_decimal_string,
    parse_decimal_string_to_micros,
    parse_price_string_to_micros,
    parse_quantity_string_to_micros,
    require_nonempty_str,
)
from jev_trading_lab.broker.credentials import (
    DEFAULT_KEY_ID_FILE as DEFAULT_KEY_ID_FILE,
)
from jev_trading_lab.broker.credentials import (
    DEFAULT_SECRET_FILE as DEFAULT_SECRET_FILE,
)
from jev_trading_lab.broker.credentials import KEY_ID_ENV as KEY_ID_ENV
from jev_trading_lab.broker.credentials import KEY_ID_FILE_ENV as KEY_ID_FILE_ENV
from jev_trading_lab.broker.credentials import SECRET_ENV as SECRET_ENV
from jev_trading_lab.broker.credentials import SECRET_FILE_ENV as SECRET_FILE_ENV
from jev_trading_lab.broker.credentials import AlpacaCredentials as AlpacaCredentials
from jev_trading_lab.broker.credentials import (
    load_alpaca_credentials as load_alpaca_credentials,
)
from jev_trading_lab.broker.http import (
    PAPER_BASE_URL,
    BrokerAuthError,
    BrokerConfigError,
    BrokerHttpError,
    BrokerProtocolError,
    BrokerRedirectError,
    BrokerTimeoutError,
    BrokerTransportError,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    RetryingHttpClient,
    RetryPolicy,
    SecureHttpTransport,
    validate_paper_base_url,
)
from jev_trading_lab.broker.jsonio import load_broker_json as load_broker_json

DEFAULT_LOOKUP_ATTEMPTS: Final[int] = 4
DEFAULT_LOOKUP_INITIAL_BACKOFF_SECONDS: Final[float] = 0.5
DEFAULT_LOOKUP_BACKOFF_MULTIPLIER: Final[float] = 2.0
DEFAULT_LOOKUP_MAX_BACKOFF_SECONDS: Final[float] = 1.0
_ORDERS_PATH: Final[str] = "/v2/orders"
_ORDER_BY_CLIENT_PATH: Final[str] = "/v2/orders:by_client_order_id"
_POSITIONS_PATH: Final[str] = "/v2/positions"
_ACCOUNT_PATH: Final[str] = "/v2/account"
_BROKER_ORDER_ID: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9_-]{1,128}")

_STATUS_MAP: Final[dict[str, BrokerOrderStatus]] = {
    "new": BrokerOrderStatus.NEW,
    "accepted": BrokerOrderStatus.ACCEPTED,
    "pending_new": BrokerOrderStatus.PENDING,
    "accepted_for_bidding": BrokerOrderStatus.PENDING,
    "pending_cancel": BrokerOrderStatus.PENDING,
    "pending_replace": BrokerOrderStatus.PENDING,
    "held": BrokerOrderStatus.PENDING,
    "partially_filled": BrokerOrderStatus.PARTIALLY_FILLED,
    "filled": BrokerOrderStatus.FILLED,
    "done_for_day": BrokerOrderStatus.PENDING,
    "canceled": BrokerOrderStatus.CANCELED,
    "cancelled": BrokerOrderStatus.CANCELED,
    "expired": BrokerOrderStatus.EXPIRED,
    "replaced": BrokerOrderStatus.REPLACED,
    "rejected": BrokerOrderStatus.REJECTED,
    "stopped": BrokerOrderStatus.PENDING,
    "suspended": BrokerOrderStatus.PENDING,
    "calculated": BrokerOrderStatus.PENDING,
}


class BrokerOrderAbsentError(BrokerHttpError):
    """Lookup after an uncertain submit found no order for ``client_order_id``."""

    def __init__(self, client_order_id: str) -> None:
        self.client_order_id = client_order_id
        super().__init__("broker order is absent")


class BrokerRejectError(BrokerHttpError):
    """A mapped 4xx broker reject. ``reason`` is an enum; body text is omitted."""

    def __init__(self, reason: BrokerRejectReason, *, status_code: int) -> None:
        self.reason = reason
        self.status_code = status_code
        super().__init__(f"broker rejected request: {reason.value}")


def _require_broker_order_id(value: object) -> str:
    checked = require_nonempty_str(value, name="broker_order_id", max_length=128)
    if _BROKER_ORDER_ID.fullmatch(checked) is None:
        raise ValueError("broker_order_id is invalid")
    return checked


def map_reject_reason(status_code: int, payload: object) -> BrokerRejectReason:
    if status_code == 401:
        return BrokerRejectReason.UNAUTHORIZED
    if status_code == 404:
        return BrokerRejectReason.NOT_FOUND
    if status_code == 429:
        return BrokerRejectReason.RATE_LIMITED
    message = ""
    code: object = None
    if isinstance(payload, Mapping):
        raw_message = payload.get("message")
        if type(raw_message) is str:
            message = raw_message.casefold()
        code = payload.get("code")
    if "client_order_id" in message and (
        "unique" in message or "duplicate" in message or "already" in message
    ):
        return BrokerRejectReason.DUPLICATE_CLIENT_ORDER_ID
    if "insufficient" in message and (
        "buying power" in message or "qty" in message or "balance" in message
    ):
        return BrokerRejectReason.INSUFFICIENT_BUYING_POWER
    if "market is closed" in message or "market closed" in message:
        return BrokerRejectReason.MARKET_CLOSED
    if status_code == 403:
        return BrokerRejectReason.FORBIDDEN
    if status_code in {400, 422} or code in {40010001, 42210000}:
        return BrokerRejectReason.INVALID_ORDER
    if status_code >= 500:
        return BrokerRejectReason.BROKER_UNAVAILABLE
    return BrokerRejectReason.UNKNOWN


def _require_mapping(value: object, *, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise BrokerProtocolError(f"{label} must be a JSON object")
    return value


def _optional_decimal_micros(
    payload: Mapping[str, object],
    key: str,
    *,
    allow_negative: bool = False,
    price: bool = False,
    quantity: bool = False,
) -> int | None:
    raw = payload.get(key)
    if raw is None or raw == "":
        return None
    return _parse_micros(
        raw, name=key, allow_negative=allow_negative, price=price, quantity=quantity
    )


def _required_decimal_micros(
    payload: Mapping[str, object],
    key: str,
    *,
    allow_negative: bool = False,
    price: bool = False,
    quantity: bool = False,
) -> int:
    raw = payload.get(key)
    if raw is None:
        raise BrokerProtocolError(f"{key} is missing")
    return _parse_micros(
        raw, name=key, allow_negative=allow_negative, price=price, quantity=quantity
    )


def _parse_micros(
    raw: object,
    *,
    name: str,
    allow_negative: bool,
    price: bool,
    quantity: bool,
) -> int:
    try:
        if quantity:
            return parse_quantity_string_to_micros(
                raw, name=name, allow_negative=allow_negative
            )
        if price:
            return parse_price_string_to_micros(
                raw, name=name, allow_negative=allow_negative
            )
        return parse_decimal_string_to_micros(
            raw, name=name, allow_negative=allow_negative
        )
    except (TypeError, ValueError) as error:
        raise BrokerProtocolError(f"{name} is invalid") from error


def require_order_matches_request(order: BrokerOrder, request: OrderRequest) -> None:
    """Fail closed when a broker order is not the submitted request."""
    if (
        order.client_order_id != request.client_order_id
        or order.symbol != request.symbol
        or order.side is not request.side
        or order.quantity_micros != request.quantity_micros
    ):
        raise BrokerProtocolError("broker order does not match request")


def parse_broker_order(payload: object) -> BrokerOrder:
    data = _require_mapping(payload, label="order")
    broker_order_id = data.get("id")
    client_order_id = data.get("client_order_id")
    symbol = data.get("symbol")
    side_raw = data.get("side")
    status_raw = data.get("status")
    if type(broker_order_id) is not str or type(client_order_id) is not str:
        raise BrokerProtocolError("order identity is invalid")
    if (
        type(symbol) is not str
        or type(side_raw) is not str
        or type(status_raw) is not str
    ):
        raise BrokerProtocolError("order fields are invalid")
    side = OrderSide.BUY if side_raw.casefold() == "buy" else None
    if side_raw.casefold() == "sell":
        side = OrderSide.SELL
    if side is None:
        raise BrokerProtocolError("order side is invalid")
    status = _STATUS_MAP.get(status_raw.casefold())
    if status is None:
        raise BrokerProtocolError("order status is invalid")
    quantity = _required_decimal_micros(data, "qty", quantity=True)
    filled = _optional_decimal_micros(data, "filled_qty", quantity=True) or 0
    avg = _optional_decimal_micros(data, "filled_avg_price", price=True)
    fills: tuple[Fill, ...] = ()
    if filled > 0:
        if avg is None:
            raise BrokerProtocolError("filled_avg_price is missing")
        fills = (Fill(quantity_micros=filled, price_micros=avg),)
    reject_reason = None
    if status is BrokerOrderStatus.REJECTED:
        reject_reason = map_reject_reason(422, data)
    try:
        return BrokerOrder(
            broker_order_id=broker_order_id,
            client_order_id=client_order_id,
            symbol=symbol,
            side=side,
            status=status,
            quantity_micros=quantity,
            filled_quantity_micros=filled,
            avg_fill_price_micros=avg,
            fills=fills,
            reject_reason=reject_reason,
        )
    except (TypeError, ValueError) as error:
        raise BrokerProtocolError("order payload is invalid") from error


def parse_position(payload: object) -> Position:
    data = _require_mapping(payload, label="position")
    symbol = data.get("symbol")
    if type(symbol) is not str:
        raise BrokerProtocolError("position symbol is invalid")
    try:
        return Position(
            symbol=symbol,
            quantity_micros=_required_decimal_micros(
                data, "qty", allow_negative=True, quantity=True
            ),
            market_value_micros=_required_decimal_micros(
                data, "market_value", allow_negative=True
            ),
            avg_entry_price_micros=_required_decimal_micros(
                data, "avg_entry_price", price=True
            ),
        )
    except (TypeError, ValueError) as error:
        raise BrokerProtocolError("position payload is invalid") from error


def parse_account(payload: object) -> Account:
    data = _require_mapping(payload, label="account")
    try:
        return Account(
            cash_micros=_required_decimal_micros(data, "cash", allow_negative=True),
            equity_micros=_required_decimal_micros(data, "equity", allow_negative=True),
            buying_power_micros=_required_decimal_micros(
                data, "buying_power", allow_negative=True
            ),
        )
    except (TypeError, ValueError) as error:
        raise BrokerProtocolError("account payload is invalid") from error


class AlpacaPaperAdapter:
    """Paper-only Alpaca REST adapter. Live hosts cannot be enabled."""

    def __init__(
        self,
        *,
        base_url: str = PAPER_BASE_URL,
        transport: HttpTransport | None = None,
        credentials: AlpacaCredentials | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        timeout_seconds: float = 10.0,
        environ: Mapping[str, str] | None = None,
        lookup_attempts: int = DEFAULT_LOOKUP_ATTEMPTS,
        lookup_initial_backoff_seconds: float = DEFAULT_LOOKUP_INITIAL_BACKOFF_SECONDS,
        lookup_backoff_multiplier: float = DEFAULT_LOOKUP_BACKOFF_MULTIPLIER,
        lookup_max_backoff_seconds: float = DEFAULT_LOOKUP_MAX_BACKOFF_SECONDS,
    ) -> None:
        self._base_url = validate_paper_base_url(base_url)
        if credentials is None:
            credentials = load_alpaca_credentials(environ)
        elif not isinstance(credentials, AlpacaCredentials):
            raise BrokerConfigError("credentials are invalid")
        self._credentials = credentials
        inner = (
            transport
            if transport is not None
            else SecureHttpTransport(timeout_seconds=timeout_seconds)
        )
        if type(lookup_attempts) is not int or not 1 <= lookup_attempts <= 8:
            raise BrokerConfigError("lookup_attempts must be an int in 1..8")
        if (
            lookup_initial_backoff_seconds <= 0
            or lookup_backoff_multiplier < 1
            or lookup_max_backoff_seconds < lookup_initial_backoff_seconds
        ):
            raise BrokerConfigError("lookup backoff bounds are invalid")
        sleeper = time.sleep if sleep_fn is None else sleep_fn
        self._sleep = sleeper
        self._lookup_attempts = lookup_attempts
        self._lookup_initial_backoff_seconds = lookup_initial_backoff_seconds
        self._lookup_backoff_multiplier = lookup_backoff_multiplier
        self._lookup_max_backoff_seconds = lookup_max_backoff_seconds
        self._client = RetryingHttpClient(
            inner, retry_policy=retry_policy, sleep_fn=sleeper
        )

    def __repr__(self) -> str:
        return "AlpacaPaperAdapter(paper=True)"

    def submit_order(self, request: OrderRequest) -> BrokerOrder:
        if not isinstance(request, OrderRequest):
            raise TypeError("request must be an OrderRequest")
        body = {
            "symbol": request.symbol,
            "qty": micros_to_decimal_string(request.quantity_micros),
            "side": request.side.value.lower(),
            "type": request.order_type.value.lower(),
            "time_in_force": request.time_in_force.value.lower(),
            "client_order_id": request.client_order_id,
        }
        if request.order_type is OrderType.LIMIT:
            assert request.limit_price_micros is not None
            body["limit_price"] = micros_to_decimal_string(request.limit_price_micros)
        encoded = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
        try:
            response = self._send(
                "POST",
                _ORDERS_PATH,
                body=encoded,
                retry=False,
            )
        except (BrokerTimeoutError, BrokerTransportError):
            return self._lookup_after_uncertain_submit(request)
        if response.status_code == 429 or response.status_code >= 500:
            return self._lookup_after_uncertain_submit(request)
        if response.status_code in {409, 422}:
            payload = self._decode_optional(response.body)
            reason = map_reject_reason(response.status_code, payload)
            if reason is BrokerRejectReason.DUPLICATE_CLIENT_ORDER_ID:
                return self._lookup_after_uncertain_submit(request)
            raise BrokerRejectError(reason, status_code=response.status_code)
        order = self._order_from_response(response)
        require_order_matches_request(order, request)
        return order

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        checked = require_nonempty_str(
            client_order_id,
            name="client_order_id",
            max_length=MAX_CLIENT_ORDER_ID_LENGTH,
        )
        query = urlencode({"client_order_id": checked})
        response = self._send("GET", f"{_ORDER_BY_CLIENT_PATH}?{query}")
        return self._order_from_response(response)

    def list_open_orders(self) -> tuple[BrokerOrder, ...]:
        query = urlencode({"status": "open"})
        response = self._send("GET", f"{_ORDERS_PATH}?{query}")
        payload = self._success_json(response)
        if type(payload) is not list:
            raise BrokerProtocolError("open orders must be a JSON array")
        return tuple(parse_broker_order(item) for item in payload)

    def list_positions(self) -> tuple[Position, ...]:
        response = self._send("GET", _POSITIONS_PATH)
        payload = self._success_json(response)
        if type(payload) is not list:
            raise BrokerProtocolError("positions must be a JSON array")
        return tuple(parse_position(item) for item in payload)

    def get_account(self) -> Account:
        response = self._send("GET", _ACCOUNT_PATH)
        return parse_account(self._success_json(response))

    def cancel_order(self, broker_order_id: str) -> BrokerOrder:
        checked = _require_broker_order_id(broker_order_id)
        encoded = quote(checked, safe="")
        response = self._send("DELETE", f"{_ORDERS_PATH}/{encoded}")
        if 200 <= response.status_code < 300 and not response.body:
            follow = self._send("GET", f"{_ORDERS_PATH}/{encoded}")
            return self._order_from_response(follow)
        return self._order_from_response(response)

    def _lookup_delay(self, retry_index: int) -> float:
        return min(
            self._lookup_max_backoff_seconds,
            self._lookup_initial_backoff_seconds
            * (self._lookup_backoff_multiplier**retry_index),
        )

    def _lookup_after_uncertain_submit(self, request: OrderRequest) -> BrokerOrder:
        for attempt in range(self._lookup_attempts):
            try:
                order = self.get_order_by_client_id(request.client_order_id)
            except BrokerRejectError as error:
                if error.reason is not BrokerRejectReason.NOT_FOUND:
                    raise
                if attempt + 1 >= self._lookup_attempts:
                    raise BrokerOrderAbsentError(request.client_order_id) from None
                self._sleep(self._lookup_delay(attempt))
                continue
            require_order_matches_request(order, request)
            return order
        raise BrokerOrderAbsentError(request.client_order_id)

    def _order_from_response(self, response: HttpResponse) -> BrokerOrder:
        return parse_broker_order(self._success_json(response))

    def _success_json(self, response: HttpResponse) -> object:
        if 200 <= response.status_code < 300:
            if not response.body:
                raise BrokerProtocolError("broker response body is empty")
            return load_broker_json(response.body)
        payload = self._decode_optional(response.body)
        if response.status_code == 401:
            raise BrokerAuthError("broker authentication failed")
        raise BrokerRejectError(
            map_reject_reason(response.status_code, payload),
            status_code=response.status_code,
        )

    def _decode_optional(self, body: bytes) -> object:
        if not body:
            return {}
        try:
            return load_broker_json(body)
        except BrokerProtocolError:
            return {}

    def _send(
        self,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        retry: bool = True,
    ) -> HttpResponse:
        headers = {
            "Accept": "application/json",
            "APCA-API-KEY-ID": self._credentials.key_id,
            "APCA-API-SECRET-KEY": self._credentials.secret_key,
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        request = HttpRequest(
            method=method,
            url=f"{self._base_url}{path}",
            headers=headers,
            body=body,
        )
        try:
            return self._client.request(request, retry=retry)
        except BrokerAuthError:
            raise
        except BrokerTimeoutError:
            raise
        except BrokerTransportError:
            raise
        except BrokerRedirectError:
            raise
        except BrokerHttpError:
            raise
