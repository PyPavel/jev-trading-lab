"""Paper-only Alpaca adapter with fail-closed credentials and idempotent submit."""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlencode

from jev_trading_lab.broker.adapter import (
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
    require_nonempty_str,
)
from jev_trading_lab.broker.http import (
    PAPER_BASE_URL,
    BrokerAuthError,
    BrokerConfigError,
    BrokerHttpError,
    BrokerProtocolError,
    BrokerTimeoutError,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    RetryingHttpClient,
    RetryPolicy,
    SecureHttpTransport,
    validate_paper_base_url,
)

KEY_ID_ENV: Final[str] = "ALPACA_API_KEY_ID"
SECRET_ENV: Final[str] = "ALPACA_API_SECRET_KEY"
KEY_ID_FILE_ENV: Final[str] = "ALPACA_API_KEY_ID_FILE"
SECRET_FILE_ENV: Final[str] = "ALPACA_API_SECRET_KEY_FILE"
DEFAULT_KEY_ID_FILE: Final[str] = "/run/secrets/alpaca_api_key_id"
DEFAULT_SECRET_FILE: Final[str] = "/run/secrets/alpaca_api_secret_key"
MAX_SECRET_BYTES: Final[int] = 4096
_ORDERS_PATH: Final[str] = "/v2/orders"
_ORDER_BY_CLIENT_PATH: Final[str] = "/v2/orders:by_client_order_id"
_POSITIONS_PATH: Final[str] = "/v2/positions"
_ACCOUNT_PATH: Final[str] = "/v2/account"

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
    "done_for_day": BrokerOrderStatus.EXPIRED,
    "canceled": BrokerOrderStatus.CANCELED,
    "cancelled": BrokerOrderStatus.CANCELED,
    "expired": BrokerOrderStatus.EXPIRED,
    "replaced": BrokerOrderStatus.REPLACED,
    "rejected": BrokerOrderStatus.REJECTED,
    "stopped": BrokerOrderStatus.UNKNOWN,
    "suspended": BrokerOrderStatus.UNKNOWN,
    "calculated": BrokerOrderStatus.UNKNOWN,
}


class BrokerRejectError(BrokerHttpError):
    """A mapped 4xx broker reject. ``reason`` is an enum; body text is omitted."""

    def __init__(self, reason: BrokerRejectReason, *, status_code: int) -> None:
        self.reason = reason
        self.status_code = status_code
        super().__init__(f"broker rejected request: {reason.value}")


@dataclass(frozen=True, slots=True)
class AlpacaCredentials:
    """API key id and secret. Values are omitted from ``repr``."""

    key_id: str = field(repr=False)
    secret_key: str = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.key_id) is not str or type(self.secret_key) is not str:
            raise BrokerConfigError("ALPACA_API_KEY_ID is invalid")
        if self.key_id.strip() == "" or self.secret_key.strip() == "":
            raise BrokerConfigError("ALPACA_API_KEY_ID is missing")
        if (
            self.key_id != self.key_id.strip()
            or self.secret_key != self.secret_key.strip()
        ):
            raise BrokerConfigError("ALPACA_API_KEY_ID is invalid")


def _credential_error(variable: str, *, missing: bool = False) -> BrokerConfigError:
    if missing:
        return BrokerConfigError(f"{variable} is missing")
    return BrokerConfigError(f"{variable} is invalid")


def _read_secret_file(path: str, *, variable: str) -> str:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise _credential_error(variable) from None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_nlink != 1
            or metadata.st_size <= 0
            or metadata.st_size > MAX_SECRET_BYTES
        ):
            raise _credential_error(variable)
        raw = os.read(descriptor, MAX_SECRET_BYTES + 1)
    except BrokerConfigError:
        raise
    except OSError:
        raise _credential_error(variable) from None
    finally:
        os.close(descriptor)
    if len(raw) != metadata.st_size:
        raise _credential_error(variable)
    if raw.endswith(b"\n"):
        raw = raw[:-1]
        if raw.endswith(b"\r"):
            raw = raw[:-1]
    if not raw or b"\n" in raw or b"\r" in raw or b"\x00" in raw:
        raise _credential_error(variable)
    try:
        value = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise _credential_error(variable) from None
    if value.strip() == "" or value != value.strip():
        raise _credential_error(variable)
    return value


def _path_exists(path: str) -> bool:
    try:
        os.lstat(path)
    except OSError:
        return False
    return True


