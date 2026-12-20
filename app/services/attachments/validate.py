"""Decide whether uploaded bytes are an image we accept, and decode it safely.

The rules (docs/phase0-research.md b3, the pattern of OpenAlgo's
attachments.py):

* **The bytes decide what a file is.** The declared media type and the
  file name come from the client and are never consulted for the decision:
  a PNG declared as ``image/gif`` is a PNG, an HTML page declared as
  ``image/png`` is refused. Accepted: PNG, JPEG, WEBP, and HEIC when the
  optional pillow-heif package is installed (otherwise HEIC is refused
  with a message that says so).
* **Refused by name**, so the user learns why: GIF (animation and palette
  tricks, not a chart screenshot format we need), SVG and any markup
  (script inside an image is the classic stored-XSS route), PDF, BMP,
  TIFF, AVIF and anything unrecognised.
* **No polyglots.** A file that is a valid PNG and also something else
  (an HTML page in its first bytes, a ZIP or script glued after the image
  end) is refused: the trailing bytes must end where the format says the
  image ends, and the head must not carry markup a browser could sniff.
* **Bounded before decoding.** Size is checked first, then the pixel count
  read from the header (the decompression-bomb guard, ``max_pixels``),
  and only then are the pixels decoded. Pillow's own bomb warning is
  turned into an error for the decode.
* **Fully decoded.** ``load()`` reads every pixel, so a truncated file is
  refused here instead of producing a half-grey copy later. A JPEG is
  decoded at a reduced DCT scale (``draft``) when it is much larger than
  the model's copy: every byte is still decoded, but the pixels held in
  memory are a quarter or less.
* **Bounded CPU.** A progressive JPEG with very many scans costs a full
  decoding pass per scan and libjpeg has no scan limit here, so files with
  more than ``MAX_JPEG_SCANS`` start-of-scan markers are refused.
"""

from __future__ import annotations

import io
import math
import struct
import warnings
from dataclasses import dataclass
from typing import Final

from PIL import Image, UnidentifiedImageError

from app.services.attachments.limits import MB, UploadLimits

PNG_SIGNATURE: Final = b"\x89PNG\r\n\x1a\n"
PNG_END: Final = b"IEND\xaeB`\x82"
JPEG_SIGNATURE: Final = b"\xff\xd8\xff"
JPEG_END: Final = b"\xff\xd9"
# ISO base media brands of HEIC / HEIF still images.
HEIC_BRANDS: Final[frozenset[bytes]] = frozenset(
    {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}
)
AVIF_BRANDS: Final[frozenset[bytes]] = frozenset({b"avif", b"avis"})
# Markup a browser might sniff, looked for in the head of the file.
_MARKUP: Final[tuple[bytes, ...]] = (
    b"<!doctype",
    b"<html",
    b"<script",
    b"<svg",
    b"<body",
    b"<iframe",
)
_HEAD_BYTES: Final = 1024
# Start-of-scan marker. Inside entropy-coded data a 0xFF byte is always
# followed by 0x00 or a restart marker, so this pair only appears as a real
# marker (or inside an embedded EXIF thumbnail, which the margin allows for).
JPEG_SOS: Final = b"\xff\xda"
# Ordinary progressive JPEGs have about ten scans.
MAX_JPEG_SCANS: Final = 64


@dataclass(frozen=True, slots=True)
class ImageKind:
    mime: str
    ext: str
    pillow_format: str


PNG: Final = ImageKind("image/png", "png", "PNG")
JPEG: Final = ImageKind("image/jpeg", "jpg", "JPEG")
WEBP: Final = ImageKind("image/webp", "webp", "WEBP")
HEIC: Final = ImageKind("image/heic", "heic", "HEIF")
KINDS_BY_MIME: Final[dict[str, ImageKind]] = {k.mime: k for k in (PNG, JPEG, WEBP, HEIC)}


class UploadError(ValueError):
    """An upload that is refused. ``error_type`` is machine-readable."""

    def __init__(self, message: str, error_type: str = "invalid_image", status_code: int = 400):
        super().__init__(message)
        self.message = message
        self.error_type = error_type
        self.status_code = status_code


@dataclass(slots=True)
class ValidatedImage:
    """Bytes that passed every check, with the decoded picture.

    ``width`` and ``height`` are the image's real size (from its header);
    ``image`` may be smaller for a large JPEG decoded at a reduced scale.
    """

    data: bytes
    kind: ImageKind
    width: int
    height: int
    image: Image.Image


# Sniffing.


def _refused_kind(data: bytes) -> str | None:
    """A human name for a known format we refuse, or None."""
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF images are not accepted; save it as PNG or JPEG"
    if data.startswith(b"%PDF-"):
        return "PDF files are not accepted; attach a PNG or JPEG screenshot"
    if data.startswith(b"BM"):
        return "BMP images are not accepted; save it as PNG or JPEG"
    if data.startswith((b"II*\x00", b"MM\x00*")):
        return "TIFF images are not accepted; save it as PNG or JPEG"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in AVIF_BRANDS:
        return "AVIF images are not accepted; save it as PNG or JPEG"
    head = data[:_HEAD_BYTES].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if head.startswith((b"<", b"{")) or any(tag in head for tag in (b"<svg", b"<?xml")):
        return "SVG and other markup files are not accepted; attach a PNG or JPEG image"
    return None


def sniff(data: bytes) -> ImageKind | None:
    """The accepted image kind of ``data`` from its magic bytes, or None."""
    if data.startswith(PNG_SIGNATURE):
        return PNG
    if data.startswith(JPEG_SIGNATURE):
        return JPEG
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return WEBP
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in HEIC_BRANDS:
        return HEIC
    return None


