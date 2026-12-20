"""OpenAlgo adapter: a read-only data gateway around the openalgo SDK.

Import the gateway from here. Nothing else in the app may import
the openalgo SDK directly; tests/unit/test_gateway_safety.py checks that.
"""

from app.adapters.openalgo.errors import GatewayError
from app.adapters.openalgo.gateway import (
    ALLOWED_METHODS,
    Credentials,
    CredentialSource,
    DataGateway,
    DbCredentialSource,
    PUBLIC_DATA_METHODS,
)
from app.adapters.openalgo.ratelimit import RateLimiter, RateLimits

__all__ = [
    "ALLOWED_METHODS",
    "CredentialSource",
    "Credentials",
    "DataGateway",
    "DbCredentialSource",
    "GatewayError",
    "PUBLIC_DATA_METHODS",
    "RateLimiter",
    "RateLimits",
]