def _load_one_secret(
    *,
    file_variable: str,
    value_variable: str,
    default_path: str,
    environ: Mapping[str, str],
) -> str:
    file_override = environ.get(file_variable)
    if file_override is not None:
        if type(file_override) is not str or file_override.strip() == "":
            raise _credential_error(file_variable)
        return _read_secret_file(file_override, variable=file_variable)
    if _path_exists(default_path):
        return _read_secret_file(default_path, variable=file_variable)
    raw = environ.get(value_variable)
    if raw is None or raw == "":
        raise _credential_error(value_variable, missing=True)
    if type(raw) is not str or raw != raw.strip():
        raise _credential_error(value_variable)
    return raw


def load_alpaca_credentials(
    environ: Mapping[str, str] | None = None,
) -> AlpacaCredentials:
    """Load paper credentials from Docker secret files, then env names.

    Errors name the variable only. Secret values and file contents never appear.
    """
    source = os.environ if environ is None else environ
    key_id = _load_one_secret(
        file_variable=KEY_ID_FILE_ENV,
        value_variable=KEY_ID_ENV,
        default_path=DEFAULT_KEY_ID_FILE,
        environ=source,
    )
    secret = _load_one_secret(
        file_variable=SECRET_FILE_ENV,
        value_variable=SECRET_ENV,
        default_path=DEFAULT_SECRET_FILE,
        environ=source,
    )
    return AlpacaCredentials(key_id=key_id, secret_key=secret)


def _reject_json_constant(token: str) -> object:
    raise BrokerProtocolError("broker JSON constant is forbidden")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise BrokerProtocolError("broker JSON contains a duplicate key")
        result[key] = value
    return result


def load_broker_json(raw: bytes) -> object:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise BrokerProtocolError("broker response is not UTF-8") from error
    try:
        return json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except BrokerProtocolError:
        raise
    except json.JSONDecodeError as error:
        raise BrokerProtocolError("broker response is not valid JSON") from error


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
    payload: Mapping[str, object], key: str, *, allow_negative: bool = False
) -> int | None:
    raw = payload.get(key)
    if raw is None or raw == "":
        return None
    return parse_decimal_string_to_micros(raw, name=key, allow_negative=allow_negative)


def _required_decimal_micros(
    payload: Mapping[str, object],
    key: str,
    *,
    allow_negative: bool = False,
) -> int:
    raw = payload.get(key)
    if raw is None:
        raise BrokerProtocolError(f"{key} is missing")
    return parse_decimal_string_to_micros(raw, name=key, allow_negative=allow_negative)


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
    status = _STATUS_MAP.get(status_raw.casefold(), BrokerOrderStatus.UNKNOWN)
    quantity = _required_decimal_micros(data, "qty")
    filled = _optional_decimal_micros(data, "filled_qty") or 0
    avg = _optional_decimal_micros(data, "filled_avg_price")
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
            quantity_micros=_required_decimal_micros(data, "qty", allow_negative=True),
            market_value_micros=_required_decimal_micros(
                data, "market_value", allow_negative=True
            ),
            avg_entry_price_micros=_required_decimal_micros(data, "avg_entry_price"),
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
        sleeper = (lambda _seconds: None) if sleep_fn is None else sleep_fn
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
                retry_timeouts=False,
            )
        except BrokerTimeoutError:
            return self._lookup_after_uncertain_submit(request.client_order_id)
        if response.status_code in {409, 422}:
            payload = self._decode_optional(response.body)
            reason = map_reject_reason(response.status_code, payload)
            if reason is BrokerRejectReason.DUPLICATE_CLIENT_ORDER_ID:
                return self.get_order_by_client_id(request.client_order_id)
            raise BrokerRejectError(reason, status_code=response.status_code)
        return self._order_from_response(response)

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder:
        checked = require_nonempty_str(client_order_id, name="client_order_id")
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
        checked = require_nonempty_str(broker_order_id, name="broker_order_id")
        response = self._send("DELETE", f"{_ORDERS_PATH}/{checked}")
        if 200 <= response.status_code < 300 and not response.body:
            follow = self._send("GET", f"{_ORDERS_PATH}/{checked}")
            return self._order_from_response(follow)
        return self._order_from_response(response)

    def _lookup_after_uncertain_submit(self, client_order_id: str) -> BrokerOrder:
        try:
            return self.get_order_by_client_id(client_order_id)
        except BrokerRejectError as error:
            if error.reason is BrokerRejectReason.NOT_FOUND:
                raise BrokerTimeoutError(
                    "broker submit timed out before confirmation"
                ) from None
            raise
        except BrokerHttpError:
            raise BrokerTimeoutError(
                "broker submit timed out before confirmation"
            ) from None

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
        retry_timeouts: bool = True,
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
            return self._client.request(request, retry_timeouts=retry_timeouts)
        except BrokerAuthError:
            raise
        except BrokerTimeoutError:
            raise
        except BrokerHttpError:
            raise
