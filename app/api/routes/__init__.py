"""Router registry.

Every route module exposes ``router = APIRouter()``. A module may also define
optional lifecycle hooks, called by the app lifespan in registry order:

    async def on_startup(app: FastAPI) -> None: ...
    async def on_shutdown(app: FastAPI) -> None: ...

That lets a feature (for example the OpenAlgo gateway) open and close its
resources without editing app/main.py.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import ModuleType

from fastapi import FastAPI

from app.api.routes import (
    attachments,
    auth,
    bars,
    chart,
    chat,
    connection,
    dashboard_pages,
    health,
    indicators,
    learning,
    learning_pages,
    learning_reflect,
    lessons,
    llm_auth,
    llm_models,
    metrics,
    pages,
    personas,
    settings,
    settings_analysis,
    settings_limits,
    setup,
    skills,
    skills_build,
    skills_pages,
    timeframes,
)

ROUTE_MODULES: tuple[ModuleType, ...] = (
    health,
    setup,
    auth,
    pages,
    settings,
    settings_analysis,
    settings_limits,
    connection,
    timeframes,
    bars,
    indicators,
    chart,
    llm_auth,
    llm_models,
    chat,
    attachments,
    lessons,
    learning_pages,
    learning_reflect,
    learning,
    skills_build,
    skills,
    skills_pages,
    personas,
    metrics,
    dashboard_pages,
)

LifecycleHook = Callable[[FastAPI], Awaitable[None]]


def include_routers(app: FastAPI) -> None:
    for module in ROUTE_MODULES:
        app.include_router(module.router)


def lifecycle_hooks(name: str) -> list[LifecycleHook]:
    """Collect ``on_startup`` or ``on_shutdown`` hooks from route modules."""
    hooks: list[LifecycleHook] = []
    for module in ROUTE_MODULES:
        hook = getattr(module, name, None)
        if callable(hook):
            hooks.append(hook)
    return hooks
