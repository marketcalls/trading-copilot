"""Every secret row name the app uses is distinct, and the shared constants agree."""

from __future__ import annotations

from app.services import secrets_service
from app.services.llm import openai_key
from app.services.llm.oauth import constants as oauth_constants


def test_chatgpt_row_name_matches_the_oauth_module() -> None:
    assert secrets_service.CHATGPT_OAUTH == oauth_constants.SECRET_NAME == "oauth:chatgpt_plan"


def test_row_names_are_distinct() -> None:
    names = [
        secrets_service.OPENALGO_API_KEY,
        oauth_constants.SECRET_NAME,
        openai_key.SECRET_NAME,
    ]
    assert len(set(names)) == len(names)
