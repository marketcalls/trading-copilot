"""Run the real app for the Phase 4 end-to-end browser tests (model providers).

Started as a subprocess by tests/browser/test_llm_e2e.py:

    python -m tests.browser.llm_server

It is tests/browser/fake_server.py (same seeding, same fake OpenAlgo SDK) with
two differences:

* Logging runs at INFO with uvicorn's access log on, so the leak check in the
  test has as much server output as possible to search for tokens.
* The curated capability table is extended with the made-up ``e2e-*`` slugs
  the test's fake model server lists, so the three plan models really differ
  in capabilities (tools and vision, tools only, neither) and the default
  rule has something to choose between. The real table on disk is not
  touched, and real slugs keep their real entries.

Where model requests go comes only from the documented test-only variables
the test sets: COPILOT_ENV=test, COPILOT_TEST_SIWC_ISSUER (the synthetic
issuer) and COPILOT_TEST_OPENAI_API_BASE (the fake Responses server). Both
point at 127.0.0.1, so nothing here touches the network.
"""

from __future__ import annotations

from typing import Final

import uvicorn

from app.config import Settings
from app.main import create_app
from app.services.llm import capabilities
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN
from app.services.llm.capabilities import Capabilities
from tests.browser.fake_server import BROWSER_NOW, WavyOpenAlgo, seed
from tests.fixtures.fake_openalgo import install_fakes

# Plan models the fake lists on the first refresh, in server order.
PLAN_VISION: Final = "e2e-tools-vision"
PLAN_TOOLS_ONLY: Final = "e2e-tools-only"
PLAN_TEXT_ONLY: Final = "e2e-text-only"
# Listed from the second refresh on: newer, with tools and vision.
PLAN_NEW: Final = "e2e-vision-next"
# API key models (the fallback provider).
API_VISION: Final = "e2e-api-vision"
# A chat-family slug the table does not know: listed with unknown capabilities.
API_UNKNOWN: Final = "gpt-e2e-unknown"
# Neither curated nor chat-family: the API key listing must drop it.
API_NON_CHAT: Final = "e2e-embedding-unknown"

E2E_CAPABILITIES: Final[dict[str, dict[str, Capabilities]]] = {
    PROVIDER_PLAN: {
        PLAN_VISION: Capabilities(True, True, True, 200_000),
        PLAN_TOOLS_ONLY: Capabilities(False, True, False, 128_000),
        PLAN_TEXT_ONLY: Capabilities(False, False, False, 32_000),
        PLAN_NEW: Capabilities(True, True, True, 400_000),
    },
    PROVIDER_KEY: {
        API_VISION: Capabilities(True, True, None, 128_000),
    },
}


def install_capabilities() -> None:
    """Add the e2e slugs to the curated table for this process only."""
    real = capabilities.curated_table()
    merged = {provider: dict(entries) for provider, entries in real.items()}
    for provider, entries in E2E_CAPABILITIES.items():
        merged.setdefault(provider, {}).update(entries)

    def table() -> dict[str, dict[str, Capabilities]]:
        return merged

    # lookup() reads the module attribute on every call, so this takes effect
    # for discovery without touching app code.
    capabilities.curated_table = table  # type: ignore[assignment]


def main() -> None:
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    seed(settings)
    install_capabilities()
    app = create_app(settings)
    install_fakes(app, WavyOpenAlgo(now=BROWSER_NOW))
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_config=None,
        log_level="info",
        access_log=True,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
