"""Upload validation: the bytes decide the type, every limit holds, no polyglot passes."""

from __future__ import annotations

import struct
import zlib

import pytest

from app.services.attachments import validate
from app.services.attachments.limits import UploadLimits, load_limits, save_limits
from app.services.attachments.validate import UploadError, sniff, validate_image
from tests.fixtures import image_files as files

LIMITS = UploadLimits()


def _error(data: bytes, limits: UploadLimits = LIMITS) -> UploadError:
    with pytest.raises(UploadError) as info:
        validate_image(data, limits)
    return info.value


# Accepted types.


@pytest.mark.parametrize(
    ("data", "mime", "ext"),
    [
        (files.png(), "image/png", "png"),
        (files.rgba_png(), "image/png", "png"),
        (files.jpeg(), "image/jpeg", "jpg"),
        (files.jpeg(exif=True), "image/jpeg", "jpg"),
        (files.webp(), "image/webp", "webp"),
    ],
)
def test_every_accepted_type_validates(data: bytes, mime: str, ext: str) -> None:
    result = validate_image(data, LIMITS)
    assert result.kind.mime == mime
    assert result.kind.ext == ext
    assert (result.width, result.height) == (40, 30)
    result.image.close()


def test_type_comes_from_the_bytes_not_the_declared_mime() -> None:
    """There is no declared-type parameter at all: a PNG is a PNG whatever the client said."""
    import inspect

    assert list(inspect.signature(validate_image).parameters) == ["data", "limits"]
    assert sniff(files.png()) is validate.PNG
    assert sniff(files.jpeg()) is validate.JPEG
    assert sniff(files.webp()) is validate.WEBP


def test_spoofed_mime_html_is_refused() -> None:
    error = _error(files.HTML)
    assert error.error_type == "unsupported_type"
    assert error.status_code == 415


# Refused types.


def test_svg_is_refused() -> None:
    error = _error(files.SVG)
    assert error.error_type == "unsupported_type"
    assert "SVG" in error.message


def test_gif_is_refused_by_name() -> None:
    error = _error(files.gif())
    assert error.error_type == "unsupported_type"
    assert "GIF" in error.message


@pytest.mark.parametrize(
    ("data", "word"),
    [
        (files.bmp(), "BMP"),
        (b"%PDF-1.7\n%...", "PDF"),
        (b"II*\x00" + b"\x00" * 32, "TIFF"),
        (b"\x00\x00\x00\x1cftypavif" + b"\x00" * 32, "AVIF"),
    ],
)
def test_other_formats_are_refused_by_name(data: bytes, word: str) -> None:
    error = _error(data)
    assert error.error_type == "unsupported_type"
    assert word in error.message


def test_empty_and_random_bytes_are_refused() -> None:
    assert _error(b"").error_type == "empty"
    assert _error(b"hello world, not an image").error_type == "unsupported_type"


# Truncated and polyglot files.


def test_truncated_png_is_refused() -> None:
    data = files.noisy_png(64, 64)
    error = _error(data[: len(data) // 2])
    assert error.error_type == "truncated"


def test_truncated_jpeg_is_refused() -> None:
    data = files.jpeg(200, 200)
    error = _error(data[: len(data) - 40])
    assert error.error_type == "truncated"


def test_truncated_webp_is_refused() -> None:
    data = files.webp(64, 64)
    assert _error(data[:-10]).error_type == "truncated"


def test_png_with_a_zip_glued_on_is_refused() -> None:
    error = _error(files.png() + b"PK\x03\x04" + b"\x00" * 40)
    assert error.error_type == "polyglot"


def test_png_with_html_appended_is_refused() -> None:
    assert _error(files.png() + files.HTML).error_type == "polyglot"


def test_jpeg_with_trailing_script_is_refused() -> None:
    assert _error(files.jpeg() + b"<script>alert(1)</script>").error_type == "polyglot"


def test_webp_with_trailing_data_is_refused() -> None:
    assert _error(files.webp() + b"<html></html>").error_type == "polyglot"


def test_png_carrying_markup_in_its_head_is_refused() -> None:
    """A text chunk with HTML right after the header is sniffable by a browser."""
    data = files.png()
    chunk_data = b"Comment\x00<html><script>alert(1)</script></html>"
    chunk = (
        struct.pack(">I", len(chunk_data))
        + b"tEXt"
        + chunk_data
        + struct.pack(">I", zlib.crc32(b"tEXt" + chunk_data))
    )
    # Insert after the IHDR chunk (8 signature + 25 IHDR bytes).
    polyglot = data[:33] + chunk + data[33:]
    assert _error(polyglot).error_type == "polyglot"


def test_jpeg_with_small_zero_padding_is_accepted() -> None:
    result = validate_image(files.jpeg() + b"\x00" * 8, LIMITS)
    assert result.kind is validate.JPEG
    result.image.close()


# Limits.


def test_oversize_file_is_refused() -> None:
    limits = UploadLimits(max_file_mb=0.01)  # about 10 KB
    error = _error(files.noisy_png(100, 100), limits)
    assert error.error_type == "too_large"
    assert error.status_code == 413


def test_too_many_pixels_is_refused_before_decoding() -> None:
    limits = UploadLimits(max_pixels=10_000)
    error = _error(files.png(200, 200), limits)
    assert error.error_type == "too_many_pixels"
    assert "200 x 200" in error.message


def _png_header_bomb(width: int, height: int) -> bytes:
    """A tiny PNG whose header claims a huge canvas (a decompression bomb)."""
    data = bytearray(files.png(1, 1))
    ihdr = struct.pack(">II", width, height) + bytes(data[24:29])
    data[16:29] = ihdr
    data[29:33] = struct.pack(">I", zlib.crc32(b"IHDR" + ihdr))
    return bytes(data)


def test_decompression_bomb_header_is_refused() -> None:
    error = _error(_png_header_bomb(100_000, 100_000))
    assert error.error_type == "too_many_pixels"


def test_limits_are_read_from_app_settings(db: object) -> None:
    assert load_limits(db) == UploadLimits()  # type: ignore[arg-type]
    saved = save_limits(db, {"max_files_per_message": 2, "max_file_mb": 1})  # type: ignore[arg-type]
    assert saved.max_files_per_message == 2
    again = load_limits(db)  # type: ignore[arg-type]
    assert again.max_files_per_message == 2
    assert again.max_file_bytes == 1024 * 1024


def test_limits_have_hard_ceilings() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        UploadLimits(max_pixels=500_000_000)
    with pytest.raises(ValidationError):
        UploadLimits(max_files_per_message=0)


# HEIC.


def test_heic_is_refused_with_a_clear_message_without_pillow_heif(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(validate, "heic_supported", lambda: False)
    error = _error(files.HEIC_HEAD)
    assert error.error_type == "heic_unavailable"
    assert "pillow-heif" in error.message
    assert sniff(files.HEIC_HEAD) is validate.HEIC


@pytest.mark.skipif(not validate.heic_supported(), reason="pillow-heif is not installed")
def test_heic_is_converted_when_pillow_heif_is_installed() -> None:
    import io

    import pillow_heif
    from PIL import Image

    pillow_heif.register_heif_opener()
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), (9, 9, 9)).save(buffer, format="HEIF")
    result = validate_image(buffer.getvalue(), LIMITS)
    assert result.kind is validate.HEIC
    assert (result.width, result.height) == (40, 30)
    result.image.close()
