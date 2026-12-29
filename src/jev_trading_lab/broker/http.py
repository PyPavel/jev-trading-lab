"""Secure stdlib HTTP transport for the paper-only Alpaca adapter.

The production opener uses ``http.client`` with timeouts, refuses every 3xx
so auth headers never follow a redirect, and never reads a live-mode flag or
environment override. Tests inject a fake transport; they never open sockets.
"""

from __future__ import annotations

import http.client
import ssl
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC
from email.utils import parsedate_to_datetime
from typing import Final, Protocol
from urllib.parse import unquote, urlsplit

PAPER_BASE_URL: Final[str] = "https://paper-api.alpaca.markets"
PAPER_HOST: Final[str] = "paper-api.alpaca.markets"
DATA_BASE_URL: Final[str] = "https://data.alpaca.markets"
DATA_HOST: Final[str] = "data.alpaca.markets"
LIVE_HOST: Final[str] = "api.alpaca.markets"
PAPER_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({PAPER_HOST})
DATA_ALLOWED_HOSTS: Final[frozenset[str]] = frozenset({DATA_HOST})
ALLOWED_ALPACA_HOSTS: Final[frozenset[str]] = PAPER_ALLOWED_HOSTS | DATA_ALLOWED_HOSTS
MAX_RESPONSE_BYTES: Final[int] = 2 * 1024 * 1024
DEFAULT_TIMEOUT_SECONDS: Final[float] = 10.0
DEFAULT_MAX_ATTEMPTS: Final[int] = 4
DEFAULT_INITIAL_BACKOFF_SECONDS: Final[float] = 0.05
DEFAULT_BACKOFF_MULTIPLIER: Final[float] = 2.0
DEFAULT_MAX_BACKOFF_SECONDS: Final[float] = 2.0


class BrokerHttpError(RuntimeError):
    """Base class for broker HTTP failures. Messages never include secrets."""


class BrokerConfigError(BrokerHttpError, ValueError):
    """Paper endpoint, credentials, or constructor inputs are invalid."""


class BrokerRedirectError(BrokerHttpError):
    """A 3xx response was refused so signed headers cannot leave the paper host."""


class BrokerTimeoutError(BrokerHttpError, TimeoutError):
    """The broker request timed out."""


class BrokerTransportError(BrokerHttpError):
    """The HTTPS connection failed during send or receive."""


class BrokerAuthError(BrokerHttpError):
    """HTTP 401 or 403. Not retried."""


class BrokerProtocolError(BrokerHttpError, ValueError):
    """The broker returned a malformed or unexpected payload."""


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


class HttpTransport(Protocol):
    def __call__(self, request: HttpRequest) -> HttpResponse: ...


def validate_paper_base_url(url: object) -> str:
    """Accept only the exact Alpaca paper origin. Refuse live and look-alike hosts."""

    if type(url) is not str:
        raise BrokerConfigError("paper base URL is invalid")
    if url != url.strip() or not url:
        raise BrokerConfigError("paper base URL is invalid")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or host != PAPER_HOST
        or "@" in parsed.netloc
    ):
        raise BrokerConfigError("Alpaca adapter is paper-only")
    return PAPER_BASE_URL


def _header_map(headers: Mapping[str, str]) -> dict[str, str]:
    return {str(key).lower(): str(value) for key, value in headers.items()}


_UNSAFE_PATH_TOKENS: Final[tuple[str, ...]] = (
    "..",
    "//",
    "?",
    "#",
    "%2e%2e",
    "%2e.",
    ".%2e",
    "%2f%2f",
    "%3f",
    "%23",
)


def validate_broker_request_path(path: str, query: str = "") -> None:
    """Reject traversal and delimiter injection in a request path.

    Query strings built by the adapter are allowed; ``?`` and ``#`` inside the
    path itself are not.
    """
    if type(path) is not str or path == "":
        raise BrokerConfigError("broker request path is invalid")
    decoded = unquote(path)
    twice = unquote(decoded)
    for candidate in (path, decoded, twice):
        lowered = candidate.casefold()
        if any(token in lowered for token in _UNSAFE_PATH_TOKENS):
            raise BrokerConfigError("broker request path is invalid")
        segments = candidate.split("/")
        if any(segment in {".", ".."} for segment in segments):
            raise BrokerConfigError("broker request path is invalid")
    if type(query) is not str or "#" in query or "?" in query:
        raise BrokerConfigError("broker request path is invalid")


