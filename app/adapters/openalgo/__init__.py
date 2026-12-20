"""OpenAlgo adapter: a read-only data gateway around the openalgo SDK.

Import the gateway from here. Nothing else in the app may import
``openalgo.api`` directly; tests/unit/test_gateway_safety.py checks that.
"""

from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.gateway import (
    ALLOWED_METHODS,
    Credentials,
    CredentialSource,
    DataGateway,
    DbCredentialSource,
)
from app.adapters.openalgo.ratelimit import RateLimiter, RateLimits

__all__ = [
    "ALLOWED_METHODS",
    "CredentialSource",
    "Credentials",
    "DataGateway",
    "DbCredentialSource",
    "GatewayError",
    "RateLimiter",
    "RateLimits",
]
