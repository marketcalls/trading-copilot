"""Files of image attachments on disk: layout, derived copies, atomic writes.

Layout under ``<data dir>/uploads`` (paths are stored relative to it, with
forward slashes, so a moved data dir keeps working)::

    {yyyy}/{mm}/{uuid}.{ext}          the original bytes, as uploaded
    {yyyy}/{mm}/{uuid}.thumb.jpg      a small preview
    {yyyy}/{mm}/{uuid}.llm.{png|jpg}  the copy a vision model sees

The uuid names a file set, not an attachment: rows that upload the same
bytes share one set (sha256 dedupe, decided by the service).

The two derived copies are re-encoded from decoded pixels, never copied
from the upload, which is what strips EXIF (GPS position, camera serial),
ICC profiles, text chunks and anything else hidden in the file: only
pixels survive. The EXIF orientation is applied so a phone photo is
upright (a damaged EXIF block is ignored: orientation is cosmetic). The
LLM copy keeps PNG for PNG sources and for transparency (chart lines stay
crisp) and uses JPEG otherwise.

Every write goes to a temporary file in the same folder and is moved into
place with ``os.replace``, so a crash never leaves a half-written image
under a name a row points at.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Final

from PIL import Image, ImageOps

from app.services.attachments.limits import UploadLimits
from app.services.attachments.validate import PNG, ImageKind, ValidatedImage

logger = logging.getLogger(__name__)

UPLOADS_DIR: Final = "uploads"
THUMB_QUALITY: Final = 80
TEMP_PREFIX: Final = ".tmp-"


@dataclass(frozen=True, slots=True)
class Encoded:
    data: bytes
    ext: str
    mime: str
    width: int
    height: int


@dataclass(frozen=True, slots=True)
class StoredFiles:
    path: str
    thumbnail_path: str
    llm_path: str


class PathEscapeError(ValueError):
    """A stored path that would leave the uploads folder."""


MIME_BY_EXT: Final[dict[str, str]] = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "heic": "image/heic",
}


def mime_for(path: str) -> str:
    """The media type of a stored file from its extension (we chose it)."""
    ext = PurePosixPath(path).suffix.lstrip(".").lower()
    return MIME_BY_EXT.get(ext, "application/octet-stream")


# Derived copies.
#
# Memory matters here: a small, highly compressible PNG can declare tens of
# millions of pixels, and every full-size intermediate (a transposed copy,
# an RGBA conversion, a white background) costs width x height x 4 bytes.
# So the decoded picture is shrunk first, with the cheap box reduction
# where the mode allows it, and only the small copy is transposed,
# converted and flattened. The thumbnail is made from the LLM copy, never
# from the original.

# Modes Image.reduce() accepts.
_REDUCIBLE_MODES: Final[frozenset[str]] = frozenset(
    {"L", "LA", "RGB", "RGBA", "RGBa", "La", "I", "F"}
)
# Modes the copies are built from; anything else is converted once, small.
_WORKING_MODES: Final[frozenset[str]] = frozenset({"L", "LA", "RGB", "RGBA"})


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in ("RGBA", "LA", "PA") or (
        image.mode == "P" and "transparency" in image.info
    )


def _flatten(image: Image.Image) -> Image.Image:
    """RGB on a white background (JPEG has no transparency)."""
    if _has_alpha(image):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _fit(image: Image.Image, max_side: int) -> Image.Image:
    width, height = image.size
    longest = max(width, height)
    if longest <= max_side:
        return image
    scale = max_side / longest
    size = (max(1, round(width * scale)), max(1, round(height * scale)))
    return image.resize(size, Image.Resampling.LANCZOS)


def _shrink(image: Image.Image, max_side: int) -> Image.Image:
    """``image`` with its longest side at most ``max_side``, without full-size copies.

    A box reduction by an integer factor first (to about twice the target,
    the same idea as Pillow's ``reducing_gap``), then a LANCZOS resize of
    the small result. A palette image cannot be reduced, so it is first
    resized with nearest neighbour (one byte per pixel) to twice the target.
    """
    longest = max(image.size)
    if longest > max_side * 2:
        if image.mode in _REDUCIBLE_MODES:
            factor = longest // (max_side * 2)
            if factor >= 2:
                image = image.reduce(factor)
        elif image.mode in ("P", "1"):
            scale = (max_side * 2) / longest
            size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
            image = image.resize(size, Image.Resampling.NEAREST)
    if image.mode not in _WORKING_MODES:
        # Palette, CMYK, 16-bit and similar: convert the (now small) picture.
        image = image.convert("RGBA" if _has_alpha(image) else "RGB")
    return _fit(image, max_side)


def _upright(image: Image.Image) -> Image.Image:
    """Apply the EXIF orientation; a damaged EXIF block leaves the picture as it is.

    Orientation is cosmetic, and Pillow raises SyntaxError, struct.error and
    others for a malformed eXIf chunk (screenshot tools and phone exports
    write odd ones), which must not fail an otherwise valid image.
    """
    try:
        return ImageOps.exif_transpose(image)
    except Exception:
        logger.info("Ignoring an unreadable EXIF orientation in an uploaded image")
        return image


def _pixels_only(image: Image.Image) -> Image.Image:
    """A copy that carries pixels and nothing else (no EXIF, ICC, text)."""
    clean = image.copy()
    clean.info = {}
    return clean


def model_picture(source: Image.Image, limits: UploadLimits) -> Image.Image:
    """The decoded picture the LLM copy and the thumbnail are encoded from.

    Shrunk to ``llm_max_side`` first, then turned upright, so no step works
    on the full-size pixels except the shrink itself.
    """
    return _upright(_shrink(source, limits.llm_max_side))


def encode_llm_copy(
    source: Image.Image,
    kind: ImageKind,
    limits: UploadLimits,
    *,
    prepared: Image.Image | None = None,
) -> Encoded:
    """The model's copy: upright, longest side capped, metadata stripped, re-encoded.

    ``prepared`` is the result of :func:`model_picture` when the caller
    already made it (write_set shares it with the thumbnail).
    """
    upright = prepared if prepared is not None else model_picture(source, limits)
    keep_png = kind is PNG or _has_alpha(upright)
    if keep_png:
        converted = upright.convert("RGBA" if _has_alpha(upright) else "RGB")
    else:
        converted = _flatten(upright)
    picture = _pixels_only(_fit(converted, limits.llm_max_side))
    buffer = io.BytesIO()
    if keep_png:
        picture.save(buffer, format="PNG", optimize=False)
        ext, mime = "png", "image/png"
    else:
        picture.save(buffer, format="JPEG", quality=limits.llm_jpeg_quality, optimize=True)
        ext, mime = "jpg", "image/jpeg"
    return Encoded(buffer.getvalue(), ext, mime, picture.width, picture.height)


def encode_thumbnail(
    source: Image.Image, limits: UploadLimits, *, prepared: Image.Image | None = None
) -> Encoded:
    """A small JPEG preview, upright and without metadata."""
    upright = prepared if prepared is not None else model_picture(source, limits)
    picture = _pixels_only(_fit(_flatten(upright), limits.thumb_max_side))
    buffer = io.BytesIO()
    picture.save(buffer, format="JPEG", quality=THUMB_QUALITY, optimize=True)
    return Encoded(buffer.getvalue(), "jpg", "image/jpeg", picture.width, picture.height)


# Disk.


class AttachmentStore:
    """Reads and writes attachment files under one uploads root."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @classmethod
    def for_data_dir(cls, data_dir: Path) -> AttachmentStore:
        return cls(data_dir / UPLOADS_DIR)

    def resolve(self, relative: str) -> Path:
        """The absolute path of a stored relative path; refuses any escape."""
        rel = PurePosixPath(relative)
        if rel.is_absolute() or ".." in rel.parts or not rel.parts:
            raise PathEscapeError("invalid stored path")
        root = self.root.resolve()
        full = (root / Path(*rel.parts)).resolve()
        if not full.is_relative_to(root):
            raise PathEscapeError("invalid stored path")
        return full

    def exists(self, relative: str) -> bool:
        try:
            return self.resolve(relative).is_file()
        except PathEscapeError:
            return False

    def read(self, relative: str) -> bytes:
        return self.resolve(relative).read_bytes()

    def _atomic_write(self, target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_name(f"{TEMP_PREFIX}{uuid.uuid4().hex}")
        try:
            with temp.open("xb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(target)
        except BaseException:
            with contextlib.suppress(OSError):
                temp.unlink()
            raise

    def write_set(
        self, validated: ValidatedImage, limits: UploadLimits, now: datetime
    ) -> tuple[StoredFiles, Encoded]:
        """Write the original, the thumbnail and the LLM copy as one new file set.

        Returns the relative paths and the encoded LLM copy (its size is
        what the model sees). On a failure the files already written are
        removed again.
        """
        # One shrunk, upright picture feeds both copies (see "Derived copies").
        prepared = model_picture(validated.image, limits)
        llm = encode_llm_copy(validated.image, validated.kind, limits, prepared=prepared)
        thumb = encode_thumbnail(validated.image, limits, prepared=prepared)
        folder = PurePosixPath(f"{now:%Y}", f"{now:%m}")
        stem = uuid.uuid4().hex
        files = StoredFiles(
            path=str(folder / f"{stem}.{validated.kind.ext}"),
            thumbnail_path=str(folder / f"{stem}.thumb.{thumb.ext}"),
            llm_path=str(folder / f"{stem}.llm.{llm.ext}"),
        )
        written: list[Path] = []
        try:
            for relative, data in (
                (files.path, validated.data),
                (files.thumbnail_path, thumb.data),
                (files.llm_path, llm.data),
            ):
                target = self.resolve(relative)
                self._atomic_write(target, data)
                written.append(target)
        except BaseException:
            for target in written:
                with contextlib.suppress(OSError):
                    target.unlink()
            raise
        return files, llm

    def remove(self, *relatives: str) -> None:
        """Delete stored files; a file already gone is not an error."""
        for relative in relatives:
            try:
                self.resolve(relative).unlink(missing_ok=True)
            except (PathEscapeError, OSError):
                continue

    def sweep_temp(self, older_than_seconds: float) -> int:
        """Remove temporary files a crashed write left behind. Returns how many."""
        if not self.root.is_dir():
            return 0
        cutoff = time.time() - older_than_seconds
        removed = 0
        for temp in self.root.rglob(f"{TEMP_PREFIX}*"):
            try:
                if temp.is_file() and temp.stat().st_mtime < cutoff:
                    temp.unlink()
                    removed += 1
            except OSError:
                continue
        return removed
