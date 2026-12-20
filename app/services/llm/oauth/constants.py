"""Protocol constants for Sign in with ChatGPT, and the test-only endpoint override.

The protocol is OpenAI's "ChatGPT plan usage" for open-source and
self-hosted tools (developers.openai.com/siwc/token-sharing-open-source/):
a browser authorization with PKCE S256 and a loopback callback on
``127.0.0.1``, a per-install client id that OpenAI issues on first use of
``dynamic_agent_client``, a verified ID token, and access tokens used as the
bearer for ``https://api.openai.com/v1``. The facts below follow OpenAlgo's
implementation (services/agent/chatgpt_oauth.py, AGPL-3.0, itself partly
ported from OpenMausBot, Apache-2.0), re-written for this app; see
docs/phase0-research.md section b3.

Endpoint override (tests only): when ``COPILOT_ENV=test``, the environment
variable ``COPILOT_TEST_SIWC_ISSUER`` may point the issuer at a synthetic one
on this machine. Only an ``http://127.0.0.1:<port>`` origin is accepted, so
no setting can ever send a token anywhere but OpenAI or this computer.
Production always uses the real OpenAI origins.
"""

from __future__ import annotations

import os
from typing import Final
from urllib.parse import urlsplit

PRODUCTION_ISSUER: Final = "https://auth.openai.com"
PRODUCTION_RESOURCE: Final = "https://api.openai.com/v1"

ENV_MODE: Final = "COPILOT_ENV"
ENV_TEST_ISSUER: Final = "COPILOT_TEST_SIWC_ISSUER"
TEST_MODE: Final = "test"

DYNAMIC_CLIENT_ID: Final = "dynamic_agent_client"
# This app's own registration. Never borrow another product's name hint,
# client id, originator or user agent (OpenAlgo's design notes forbid it too).
AGENT_NAME_HINT: Final = "trading-copilot"
USER_AGENT: Final = "trading-copilot"
DIRECT_SCOPE: Final = "chatgpt.tokens.use.direct"
SCOPES: Final = ("openid", "profile", "email", "offline_access", "resource.invoke", DIRECT_SCOPE)

SECRET_NAME: Final = "oauth:chatgpt_plan"  # noqa: S105  (a row name, not a secret)
HOST_ID_SETTING: Final = "chatgpt_host_id"

# OpenAI (siwc sign-in page): the callback is plain http on 127.0.0.1 with
# this exact path; only the port may vary between sign-ins, and the name
# localhost is not accepted. 1455 is shared with OpenAlgo and the Codex CLI,
# so a busy port falls back to an ephemeral one.
CALLBACK_HOST: Final = "127.0.0.1"
CALLBACK_PORT: Final = 1455
CALLBACK_PATH: Final = "/auth/callback"

LOGIN_LIFETIME_SECONDS: Final = 15 * 60
ACCESS_TOKEN_MARGIN_SECONDS: Final = 60
ID_TOKEN_ALGORITHMS: Final = ("RS256", "ES256")
ID_TOKEN_LEEWAY_SECONDS: Final = 30
MAX_TOKEN_LIFETIME_SECONDS: Final = 86_400
HTTP_TIMEOUT_SECONDS: Final = 15.0
MAX_RESPONSE_BYTES: Final = 1_048_576
MAX_CODE_CHARS: Final = 4096
SPENT_DIGESTS_KEPT: Final = 32

# OpenAI (siwc errors-and-recovery page): these mean the refresh token is
# unusable, so the saved tokens are cleared and the user signs in again.
TERMINAL_REFRESH_ERRORS: Final = frozenset(
    {
        "invalid_grant",
        "invalid_refresh_token",
        "token_expired",
        "refresh_token_expired",
        "refresh_token_invalidated",
        "refresh_token_reused",
    }
)

# A proxy (nginx, Docker, a tunnel) makes every request look like loopback, so
# any of these means the browser is not on this computer and the 127.0.0.1
# callback would never reach the listener.
FORWARDING_HEADERS: Final = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "cf-connecting-ip",
    "true-client-ip",
    "x-client-ip",
)


def _test_issuer() -> str | None:
    """The synthetic issuer origin, honoured only in test mode and only on 127.0.0.1."""
    if os.environ.get(ENV_MODE, "").strip().lower() != TEST_MODE:
        return None
    raw = os.environ.get(ENV_TEST_ISSUER, "").strip()
    if not raw:
        return None
    parts = urlsplit(raw)
    try:
        port = parts.port
    except ValueError:
        port = None
    if (
        parts.scheme != "http"
        or parts.hostname != CALLBACK_HOST
        or port is None
        or parts.username
        or parts.password
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError(f"{ENV_TEST_ISSUER} must be an http://127.0.0.1:<port> origin")
    return f"http://{CALLBACK_HOST}:{port}"


def issuer() -> str:
    """The OpenID issuer origin (read per call so a test can switch it)."""
    return _test_issuer() or PRODUCTION_ISSUER


def resource() -> str:
    """The API base the tokens are issued for, and where inference goes."""
    test = _test_issuer()
    return f"{test}/v1" if test else PRODUCTION_RESOURCE


def is_test_issuer() -> bool:
    """True while the synthetic issuer override is active."""
    return _test_issuer() is not None


def authorize_endpoint() -> str:
    return f"{issuer()}/api/accounts/authorize"


def token_endpoint() -> str:
    return f"{issuer()}/api/accounts/oauth/token"


def jwks_endpoint() -> str:
    return f"{issuer()}/.well-known/jwks.json"


def openid_configuration_endpoint() -> str:
    return f"{issuer()}/.well-known/openid-configuration"