def validate_data_base_url(url: object) -> str:
    """Accept only the exact Alpaca market-data origin. Refuse live trading hosts."""

    if type(url) is not str:
        raise BrokerConfigError("data base URL is invalid")
    if url != url.strip() or not url:
        raise BrokerConfigError("data base URL is invalid")
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or host != DATA_HOST
        or "@" in parsed.netloc
    ):
        raise BrokerConfigError("Alpaca market data host is pinned")
    return DATA_BASE_URL


def _normalize_allowed_hosts(allowed_hosts: frozenset[str] | None) -> frozenset[str]:
    hosts = PAPER_ALLOWED_HOSTS if allowed_hosts is None else allowed_hosts
    if type(hosts) is not frozenset or not hosts:
        raise BrokerConfigError("Alpaca host allowlist is invalid")
    if LIVE_HOST in hosts:
        raise BrokerConfigError("live Alpaca trading host is forbidden")
    if not hosts <= ALLOWED_ALPACA_HOSTS:
        raise BrokerConfigError("Alpaca host allowlist is invalid")
    return hosts


class SecureHttpTransport:
    """One-attempt HTTPS transport pinned to an explicit Alpaca host allowlist."""

    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_bytes: int = MAX_RESPONSE_BYTES,
        connection_factory: Callable[..., http.client.HTTPSConnection] | None = None,
        allowed_hosts: frozenset[str] | None = None,
    ) -> None:
        if timeout_seconds <= 0 or max_bytes <= 0:
            raise BrokerConfigError("transport bounds must be positive")
        self.timeout_seconds = timeout_seconds
        self.max_bytes = max_bytes
        self._connection_factory = connection_factory
        self._allowed_hosts = _normalize_allowed_hosts(allowed_hosts)

    def __call__(self, request: HttpRequest) -> HttpResponse:
        parsed = urlsplit(request.url)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in {None, 443}
            or parsed.fragment
            or host not in self._allowed_hosts
            or host == LIVE_HOST
            or "@" in parsed.netloc
        ):
            raise BrokerConfigError("Alpaca adapter is paper-only")
        if host == DATA_HOST and request.method != "GET":
            raise BrokerConfigError("Alpaca market data transport is GET-only")
        if request.method not in {"GET", "POST", "DELETE"}:
            raise BrokerConfigError("broker transport method is not allowed")
        path = parsed.path or "/"
        validate_broker_request_path(path, parsed.query)
        target = path
        if parsed.query:
            target = f"{path}?{parsed.query}"
        connection = self._open_connection(host)
        header_rejected = False
        try:
            try:
                connection.request(
                    request.method,
                    target,
                    body=request.body,
                    headers=dict(request.headers),
                )
            except ValueError:
                header_rejected = True
            if header_rejected:
                raise BrokerHttpError("broker HTTPS request failed")
            response = connection.getresponse()
            status = int(response.status)
            if 300 <= status < 400:
                response.read(min(65536, self.max_bytes))
                raise BrokerRedirectError("broker redirect is forbidden")
            body = response.read(self.max_bytes + 1)
            if len(body) > self.max_bytes:
                raise BrokerProtocolError("broker response exceeds byte limit")
            return HttpResponse(
                status_code=status,
                headers=_header_map(
                    {key: value for key, value in response.getheaders()}
                ),
                body=body,
            )
        except BrokerHttpError:
            raise
        except TimeoutError as error:
            raise BrokerTimeoutError("broker request timed out") from error
        except (OSError, ssl.SSLError, http.client.HTTPException) as error:
            raise BrokerTransportError("broker HTTPS request failed") from error
        finally:
            connection.close()

    def _open_connection(self, host: str) -> http.client.HTTPSConnection:
        if host not in self._allowed_hosts or host == LIVE_HOST:
            raise BrokerConfigError("Alpaca adapter is paper-only")
        if self._connection_factory is not None:
            return self._connection_factory(host, timeout=self.timeout_seconds)
        context = ssl.create_default_context()
        return http.client.HTTPSConnection(
            host,
            port=443,
            timeout=self.timeout_seconds,
            context=context,
        )


