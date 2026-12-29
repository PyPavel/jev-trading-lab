"""Read-only Kalshi demo HTTP client.

The client talks only to Kalshi demo GET hosts, signs requests with demo
credentials loaded from secret files or the environment, retries 429/5xx
and timeouts with bounded exponential backoff, and never retries 4xx auth
failures. Order placement, cancel, and amend are intentionally absent.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import ssl
import stat
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import IO, Any, Final
from urllib.parse import urlencode, urlsplit

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes

DEMO_READ_BASE_URL: Final = "https://external-api-read.demo.kalshi.co/trade-api/v2"
_ALLOWED_DEMO_HOSTS: Final = frozenset({"external-api-read.demo.kalshi.co"})
_LOCAL_MOCK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_MARKETS_LIMIT: Final = 1000
ALLOWED_MARKET_STATUS: Final = frozenset(
    {"unopened", "open", "paused", "closed", "settled"}
)
ALLOWED_MVE_FILTER: Final = frozenset({"only", "exclude"})
_MAX_SECRET_BYTES: Final = 16 * 1024
_PROD_HOST_MARKERS: Final = (
    "kalshi.com",
    "elections.kalshi.com",
    "external-api.kalshi.com",
    "external-api-read.kalshi.com",
)
_KEY_ID_ENV: Final = "KALSHI_DEMO_KEY_ID"
_KEY_ID_FILE_ENV: Final = "KALSHI_DEMO_KEY_ID_FILE"
_PRIVATE_KEY_ENV: Final = "KALSHI_DEMO_PRIVATE_KEY"
_PRIVATE_KEY_FILE_ENV: Final = "KALSHI_DEMO_PRIVATE_KEY_FILE"
_MAX_BODY_BYTES: Final = 2 * 1024 * 1024
_LOG = logging.getLogger(__name__)

type ByteTransport = Callable[["HttpRequest"], "HttpResponse"]
type SleepFn = Callable[[float], None]
type ClockFn = Callable[[], datetime]


class KalshiTimeoutError(TimeoutError):
    """A bounded Kalshi demo request timed out."""


class KalshiAuthError(PermissionError):
    """Kalshi demo authentication failed; the request is not retried."""

    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = "http_4xx"


class KalshiHttpError(RuntimeError):
    """A Kalshi demo HTTP call failed after the retry budget."""

    def __init__(self, message: str, *, status_code: int, reason: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.reason = reason


@dataclass(frozen=True, slots=True)
class HttpRequest:
    method: str
    url: str
    headers: Mapping[str, str] = field(default_factory=dict, repr=False)
    body: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class HttpResponse:
    status_code: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    retrieved_at: datetime


@dataclass(frozen=True, slots=True)
class KalshiCredentials:
    """Demo API key id plus a parsed private key. Secrets never appear in repr."""

    key_id: str
    private_key: PrivateKeyTypes = field(repr=False)

    def __repr__(self) -> str:
        return "KalshiCredentials(key_id=<redacted>, private_key=<redacted>)"

    def __str__(self) -> str:
        return self.__repr__()


def validate_demo_base_url(base_url: str) -> str:
    """Return the pinned demo GET base URL or raise if the host is not demo."""
    if type(base_url) is not str or base_url == "":
        raise ValueError("Kalshi demo base URL is required")
    parsed = urlsplit(base_url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("Kalshi demo base URL must be HTTPS without userinfo")
    if parsed.port not in {None, 443}:
        raise ValueError("Kalshi demo base URL must use port 443")
    if any(marker in host for marker in _PROD_HOST_MARKERS) or host not in (
        _ALLOWED_DEMO_HOSTS
    ):
        raise ValueError("Kalshi collector accepts only a demo API base URL")
    path = parsed.path.rstrip("/")
    if path != "/trade-api/v2":
        raise ValueError("Kalshi demo base URL must end with /trade-api/v2")
    if parsed.query:
        raise ValueError("Kalshi demo base URL must not include a query string")
    return DEMO_READ_BASE_URL


def _validate_client_base_url(base_url: str, *, allow_local_mock: bool) -> str:
    if allow_local_mock:
        parsed = urlsplit(base_url)
        host = (parsed.hostname or "").lower()
        if (
            host in _LOCAL_MOCK_HOSTS
            and parsed.scheme in {"http", "https"}
            and not parsed.username
            and not parsed.password
            and not parsed.fragment
            and not parsed.query
            and parsed.path.rstrip("/") == "/trade-api/v2"
        ):
            port = f":{parsed.port}" if parsed.port is not None else ""
            return f"{parsed.scheme}://{host}{port}/trade-api/v2"
    return validate_demo_base_url(base_url)


def load_credentials(
    *,
    environ: Mapping[str, str] | None = None,
) -> KalshiCredentials:
    """Load demo credentials fail-closed. Errors name variables, never values."""
    env = os.environ if environ is None else environ
    key_id = _read_secret(
        env,
        file_var=_KEY_ID_FILE_ENV,
        value_var=_KEY_ID_ENV,
        missing_name=_KEY_ID_ENV,
    )
    pem = _read_secret(
        env,
        file_var=_PRIVATE_KEY_FILE_ENV,
        value_var=_PRIVATE_KEY_ENV,
        missing_name=_PRIVATE_KEY_FILE_ENV,
    )
    try:
        private_key = serialization.load_pem_private_key(
            pem.encode("utf-8"), password=None
        )
    except (ValueError, TypeError):
        source = (
            _PRIVATE_KEY_FILE_ENV
            if env.get(_PRIVATE_KEY_FILE_ENV)
            else _PRIVATE_KEY_ENV
        )
        raise ValueError(f"{source} is invalid") from None
    if not isinstance(private_key, (rsa.RSAPrivateKey, ed25519.Ed25519PrivateKey)):
        source = (
            _PRIVATE_KEY_FILE_ENV
            if env.get(_PRIVATE_KEY_FILE_ENV)
            else _PRIVATE_KEY_ENV
        )
        raise ValueError(f"{source} is invalid")
    return KalshiCredentials(key_id=key_id, private_key=private_key)


def _read_secret(
    env: Mapping[str, str],
    *,
    file_var: str,
    value_var: str,
    missing_name: str,
) -> str:
    file_path = env.get(file_var, "").strip()
    if file_path:
        raw = _read_secret_file(file_path, file_var=file_var)
        value = raw.strip()
        if value == "":
            raise ValueError(f"{file_var} is empty")
        return value
    value = env.get(value_var, "").strip()
    if value == "":
        raise ValueError(f"{missing_name} is required")
    return value


def _read_secret_file(file_path: str, *, file_var: str) -> str:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(file_path, flags)
    except OSError:
        raise ValueError(f"{file_var} is missing or unreadable") from None
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.geteuid()
            or stat.S_IMODE(metadata.st_mode) & 0o077
            or metadata.st_nlink != 1
            or metadata.st_size <= 0
            or metadata.st_size > _MAX_SECRET_BYTES
        ):
            raise ValueError(f"{file_var} is missing or unreadable")
        raw = os.read(descriptor, _MAX_SECRET_BYTES + 1)
        if len(raw) != metadata.st_size:
            raise ValueError(f"{file_var} is missing or unreadable")
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{file_var} is invalid") from None
    finally:
        os.close(descriptor)


def _sign(
    credentials: KalshiCredentials, timestamp_ms: str, method: str, path: str
) -> str:
    message = f"{timestamp_ms}{method}{path.split('?', 1)[0]}".encode()
    key = credentials.private_key
    if isinstance(key, ed25519.Ed25519PrivateKey):
        signature = key.sign(message)
    elif isinstance(key, rsa.RSAPrivateKey):
        signature = key.sign(
            message,
            padding.PSS(
                mgf=padding.MGF1(hashes.SHA256()),
                salt_length=padding.PSS.DIGEST_LENGTH,
            ),
            hashes.SHA256(),
        )
    else:
        raise ValueError("KALSHI_DEMO_PRIVATE_KEY_FILE is invalid")
    return base64.b64encode(signature).decode("ascii")


def _header(headers: Mapping[str, str], name: str) -> str | None:
    target = name.casefold()
    for key, value in headers.items():
        if key.casefold() == target:
            return value
    return None


def parse_retry_after(value: str | None, *, now: datetime) -> float | None:
    if value is None:
        return None
    text = value.strip()
    if text == "":
        return None
    if text.isdigit():
        return float(int(text))
    try:
        parsed = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    delay = (parsed.astimezone(UTC) - now.astimezone(UTC)).total_seconds()
    return max(0.0, delay)


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every 3xx so signed Kalshi headers never follow another host."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes] | None,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)


def refuse_redirects() -> _RefuseRedirects:
    return _RefuseRedirects()


class UrllibHttpsTransport:
    """One-attempt HTTPS GET transport used when no test double is injected."""

    def __init__(
        self,
        *,
        timeout_seconds: float = 10.0,
        opener: Any | None = None,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self.timeout_seconds = timeout_seconds
        self._context = ssl.create_default_context()
        self._opener = opener or urllib.request.build_opener(
            refuse_redirects(),
            urllib.request.HTTPSHandler(context=self._context),
        )

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method != "GET" or request.body is not None:
            raise ValueError("Kalshi demo transport permits GET only")
        validate_demo_base_url(_origin_base(request.url))
        req = urllib.request.Request(
            request.url, method="GET", headers=dict(request.headers)
        )
        try:
            with self._opener.open(req, timeout=self.timeout_seconds) as response:
                status = int(response.status)
                if 300 <= status < 400:
                    raise KalshiHttpError(
                        "Kalshi demo redirect refused",
                        status_code=status,
                        reason="http_4xx",
                    )
                body = response.read(_MAX_BODY_BYTES + 1)
                if len(body) > _MAX_BODY_BYTES:
                    raise KalshiHttpError(
                        "Kalshi demo response exceeded size bound",
                        status_code=status,
                        reason="parse",
                    )
                headers = {key: value for key, value in response.headers.items()}
                return HttpResponse(
                    status_code=status,
                    headers=headers,
                    body=body,
                    retrieved_at=datetime.now(UTC),
                )
        except TimeoutError as error:
            raise KalshiTimeoutError("Kalshi demo request timed out") from error
        except urllib.error.HTTPError as error:
            if 300 <= int(error.code) < 400:
                raise KalshiHttpError(
                    "Kalshi demo redirect refused",
                    status_code=int(error.code),
                    reason="http_4xx",
                ) from error
            body = error.read(_MAX_BODY_BYTES + 1)
            headers = {key: value for key, value in error.headers.items()}
            return HttpResponse(
                status_code=int(error.code),
                headers=headers,
                body=body,
                retrieved_at=datetime.now(UTC),
            )
        except urllib.error.URLError as error:
            reason = error.reason
            timed_out = "timed out" in str(reason).casefold()
            if isinstance(reason, TimeoutError) or timed_out:
                raise KalshiTimeoutError("Kalshi demo request timed out") from error
            raise KalshiHttpError(
                "Kalshi demo transport failed",
                status_code=0,
                reason="timeout",
            ) from error


def _optional_ticker(value: str | None, *, name: str) -> str | None:
    if value is None:
        return None
    if type(value) is not str or value.strip() == "":
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


def _origin_base(url: str) -> str:
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    return f"{parsed.scheme}://{host}/trade-api/v2"


class KalshiDemoClient:
    """Signed GET client pinned to the Kalshi demo read hosts."""

    def __init__(
        self,
        credentials: KalshiCredentials,
        *,
        base_url: str = DEMO_READ_BASE_URL,
        transport: ByteTransport | None = None,
        sleep_fn: SleepFn | None = None,
        now_fn: ClockFn | None = None,
        max_retries: int = 3,
        initial_backoff_seconds: float = 1.0,
        backoff_multiplier: float = 2.0,
        max_backoff_seconds: float = 60.0,
    ) -> None:
        if not isinstance(credentials, KalshiCredentials):
            raise TypeError("credentials must be KalshiCredentials")
        if type(max_retries) is not int or max_retries < 0 or max_retries > 8:
            raise ValueError("max_retries must be an integer from 0 to 8")
        self._credentials = credentials
        self._base_url = _validate_client_base_url(
            base_url, allow_local_mock=transport is not None
        )
        self._transport: ByteTransport = (
            UrllibHttpsTransport() if transport is None else transport
        )
        sleep: SleepFn = time.sleep if sleep_fn is None else sleep_fn
        self._sleep = sleep
        clock: ClockFn = (lambda: datetime.now(UTC)) if now_fn is None else now_fn
        self._now = clock
        self._max_retries = max_retries
        self._initial_backoff = initial_backoff_seconds
        self._multiplier = backoff_multiplier
        self._max_backoff = max_backoff_seconds

    def __repr__(self) -> str:
        return f"KalshiDemoClient(base_url={self._base_url!r}, credentials=<redacted>)"

    def get_markets(
        self,
        *,
        cursor: str | None = None,
        limit: int = 100,
        status: str = "open",
        series_ticker: str | None = None,
        event_ticker: str | None = None,
        mve_filter: str = "exclude",
    ) -> dict[str, object]:
        series = _optional_ticker(series_ticker, name="series_ticker")
        event = _optional_ticker(event_ticker, name="event_ticker")
        if series is None and event is None:
            raise ValueError("series_ticker or event_ticker is required")
        if (
            type(limit) is not int
            or isinstance(limit, bool)
            or not (1 <= limit <= MAX_MARKETS_LIMIT)
        ):
            raise ValueError("limit must be an integer from 1 to 1000")
        if status not in ALLOWED_MARKET_STATUS:
            raise ValueError("status is not an allowed Kalshi market filter")
        if mve_filter not in ALLOWED_MVE_FILTER:
            raise ValueError("mve_filter must be only or exclude")
        query: dict[str, str] = {
            "limit": str(limit),
            "status": status,
            "mve_filter": mve_filter,
        }
        if series is not None:
            query["series_ticker"] = series
        if event is not None:
            query["event_ticker"] = event
        if cursor:
            query["cursor"] = cursor
        return self._get_json("/markets", query)

    def _get_json(self, path: str, query: Mapping[str, str]) -> dict[str, object]:
        if not path.startswith("/") or ".." in path:
            raise ValueError("Kalshi demo path is invalid")
        url = self._base_url + path
        if query:
            url = f"{url}?{urlencode(query)}"
        sign_path = urlsplit(self._base_url + path).path
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            now = self._now()
            timestamp_ms = str(int(now.timestamp() * 1000))
            headers = {
                "Accept": "application/json",
                "KALSHI-ACCESS-KEY": self._credentials.key_id,
                "KALSHI-ACCESS-TIMESTAMP": timestamp_ms,
                "KALSHI-ACCESS-SIGNATURE": _sign(
                    self._credentials, timestamp_ms, "GET", sign_path
                ),
            }
            request = HttpRequest(method="GET", url=url, headers=headers)
            try:
                response = self._transport(request)
            except KalshiTimeoutError as error:
                last_error = error
                if attempt >= self._max_retries:
                    raise
                self._sleep(self._delay(attempt, retry_after=None))
                continue
            if response.status_code in {401, 403}:
                raise KalshiAuthError(
                    "Kalshi demo authentication failed",
                    status_code=response.status_code,
                )
            if response.status_code == 429 or response.status_code >= 500:
                reason = "rate_limited" if response.status_code == 429 else "http_5xx"
                last_error = KalshiHttpError(
                    "Kalshi demo request failed",
                    status_code=response.status_code,
                    reason=reason,
                )
                if attempt >= self._max_retries:
                    raise last_error
                retry_after = parse_retry_after(
                    _header(response.headers, "Retry-After"), now=now
                )
                self._sleep(self._delay(attempt, retry_after=retry_after))
                continue
            if 300 <= response.status_code < 400:
                raise KalshiHttpError(
                    "Kalshi demo redirect refused",
                    status_code=response.status_code,
                    reason="http_4xx",
                )
            if response.status_code >= 400:
                raise KalshiHttpError(
                    "Kalshi demo request failed",
                    status_code=response.status_code,
                    reason="http_4xx",
                )
            try:
                payload = json.loads(response.body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise KalshiHttpError(
                    "Kalshi demo response is not JSON",
                    status_code=response.status_code,
                    reason="parse",
                ) from error
            if not isinstance(payload, dict):
                raise KalshiHttpError(
                    "Kalshi demo response root must be an object",
                    status_code=response.status_code,
                    reason="parse",
                )
            _LOG.debug("kalshi demo GET succeeded")
            return payload
        if last_error is not None:
            raise last_error
        raise KalshiHttpError(
            "Kalshi demo request failed", status_code=0, reason="timeout"
        )

    def _delay(self, retry_index: int, *, retry_after: float | None) -> float:
        computed = min(
            self._max_backoff,
            self._initial_backoff * (self._multiplier**retry_index),
        )
        if retry_after is None:
            return computed
        return min(self._max_backoff, max(computed, retry_after))