def heic_supported() -> bool:
    """True when pillow-heif is installed (HEIC can then be converted)."""
    try:
        import pillow_heif  # noqa: F401
    except ImportError:
        return False
    return True


_heif_registered = False


def _register_heif() -> None:
    global _heif_registered
    if _heif_registered:
        return
    import pillow_heif

    pillow_heif.register_heif_opener()
    _heif_registered = True


# Structure checks.


def _check_no_markup(data: bytes) -> None:
    head = data[:_HEAD_BYTES].lower()
    if any(tag in head for tag in _MARKUP):
        raise UploadError(
            "the file carries markup next to the image data and is refused", "polyglot"
        )


def _check_end(data: bytes, kind: ImageKind) -> None:
    """Refuse bytes after the format's end marker (a second file glued on)."""
    if kind is PNG:
        if not data.endswith(PNG_END):
            if PNG_END in data:
                raise UploadError("the file has data after the end of the image", "polyglot")
            raise UploadError("the PNG file is truncated", "truncated")
    elif kind is JPEG:
        # Some encoders pad with a few zero bytes after the end marker.
        trimmed = data.rstrip(b"\x00")
        if trimmed.endswith(JPEG_END) and len(data) - len(trimmed) <= 64:
            return
        if JPEG_END in data:
            # Motion photos and similar files carry a second file after the
            # image; export a plain JPEG or take a screenshot instead.
            raise UploadError(
                "the file has data after the end of the image (export it as a plain JPEG)",
                "polyglot",
            )
        raise UploadError("the JPEG file is truncated", "truncated")
    elif kind is WEBP:
        (riff_size,) = struct.unpack("<I", data[4:8])
        expected = riff_size + 8
        if len(data) < expected:
            raise UploadError("the WEBP file is truncated", "truncated")
        if len(data) > expected + (riff_size & 1):
            raise UploadError("the file has data after the end of the image", "polyglot")


# Validation.


def validate_image(data: bytes, limits: UploadLimits) -> ValidatedImage:
    """Check and decode one uploaded file, or raise UploadError.

    The declared media type is deliberately not a parameter: nothing the
    client says about the file takes part in the decision.
    """
    if not data:
        raise UploadError("the file is empty", "empty")
    if len(data) > limits.max_file_bytes:
        raise UploadError(
            f"the file is larger than {limits.max_file_mb:g} MB ({len(data) / MB:.1f} MB)",
            "too_large",
            413,
        )
    kind = sniff(data)
    if kind is None:
        reason = _refused_kind(data)
        raise UploadError(
            reason or "not a PNG, JPEG, WEBP or HEIC image (decided from the file's content)",
            "unsupported_type",
            415,
        )
    if kind is HEIC:
        if not heic_supported():
            raise UploadError(
                "HEIC images need the optional pillow-heif package, which is not installed. "
                "Export the photo as JPEG or PNG, or install it with: uv sync --extra heic",
                "heic_unavailable",
                415,
            )
        _register_heif()
    _check_no_markup(data)
    _check_end(data, kind)
    if kind is JPEG and data.count(JPEG_SOS) > MAX_JPEG_SCANS:
        raise UploadError(
            "the JPEG has too many progressive scans; save it again as a baseline JPEG or PNG",
            "too_complex",
        )
    return _decode(data, kind, limits)


def _draft_size(width: int, height: int, limits: UploadLimits) -> tuple[int, int] | None:
    """The smallest size a JPEG may be decoded at, or None to decode it fully.

    The model's copy is at most ``llm_max_side`` on its longest side, so a
    decode at least that large loses nothing it needs.
    """
    longest = max(width, height)
    if longest <= limits.llm_max_side * 2:
        return None
    scale = limits.llm_max_side / longest
    return max(1, math.ceil(width * scale)), max(1, math.ceil(height * scale))


def _decode(data: bytes, kind: ImageKind, limits: UploadLimits) -> ValidatedImage:
    with warnings.catch_warnings():
        # Pillow warns past MAX_IMAGE_PIXELS and raises past twice that; we
        # want an error in both cases.
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        try:
            image = Image.open(io.BytesIO(data))
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise UploadError(
                f"the image has more than {limits.max_pixels:,} pixels", "too_many_pixels", 413
            ) from None
        except (UnidentifiedImageError, OSError, ValueError, SyntaxError):
            raise UploadError("the image could not be read", "invalid_image") from None
        try:
            if image.format != kind.pillow_format:
                raise UploadError("the image content does not match its signature")
            width, height = image.size
            if width < 1 or height < 1:
                raise UploadError("the image has no pixels")
            # The bomb guard: dimensions come from the header, so this runs
            # before any pixel is decoded.
            if width * height > limits.max_pixels:
                raise UploadError(
                    f"the image is {width} x {height} pixels, more than the limit of "
                    f"{limits.max_pixels:,} pixels",
                    "too_many_pixels",
                    413,
                )
            if kind is JPEG:
                wanted = _draft_size(width, height, limits)
                if wanted is not None:
                    image.draft(None, wanted)
            image.load()
        except UploadError:
            image.close()
            raise
        except (Image.DecompressionBombError, Image.DecompressionBombWarning):
            image.close()
            raise UploadError(
                f"the image has more than {limits.max_pixels:,} pixels", "too_many_pixels", 413
            ) from None
        except (OSError, ValueError, SyntaxError, struct.error, EOFError):
            image.close()
            raise UploadError("the image is truncated or damaged", "truncated") from None
    return ValidatedImage(data=data, kind=kind, width=width, height=height, image=image)
