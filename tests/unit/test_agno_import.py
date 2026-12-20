"""Import smoke test: agno 3.x must coexist with our pinned httpx and pandas."""

from __future__ import annotations

from importlib.metadata import version


def test_agno_imports() -> None:
    import agno  # noqa: F401
    from agno.agent import Agent  # noqa: F401

    assert version("agno").startswith("3.")


def test_openalgo_pinned() -> None:
    assert version("openalgo") == "2.4.1"
