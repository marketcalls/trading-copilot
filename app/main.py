"""Application factory and the ``copilot`` console entry point."""

from __future__ import annotations

import logging
import mimetypes
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app import __version__
from app.api.deps import RedirectRequired, redirect_required_handler
from app.api.routes import include_routers, lifecycle_hooks
from app.config import Settings, get_settings
from app.core.crypto import DerivedKeys
from app.core.csrf import CSRFMiddleware
from app.core.guards import GuardMiddleware
from app.core.http_security import CrossSiteFetchGuard, SecurityHeadersMiddleware
from app.core.request_id import RequestIdMiddleware
from app.core.security import PasswordHasher
from app.core.sessions import SessionMiddleware, SessionSerializer
from app.db import migrations
from app.db.session import make_engine, make_session_factory
from app.logging import configure_logging
from app.services.secrets_service import SecretsService
from app.services.settings_service import SettingsService
from app.templating import templates

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"

# The vendored chart library ships ES modules as .mjs. Windows maps .mjs (and
# sometimes .js) to text/plain in the registry that Python's mimetypes reads,
# and with X-Content-Type-Options: nosniff a browser refuses to run a module
# served as text/plain. Registered once at import, before StaticFiles answers.
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("text/javascript", ".js")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.resolved_data_dir.mkdir(parents=True, exist_ok=True)

    engine = make_engine(settings.db_path)
    if settings.auto_migrate:
        migrations.upgrade(engine)
    app.state.engine = engine
    app.state.session_factory = make_session_factory(engine)
    app.state.settings_service = SettingsService()
    app.state.secrets_service = SecretsService(app.state.derived_keys.secret_box)
    app.state.password_hasher = PasswordHasher(settings.pepper_bytes)

    for hook in lifecycle_hooks("on_startup"):
        await hook(app)
    logger.info("Trading Copilot %s started (data dir %s)", __version__, settings.resolved_data_dir)
    try:
        yield
    finally:
        for hook in reversed(lifecycle_hooks("on_shutdown")):
            try:
                await hook(app)
            except Exception:
                logger.exception("Shutdown hook %s failed", getattr(hook, "__module__", hook))
        engine.dispose()
        logger.info("Trading Copilot stopped")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests pass their own Settings; production reads .env."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, settings.logs_dir)
    if not settings.is_loopback:
        logger.warning(
            "Binding to non-loopback address %s (COPILOT_ALLOW_NON_LOOPBACK is set). "
            "The app has no TLS of its own; serve it only behind an HTTPS proxy.",
            settings.host,
        )

    app = FastAPI(
        title="Trading Copilot",
        version=__version__,
        lifespan=lifespan,
        # A local single-user app has no public API to document; the docs UI
        # would only widen the surface.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.templates = templates
    # Keys are derived once, before the middleware stack that needs them.
    app.state.derived_keys = DerivedKeys.from_master(
        settings.encryption_key_bytes, settings.salt_bytes
    )
    app.state.session_serializer = SessionSerializer(
        app.state.derived_keys.session_key,
        idle_seconds=settings.session_idle_minutes * 60,
        max_age_seconds=settings.session_max_hours * 3600,
    )

    # Starlette runs the last-added middleware first. Request flow is:
    # TrustedHost -> SecurityHeaders -> CrossSiteFetchGuard -> RequestId ->
    # Session -> Guard -> CSRF -> routes.
    # CSRF must sit inside Session because it reads the token from
    # request.session; Guard sits between them so a stale tab is sent to
    # /login instead of getting a bare "CSRF check failed".
    app.add_middleware(CSRFMiddleware, allowed_hosts=settings.allowed_hosts, port=settings.port)
    app.add_middleware(GuardMiddleware)
    app.add_middleware(
        SessionMiddleware,
        serializer=app.state.session_serializer,
        secure=settings.cookie_secure,
    )
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(CrossSiteFetchGuard)
    app.add_middleware(SecurityHeadersMiddleware)
    # Outermost: answer only to our own host names. Binding to loopback does
    # not stop DNS rebinding (a foreign name resolving to 127.0.0.1); the Host
    # header still carries the foreign name, so it is refused here with 400.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)

    app.add_exception_handler(RedirectRequired, redirect_required_handler)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    include_routers(app)
    return app


def run() -> None:
    """Entry point for ``uv run copilot``."""
    import uvicorn

    settings = get_settings()
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        # Our redacting handlers are already installed; stop uvicorn from
        # replacing them with its own unfiltered config.
        log_config=None,
        log_level=settings.log_level.lower(),
        proxy_headers=False,
    )


if __name__ == "__main__":
    run()
