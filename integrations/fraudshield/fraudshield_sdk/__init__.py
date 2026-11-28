"""Official reference Python client for the FraudShield Bank Integration Gateway."""

from fraudshield_sdk.client import (
    GatewayClient,
    GatewayBatchResult,
    GatewayError,
    GatewayHTTPError,
    GatewayProtocolError,
    GatewayResult,
    GatewayTransportError,
)

__all__ = [
    "GatewayClient",
    "GatewayBatchResult",
    "GatewayError",
    "GatewayHTTPError",
    "GatewayProtocolError",
    "GatewayResult",
    "GatewayTransportError",
]

__version__ = "0.1.0"
