"""Paper-only broker adapter contracts and Alpaca paper transport (P4-2)."""

from __future__ import annotations

from jev_trading_lab.broker.adapter import (
    Account,
    BrokerAdapter,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerRejectReason,
    Fill,
    OrderRequest,
    OrderSide,
    OrderType,
    Position,
    TimeInForce,
)
from jev_trading_lab.broker.alpaca_paper import (
    AlpacaCredentials,
    AlpacaPaperAdapter,
    BrokerRejectError,
    load_alpaca_credentials,
)
from jev_trading_lab.broker.http import (
    PAPER_BASE_URL,
    BrokerAuthError,
    BrokerConfigError,
    BrokerHttpError,
    BrokerProtocolError,
    BrokerRedirectError,
    BrokerTimeoutError,
    HttpRequest,
    HttpResponse,
    RetryPolicy,
    SecureHttpTransport,
    validate_paper_base_url,
)

__all__ = [
    "Account",
    "AlpacaCredentials",
    "AlpacaPaperAdapter",
    "BrokerAdapter",
    "BrokerAuthError",
    "BrokerConfigError",
    "BrokerHttpError",
    "BrokerOrder",
    "BrokerOrderStatus",
    "BrokerProtocolError",
    "BrokerRedirectError",
    "BrokerRejectError",
    "BrokerRejectReason",
    "BrokerTimeoutError",
    "Fill",
    "HttpRequest",
    "HttpResponse",
    "OrderRequest",
    "OrderSide",
    "OrderType",
    "PAPER_BASE_URL",
    "Position",
    "RetryPolicy",
    "SecureHttpTransport",
    "TimeInForce",
    "load_alpaca_credentials",
    "validate_paper_base_url",
]