def parse_retry_after_seconds(headers: Mapping[str, str]) -> float | None:
    raw = _header_map(headers).get("retry-after")
    if raw is None or raw == "":
        return None
    if raw.isascii() and raw.isdigit():
        return float(int(raw))
    try:
        parsed = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        # RFC 7231 IMF-fixdate is GMT; treat a naive stamp as UTC.
        parsed = parsed.replace(tzinfo=UTC)
    delay = parsed.timestamp() - time.time()
    if delay < 0:
        return 0.0
    return delay


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Bounded exponential backoff for 429, 5xx, and timeouts."""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    initial_backoff_seconds: float = DEFAULT_INITIAL_BACKOFF_SECONDS
    backoff_multiplier: float = DEFAULT_BACKOFF_MULTIPLIER
    max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 8:
            raise BrokerConfigError("max_attempts must be an int in 1..8")
        if self.initial_backoff_seconds <= 0 or self.backoff_multiplier < 1:
            raise BrokerConfigError("retry backoff bounds are invalid")
        if self.max_backoff_seconds < self.initial_backoff_seconds:
            raise BrokerConfigError("retry backoff bounds are invalid")

    def delay_for_retry(
        self, retry_index: int, *, retry_after_seconds: float | None = None
    ) -> float:
        computed = min(
            self.max_backoff_seconds,
            self.initial_backoff_seconds * (self.backoff_multiplier**retry_index),
        )
        if retry_after_seconds is None:
            return computed
        if retry_after_seconds < 0:
            return computed
        return min(self.max_backoff_seconds, max(computed, retry_after_seconds))


class RetryingHttpClient:
    """Apply bounded retries. 401/403 and other 4xx besides 429 are not retried."""

    def __init__(
        self,
        transport: HttpTransport,
        *,
        retry_policy: RetryPolicy | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._transport = transport
        self._retry_policy = retry_policy or RetryPolicy()
        self._sleep = sleep_fn

    def request(
        self,
        request: HttpRequest,
        *,
        retry: bool = True,
        retry_timeouts: bool = True,
    ) -> HttpResponse:
        last_error: Exception | None = None
        allow_retry = retry and retry_timeouts
        attempts = self._retry_policy.max_attempts if allow_retry else 1
        for attempt in range(attempts):
            try:
                response = self._transport(request)
            except BrokerRedirectError:
                raise
            except (BrokerTimeoutError, TimeoutError) as error:
                last_error = error
                if not allow_retry or attempt + 1 >= attempts:
                    if isinstance(error, BrokerTimeoutError):
                        raise
                    raise BrokerTimeoutError("broker request timed out") from error
                self._sleep(self._retry_policy.delay_for_retry(attempt))
                continue
            except (
                BrokerTransportError,
                ConnectionResetError,
                BrokenPipeError,
                http.client.RemoteDisconnected,
                OSError,
            ) as error:
                last_error = error
                if not allow_retry or attempt + 1 >= attempts:
                    if isinstance(error, BrokerTransportError):
                        raise
                    raise BrokerTransportError("broker HTTPS request failed") from error
                self._sleep(self._retry_policy.delay_for_retry(attempt))
                continue
            except BrokerHttpError:
                raise
            status = response.status_code
            if 300 <= status < 400:
                raise BrokerRedirectError("broker redirect is forbidden")
            if status == 401:
                raise BrokerAuthError("broker authentication failed")
            if status == 403:
                return response
            retryable = status == 429 or status >= 500
            if retryable and allow_retry and attempt + 1 < attempts:
                retry_after = parse_retry_after_seconds(response.headers)
                self._sleep(
                    self._retry_policy.delay_for_retry(
                        attempt, retry_after_seconds=retry_after
                    )
                )
                continue
            if retryable and allow_retry:
                raise BrokerHttpError("broker request failed after retries")
            return response
        if last_error is not None:
            if isinstance(last_error, BrokerTimeoutError | TimeoutError):
                raise BrokerTimeoutError("broker request timed out") from last_error
            raise BrokerTransportError("broker HTTPS request failed") from last_error
        raise BrokerHttpError("broker request failed after retries")
