"""The one place that says where model requests go.

Production always talks to ``https://api.openai.com/v1``. Tests may point the
provider layer at a local fake server, and only while ``COPILOT_ENV=test``:

* ``COPILOT_TEST_OPENAI_API_BASE``, for example ``http://127.0.0.1:8765/v1``
  (tests/fakes/fake_responses.py serves there);
* otherwise, when Sign in with ChatGPT's synthetic issuer is configured
  (``COPILOT_TEST_SIWC_ISSUER``), its ``/v1``, so an end-to-end sign-in test
  also gets its model list and inference from the synthetic issuer.

Only an ``http://127.0.0.1:<port>`` or ``http://localhost:<port>`` override is
accepted, so no environment variable can ever send a bearer token anywhere but
OpenAI or this computer. In test mode an override that is set but invalid is
refused with ``ValueError`` (fail fast) instead of being ignored, because
ignoring it would quietly send a test's requests to the real OpenAI. A stray
variable in a production shell (no ``COPILOT_ENV=test``) is ignored.

The base is read on every call (cheap) instead of being cached at import, so a
test can switch it with ``monkeypatch.setenv``.
"""

from __future__ import annotations

import logging
import os
from typing import Final
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

OPENAI_API_BASE: Final = "https://api.openai.com/v1"
ENV_MODE: Final = "COPILOT_ENV"
TEST_MODE: Final = "test"
TEST_API_BASE_ENV: Final = "COPILOT_TEST_OPENAI_API_BASE"
_LOCAL_HOSTS: Final = frozenset({"127.0.0.1", "localhost"})

RESPONSES_PATH: Final = "/responses"
MODELS_PATH: Final = "/models"


def is_test_mode() -> bool:
    return os.environ.get(ENV_MODE, "").strip().lower() == TEST_MODE


def _local_base(value: str) -> str | None:
    value = value.strip().rstrip("/")
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "http" or parts.hostname not in _LOCAL_HOSTS or port is None:
        return None
    if parts.username or parts.password or parts.query or parts.fragment:
        return None
    return value


def _oauth_test_resource() -> str | None:
    """The synthetic issuer's ``/v1`` under its override.

    Raises:
        ValueError: The issuer override is set but invalid (never swallowed:
            falling back to production would send test traffic to OpenAI).
    """
    try:
        from app.services.llm.oauth import constants
    except ImportError:
        return None
    if not constants.is_test_issuer():
        return None
    return _local_base(constants.resource())


def api_base() -> str:
    """Base URL of the Responses and Models endpoints, without a trailing slash.

    Raises:
        ValueError: In test mode, when an override is set but is not an
            ``http://127.0.0.1:<port>`` or ``http://localhost:<port>`` URL.
    """
    if is_test_mode():
        raw = os.environ.get(TEST_API_BASE_ENV, "")
        if raw.strip():
            override = _local_base(raw)
            if override:
                return override
            raise ValueError(
                f"{TEST_API_BASE_ENV} must be an http://127.0.0.1:<port> or "
                "http://localhost:<port> URL"
            )
        oauth_base = _oauth_test_resource()
        if oauth_base:
            return oauth_base
    return OPENAI_API_BASE


def responses_url() -> str:
    return api_base() + RESPONSES_PATH


def models_url() -> str:
    return api_base() + MODELS_PATH
