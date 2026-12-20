"""The oauth and provider layers give one answer for where plan requests go."""

from __future__ import annotations

import pytest

from app.services.llm import endpoints, oauth
from app.services.llm.oauth import constants


def test_production_api_base_agrees(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (endpoints.ENV_MODE, endpoints.TEST_API_BASE_ENV, constants.ENV_TEST_ISSUER):
        monkeypatch.delenv(name, raising=False)
    assert oauth.api_base() == endpoints.api_base() == "https://api.openai.com/v1"
    assert constants.resource() == "https://api.openai.com/v1"


def test_test_overrides_agree(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(endpoints.ENV_MODE, "test")
    monkeypatch.setenv(constants.ENV_TEST_ISSUER, "http://127.0.0.1:9")
    monkeypatch.delenv(endpoints.TEST_API_BASE_ENV, raising=False)
    assert oauth.api_base() == endpoints.api_base() == "http://127.0.0.1:9/v1"
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "http://127.0.0.1:10/v1")
    assert oauth.api_base() == endpoints.api_base() == "http://127.0.0.1:10/v1"
    # Tokens are still issued for the issuer's resource.
    assert constants.resource() == "http://127.0.0.1:9/v1"


def test_overrides_are_ignored_outside_test_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(endpoints.ENV_MODE, raising=False)
    monkeypatch.setenv(constants.ENV_TEST_ISSUER, "http://127.0.0.1:9")
    monkeypatch.setenv(endpoints.TEST_API_BASE_ENV, "http://127.0.0.1:10/v1")
    assert oauth.api_base() == "https://api.openai.com/v1"
    assert constants.issuer() == "https://auth.openai.com"
