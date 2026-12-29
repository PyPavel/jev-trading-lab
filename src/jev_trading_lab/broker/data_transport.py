"""GET-only HTTPS transport factory pinned to Alpaca market data."""

from __future__ import annotations

import http.client
from collections.abc import Callable
from urllib.parse import urlsplit

from jev_trading_lab.broker.http import (
    DATA_ALLOWED_HOSTS,
    DATA_BASE_URL,
    DATA_HOST,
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
    SecureHttpTransport,
    validate_broker_request_path,
    validate_data_base_url,
)

__all__ = [
    "DATA_BASE_URL",
    "BrokerAuthError",
    "BrokerConfigError",
    "BrokerHttpError",
    "BrokerProtocolError",
    "BrokerRedirectError",
    "HttpRequest",
    "HttpResponse",
    "HttpTransport",
    "RetryingHttpClient",
    "RetryPolicy",
    "make_data_transport",
    "validate_broker_request_path",
    "validate_data_base_url",
]


class _GetOnlyDataTransport:
    """Refuse non-GET methods and non-data hosts before any socket I/O."""

    def __init__(self, inner: SecureHttpTransport) -> None:
        self._inner = inner

    def __call__(self, request: HttpRequest) -> HttpResponse:
        if request.method != "GET":
            raise BrokerConfigError("Alpaca market data transport is GET-only")
        parsed = urlsplit(request.url)
        host = parsed.hostname or ""
        if (
            parsed.scheme != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in {None, 443}
            or parsed.fragment
            or host != DATA_HOST
            or "@" in parsed.netloc
        ):
            raise BrokerConfigError("Alpaca market data host is pinned")
        return self._inner(request)


def make_data_transport(
    *,
    timeout_seconds: float = 10.0,
    max_bytes: int | None = None,
    connection_factory: Callable[..., http.client.HTTPSConnection] | None = None,
) -> HttpTransport:
    """Return a GET-only transport pinned to ``data.alpaca.markets``."""

    if max_bytes is None:
        inner = SecureHttpTransport(
            timeout_seconds=timeout_seconds,
            connection_factory=connection_factory,
            allowed_hosts=DATA_ALLOWED_HOSTS,
        )
    else:
        inner = SecureHttpTransport(
            timeout_seconds=timeout_seconds,
            max_bytes=max_bytes,
            connection_factory=connection_factory,
            allowed_hosts=DATA_ALLOWED_HOSTS,
        )
    return _GetOnlyDataTransport(inner)
