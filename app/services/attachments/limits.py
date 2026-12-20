"""Upload limits, saved in ``app_settings`` under the key ``upload_limits``.

They are preferences rather than constants because a reasonable size for a
phone screenshot today is not one forever, but every one of them protects
something concrete, so each has a hard ceiling here as well:

* ``max_file_mb``: bytes this process holds for one file while it is
  checked and re-encoded;
* ``max_files_per_message`` and ``max_total_mb``: the size of one chat
  turn, because each image is sent to the model (and paid for in tokens)
  on the turn it is attached to;
* ``max_pixels``: the decompression-bomb guard. A small PNG can declare a
  100,000 x 100,000 canvas; the dimensions are read from the header and
  refused before a single pixel is decoded. The ceiling stays below
  Pillow's own ``MAX_IMAGE_PIXELS`` so our refusal (with its clear
  message) always comes first;
* ``llm_max_side`` and ``thumb_max_side``: the longest side of the copy a
  model sees and of the preview, so a 6000 px photo costs what a
  2048 px one does;
* ``orphan_hours``: how long an uploaded image that was never sent with a
  message is kept before the cleanup removes it;
* ``max_unsent_mb``: the disk the user's unsent uploads may take together.
  They stay until the orphan cleanup, so without this cap a paste handler
  firing in a loop could fill the disk the database lives on.

Reads fall back to the defaults when the row is missing or no longer
validates (as the chart settings do); writes are validated.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from app.db.repositories import settings as settings_repo

logger = logging.getLogger(__name__)

LIMITS_KEY: Final = "upload_limits"
MB: Final = 1024 * 1024


class UploadLimits(BaseModel):
    """Configurable limits of image attachments (see the module docstring)."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    max_file_mb: float = Field(default=10.0, gt=0, le=50)
    max_files_per_message: int = Field(default=6, ge=1, le=20)
    max_total_mb: float = Field(default=30.0, gt=0, le=200)
    max_pixels: int = Field(default=40_000_000, ge=10_000, le=80_000_000)
    llm_max_side: int = Field(default=2048, ge=256, le=4096)
    thumb_max_side: int = Field(default=320, ge=64, le=1024)
    llm_jpeg_quality: int = Field(default=85, ge=50, le=95)
    orphan_hours: int = Field(default=24, ge=1, le=24 * 30)
    max_unsent_mb: float = Field(default=200.0, ge=1, le=5000)

    @property
    def max_file_bytes(self) -> int:
        return int(self.max_file_mb * MB)

    @property
    def max_total_bytes(self) -> int:
        return int(self.max_total_mb * MB)

    @property
    def max_unsent_bytes(self) -> int:
        return int(self.max_unsent_mb * MB)

    @property
    def max_request_bytes(self) -> int:
        """Ceiling of one multipart upload body (files plus form overhead)."""
        return self.max_total_bytes + 256 * 1024


def load_limits(db: Session) -> UploadLimits:
    raw = settings_repo.get_value(db, LIMITS_KEY)
    if raw is None:
        return UploadLimits()
    try:
        return UploadLimits.model_validate(raw)
    except ValidationError:
        logger.warning("Stored setting %s is invalid; using the defaults", LIMITS_KEY)
        return UploadLimits()


def save_limits(db: Session, changes: Mapping[str, Any]) -> UploadLimits:
    """Validate and store changed fields (raises pydantic ValidationError)."""
    current = load_limits(db)
    merged = UploadLimits.model_validate({**current.model_dump(), **dict(changes)})
    settings_repo.set_value(db, LIMITS_KEY, merged.model_dump(mode="json"))
    db.commit()
    return merged
