"""Read-only Alpaca IEX quote provider for the paper loop.

GET only against ``https://data.alpaca.markets``. Order and account endpoints
are unreachable from this module. Yahoo remains an explicit fallback.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation
from typing import Final, NoReturn
from urllib.parse import quote, urlencode

from jev_trading_lab.broker.adapter import normalize_symbol
from jev_trading_lab.broker.credentials import (
    DEFAULT_KEY_ID_FILE,
    DEFAULT_SECRET_FILE,
    KEY_ID_FILE_ENV,
    SECRET_FILE_ENV,
    AlpacaCredentials,
    load_alpaca_credentials,
)
from jev_trading_lab.broker.data_transport import (
    DATA_BASE_URL,
    BrokerAuthError,
    BrokerConfigError,
    BrokerHttpError,
    BrokerProtocolError,
    BrokerRedirectError,
    HttpRequest,
    HttpResponse,
    HttpTransport,
    RetryingHttpClient,
    RetryPolicy,
    make_data_transport,
    validate_broker_request_path,
    validate_data_base_url,
)
from jev_trading_lab.broker.jsonio import load_broker_json
from jev_trading_lab.risk.contracts import MAX_FUTURE_SKEW_US, QuoteSnapshot
from jev_trading_lab.stocks.slice import Quote, QuoteRejected

QUOTE_PROVIDER_ENV: Final[str] = "JEV_QUOTE_PROVIDER"
DEFAULT_QUOTE_PROVIDER: Final[str] = "alpaca"
YAHOO_QUOTE_PROVIDER: Final[str] = "yahoo"
ALPACA_IEX_SOURCE: Final[str] = "alpaca_iex"
IEX_FEED: Final[str] = "iex"
_MICROS: Final[int] = 1_000_000
_MAX_PRICE: Final[Decimal] = Decimal("1000000")
_SENTINEL_TIMESTAMP: Final[datetime] = datetime(1, 1, 1, tzinfo=UTC)
_FUTURE_SKEW: Final[timedelta] = timedelta(microseconds=MAX_FUTURE_SKEW_US)
_ALLOWED_PROVIDERS: Final[frozenset[str]] = frozenset(
    {DEFAULT_QUOTE_PROVIDER, YAHOO_QUOTE_PROVIDER}
)
_LOGGER = logging.getLogger(__name__)
Clock = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _path_exists(path: str) -> bool:
    try:
        os.lstat(path)
    except OSError:
        return False
    return True


def load_quote_credentials(
    environ: Mapping[str, str] | None = None,
) -> AlpacaCredentials:
    """Load Alpaca keys from secret files only. Raw env values are refused."""
    source = os.environ if environ is None else environ
    key_file = source.get(KEY_ID_FILE_ENV)
    secret_file = source.get(SECRET_FILE_ENV)
    key_ready = (type(key_file) is str and key_file.strip() != "") or _path_exists(
        DEFAULT_KEY_ID_FILE
    )
    secret_ready = (
        type(secret_file) is str and secret_file.strip() != ""
    ) or _path_exists(DEFAULT_SECRET_FILE)
    if not key_ready:
        raise BrokerConfigError(f"{KEY_ID_FILE_ENV} is missing")
    if not secret_ready:
        raise BrokerConfigError(f"{SECRET_FILE_ENV} is missing")
    file_environ = dict(source)
    if KEY_ID_FILE_ENV not in file_environ and _path_exists(DEFAULT_KEY_ID_FILE):
        file_environ[KEY_ID_FILE_ENV] = DEFAULT_KEY_ID_FILE
    if SECRET_FILE_ENV not in file_environ and _path_exists(DEFAULT_SECRET_FILE):
        file_environ[SECRET_FILE_ENV] = DEFAULT_SECRET_FILE
    return load_alpaca_credentials(file_environ)


def resolve_quote_provider(
    environ: Mapping[str, str] | None = None,
    *,
    explicit: str | None = None,
) -> str:
    """Return the paper-loop quote provider. Default Alpaca; Yahoo is explicit."""
    if explicit is not None:
        raw = explicit
    else:
        source = os.environ if environ is None else environ
        raw = source.get(QUOTE_PROVIDER_ENV, DEFAULT_QUOTE_PROVIDER)
    if type(raw) is not str or raw == "" or raw != raw.strip():
        raise ValueError(f"{QUOTE_PROVIDER_ENV} is invalid")
    if raw not in _ALLOWED_PROVIDERS:
        raise ValueError(f"{QUOTE_PROVIDER_ENV} is invalid")
    return raw


def _reject(symbol: str, reason: str) -> NoReturn:
    raise QuoteRejected(symbol, [reason])


def _parse_utc_timestamp(symbol: str, value: object) -> datetime:
    if value is None or value == "":
        _reject(symbol, "missing_timestamp")
    if type(value) is not str:
        _reject(symbol, "invalid_timestamp")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except (ValueError, OverflowError, OSError):
        _reject(symbol, "invalid_timestamp")
    try:
        offset = parsed.utcoffset()
    except (OverflowError, OSError, ValueError):
        _reject(symbol, "invalid_timestamp")
    if parsed.tzinfo is None or offset is None:
        _reject(symbol, "naive_timestamp")
    try:
        aware = parsed.astimezone(UTC)
    except (OverflowError, OSError, ValueError):
        _reject(symbol, "invalid_timestamp")
    if aware.utcoffset() != timedelta(0):
        _reject(symbol, "invalid_timestamp")
    if aware == _SENTINEL_TIMESTAMP:
        _reject(symbol, "sentinel_timestamp")
    return aware


def _is_empty_book_price(value: object) -> bool:
    if value is None or value == "":
        return True
    try:
        parsed = _price_decimal(value)
    except ValueError:
        return True
    return parsed <= 0


def _price_decimal(value: object) -> Decimal:
    if type(value) is bool or value is None:
        raise ValueError("price is invalid")
    if type(value) is Decimal:
        parsed = value
    elif type(value) is int:
        parsed = Decimal(value)
    elif type(value) is str:
        if value == "" or value != value.strip() or "e" in value.casefold():
            raise ValueError("price is invalid")
        try:
            parsed = Decimal(value)
        except InvalidOperation as error:
            raise ValueError("price is invalid") from error
    elif type(value) is float:
        raise ValueError("price is invalid")
    else:
        raise ValueError("price is invalid")
    if not parsed.is_finite():
        raise ValueError("price is invalid")
    return parsed


def _price_to_micros(symbol: str, value: object) -> int:
    try:
        parsed = _price_decimal(value)
    except ValueError:
        _reject(symbol, "zero_quote")
    if parsed <= 0 or parsed > _MAX_PRICE:
        _reject(symbol, "zero_quote")
    micros = int((parsed * _MICROS).to_integral_value(rounding=ROUND_HALF_EVEN))
    if micros <= 0:
        _reject(symbol, "zero_quote")
    return micros


def _require_mapping(value: object, *, label: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise BrokerProtocolError(f"{label} must be a JSON object")
    return value


def _response_symbol(payload: Mapping[str, object], *, label: str) -> str:
    raw = payload.get("symbol")
    if type(raw) is not str or raw == "":
        raise BrokerProtocolError(f"{label} symbol is missing")
    try:
        return normalize_symbol(raw)
    except (TypeError, ValueError) as error:
        raise BrokerProtocolError(f"{label} symbol is invalid") from error


def _clock_now(clock: Clock) -> datetime:
    now = clock()
    if type(now) is not datetime:
        raise ValueError("clock must return a datetime")
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("clock must return a timezone-aware datetime")
    aware = now.astimezone(UTC)
    if aware.utcoffset() != timedelta(0):
        raise ValueError("clock must return a UTC datetime")
    return aware


def _reject_future_timestamp(symbol: str, stamp: datetime, now: datetime) -> None:
    if stamp > now + _FUTURE_SKEW:
        _reject(symbol, "future")


def _effective_quote_ts(quote_ts: datetime, trade_ts: datetime) -> datetime:
    return min(quote_ts, trade_ts)


def parse_latest_quote_and_trade(
    symbol: str,
    quote_payload: object,
    trade_payload: object,
    *,
    clock: Clock = _utc_now,
) -> Quote:
    """Build a last-trade ``Quote`` after validating the IEX book and timestamps."""
    checked = _checked_symbol(symbol)
    now = _clock_now(clock)
    quote_root = _require_mapping(quote_payload, label="quote")
    trade_root = _require_mapping(trade_payload, label="trade")
    quote_symbol = _response_symbol(quote_root, label="quote")
    trade_symbol = _response_symbol(trade_root, label="trade")
    if quote_symbol != checked or trade_symbol != checked:
        raise BrokerProtocolError("quote symbol does not match request")
    quote_body = quote_root.get("quote")
    trade_body = trade_root.get("trade")
    if not isinstance(quote_body, Mapping) or not isinstance(trade_body, Mapping):
        _reject(checked, "empty_quote")
    quote_ts_raw = quote_body.get("t")
    if (
        quote_ts_raw is None
        or quote_ts_raw == ""
        or _is_empty_book_price(quote_body.get("bp"))
        or _is_empty_book_price(quote_body.get("ap"))
    ):
        _reject(checked, "empty_quote")
    quote_ts = _parse_utc_timestamp(checked, quote_ts_raw)
    trade_ts = _parse_utc_timestamp(checked, trade_body.get("t"))
    _reject_future_timestamp(checked, quote_ts, now)
    _reject_future_timestamp(checked, trade_ts, now)
    bid = _price_to_micros(checked, quote_body.get("bp"))
    ask = _price_to_micros(checked, quote_body.get("ap"))
    if bid > ask:
        _reject(checked, "crossed_quote")
    price = _price_to_micros(checked, trade_body.get("p"))
    ts_utc = _effective_quote_ts(quote_ts, trade_ts)
    return Quote(
        price=price,
        ts_utc=ts_utc,
        source=ALPACA_IEX_SOURCE,
        symbol=checked,
    )


def quote_to_snapshot(symbol: str, quote: Quote) -> QuoteSnapshot:
    """Convert a provider quote into the risk-layer snapshot contract."""
    if not isinstance(quote, Quote):
        raise TypeError("quote must be a Quote")
    checked = _checked_symbol(symbol)
    if type(quote.symbol) is not str or quote.symbol == "":
        raise BrokerProtocolError("quote symbol is missing")
    if _checked_symbol(quote.symbol) != checked:
        raise BrokerProtocolError("quote symbol does not match request")
    return QuoteSnapshot.from_datetime(
        symbol=checked,
        price_micros=quote.price,
        quote_ts_utc=quote.ts_utc,
        source=quote.source,
    )


def _checked_symbol(symbol: object) -> str:
    try:
        checked = normalize_symbol(symbol)
    except (TypeError, ValueError) as error:
        raise BrokerConfigError("broker request path is invalid") from error
    if any(ch in checked for ch in "/\\%?#"):
        raise BrokerConfigError("broker request path is invalid")
    if not checked.replace(".", "").isalnum():
        raise BrokerConfigError("broker request path is invalid")
    return checked


class AlpacaQuoteProvider:
    """Paper-default IEX quote reader. Live trading hosts cannot be enabled."""

    def __init__(
        self,
        *,
        base_url: str = DATA_BASE_URL,
        transport: HttpTransport | None = None,
        credentials: AlpacaCredentials | None = None,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        timeout_seconds: float = 10.0,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._base_url = validate_data_base_url(base_url)
        if credentials is None:
            credentials = load_quote_credentials(environ)
        elif not isinstance(credentials, AlpacaCredentials):
            raise BrokerConfigError("credentials are invalid")
        self._credentials = credentials
        inner = (
            transport
            if transport is not None
            else make_data_transport(timeout_seconds=timeout_seconds)
        )
        sleeper = time.sleep if sleep_fn is None else sleep_fn
        self._client = RetryingHttpClient(
            inner, retry_policy=retry_policy, sleep_fn=sleeper
        )

    def __repr__(self) -> str:
        return "AlpacaQuoteProvider(feed=iex, paper=True)"

    def get_quote(self, symbol: str, *, clock: Clock = _utc_now) -> Quote:
        checked = _checked_symbol(symbol)
        quote_payload = self._get_json(
            f"/v2/stocks/{quote(checked, safe='')}/quotes/latest"
        )
        trade_payload = self._get_json(
            f"/v2/stocks/{quote(checked, safe='')}/trades/latest"
        )
        return parse_latest_quote_and_trade(
            checked, quote_payload, trade_payload, clock=clock
        )

    def _get_json(self, path: str) -> object:
        query = urlencode({"feed": IEX_FEED})
        validate_broker_request_path(path, query)
        headers = {
            "Accept": "application/json",
            "APCA-API-KEY-ID": self._credentials.key_id,
            "APCA-API-SECRET-KEY": self._credentials.secret_key,
        }
        request = HttpRequest(
            method="GET",
            url=f"{self._base_url}{path}?{query}",
            headers=headers,
        )
        try:
            response = self._client.request(request, retry=True)
        except BrokerAuthError:
            raise
        except BrokerRedirectError:
            raise
        except BrokerHttpError:
            raise
        return self._success_json(response)

    def _success_json(self, response: HttpResponse) -> object:
        if 200 <= response.status_code < 300:
            if not response.body:
                raise BrokerProtocolError("broker response body is empty")
            return load_broker_json(response.body, parse_float=Decimal)
        if response.status_code == 401:
            raise BrokerAuthError("broker authentication failed")
        raise BrokerHttpError("alpaca market data request failed")


def _fetch_alpaca_quote(
    symbol: str,
    *,
    environ: Mapping[str, str] | None = None,
    transport: HttpTransport | None = None,
    credentials: AlpacaCredentials | None = None,
    clock: Clock = _utc_now,
) -> Quote:
    provider = AlpacaQuoteProvider(
        transport=transport,
        credentials=credentials,
        environ=environ,
    )
    return provider.get_quote(symbol, clock=clock)


def _fetch_yahoo_quote(symbol: str, *, clock: Clock = _utc_now) -> Quote:
    from jev_trading_lab.stocks.slice import _fetch_quote

    _clock_now(clock)
    snapshot = _fetch_quote(symbol, clock=clock)
    stamp = snapshot["timestamp"]
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return Quote(
        price=snapshot["price_micros"],
        ts_utc=parsed.astimezone(UTC),
        source="yahoo_chart_v8.regularMarket",
        symbol=_checked_symbol(symbol),
    )


def fetch_paper_quote(
    symbol: str,
    *,
    environ: Mapping[str, str] | None = None,
    provider: str | None = None,
    transport: HttpTransport | None = None,
    credentials: AlpacaCredentials | None = None,
    clock: Clock = _utc_now,
) -> Quote:
    """Fetch one paper-loop quote. Alpaca is default; Yahoo requires explicit config."""
    selected = resolve_quote_provider(environ, explicit=provider)
    if selected == YAHOO_QUOTE_PROVIDER:
        return _fetch_yahoo_quote(symbol, clock=clock)
    return _fetch_alpaca_quote(
        symbol,
        environ=environ,
        transport=transport,
        credentials=credentials,
        clock=clock,
    )


def _log_snapshot_reject(symbol: str, reason: str) -> None:
    _LOGGER.info("paper quote snapshot rejected: %s %s", symbol, reason)


def fetch_paper_snapshot(
    symbol: str,
    *,
    environ: Mapping[str, str] | None = None,
    clock: Clock = _utc_now,
) -> QuoteSnapshot | None:
    """Return a risk snapshot, or ``None`` when the quote is missing."""
    try:
        quote = fetch_paper_quote(symbol, environ=environ, clock=clock)
    except QuoteRejected as error:
        reason = error.reasons[0] if error.reasons else "missing_quote"
        _log_snapshot_reject(symbol, reason)
        return None
    except BrokerConfigError:
        raise
    except BrokerHttpError as error:
        _log_snapshot_reject(symbol, type(error).__name__)
        return None
    try:
        return quote_to_snapshot(symbol, quote)
    except BrokerConfigError:
        raise
    except (BrokerProtocolError, ValueError) as error:
        _log_snapshot_reject(symbol, type(error).__name__)
        return None
