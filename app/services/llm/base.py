"""The provider interface every model backend implements, and its value types.

The rest of the app (agents in Phase 5 onwards, the Settings page, the probes)
talks to a :class:`ModelProvider` and never to a concrete backend, so the
ChatGPT plan and the OpenAI API key are interchangeable and a third backend
would be one more class.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Final, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from agno.models.base import Model

ProviderName = Literal["chatgpt_plan", "openai_key"]
PROVIDER_PLAN: Final = "chatgpt_plan"
PROVIDER_KEY: Final = "openai_key"
PROVIDER_NAMES: Final[tuple[str, ...]] = (PROVIDER_PLAN, PROVIDER_KEY)
PROVIDER_LABELS: Final[dict[str, str]] = {
    PROVIDER_PLAN: "ChatGPT plan",
    PROVIDER_KEY: "OpenAI API key",
}

AgentRole = Literal["analyst", "reflection", "skill_builder", "research"]
ROLES: Final[tuple[str, ...]] = ("analyst", "reflection", "skill_builder", "research")
ROLE_LABELS: Final[dict[str, str]] = {
    "analyst": "Analyst",
    "reflection": "Reflection",
    "skill_builder": "Skill builder",
    "research": "Research",
}

VisionProbe = Literal["passed", "failed", "unknown"]
CapabilitySource = Literal["curated", "probe", "unknown"]


@dataclass(frozen=True, slots=True)
class ListedModel:
    """One entry of a provider's live model list, in the order to offer it."""

    slug: str
    display_name: str
    server_order: int


@dataclass(frozen=True, slots=True)
class TestOutcome:
    """Result of a short streamed text request."""

    __test__ = False  # not a pytest class despite the name

    ok: bool
    provider: str
    slug: str
    latency_ms: int | None = None
    first_token_ms: int | None = None
    first_words: str = ""
    error: str | None = None
    auth_failed: bool = False
    # Tool calling probe run with the test when tool support was unknown:
    # "passed", "failed", "unknown", or None when it did not run.
    tools: str | None = None
    tools_note: str = ""


@dataclass(frozen=True, slots=True)
class ProbeOutcome:
    """Result of the image probe for one model."""

    provider: str
    slug: str
    result: VisionProbe
    probed_at: datetime
    expected: str = ""
    answer: str = ""
    error: str | None = None


@runtime_checkable
class ModelProvider(Protocol):
    """A model backend. Network methods are async; building a model is not."""

    @property
    def name(self) -> str:
        """Stable identifier stored in the database (``chatgpt_plan``, ``openai_key``)."""
        ...

    async def available(self) -> bool:
        """True when the backend has a usable credential right now."""
        ...

    async def list_models(self) -> list[ListedModel]:
        """The live model list. Raises ``LLMError`` with a readable message."""
        ...

    def build_agno_model(self, slug: str, role: str | None = None) -> Model:
        """An Agno model for ``slug``. Does no network work and reads no credential."""
        ...

    async def test_model(self, slug: str) -> TestOutcome:
        """Stream a short reply and report latency and the first words."""
        ...

    async def probe_image(self, slug: str) -> ProbeOutcome:
        """Send a generated PNG with a known answer and report whether it was read."""
        ...
