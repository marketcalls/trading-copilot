"""Image attachments: validation (validate.py), files (store.py), rows (service.py).

``service_for(state)`` builds the service for the app's data dir; the routes
in app/api/routes/attachments.py, the chat runner and the image tools use it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.services.attachments.service import AttachmentService
from app.services.attachments.store import AttachmentStore


def service_for_data_dir(data_dir: Path, clock: Any = None) -> AttachmentService:
    return AttachmentService(AttachmentStore.for_data_dir(data_dir), clock=clock)


def service_for(state: Any) -> AttachmentService:
    """The attachment service of a running app (``request.app.state``)."""
    settings = state.settings
    return service_for_data_dir(settings.resolved_data_dir, getattr(state, "copilot_clock", None))


__all__ = ["AttachmentService", "AttachmentStore", "service_for", "service_for_data_dir"]
