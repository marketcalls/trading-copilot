"""Small generated image files for the attachment tests (no fixtures on disk)."""

from __future__ import annotations

import io

from PIL import Image, PngImagePlugin

# EXIF tags used to prove metadata is stripped.
TAG_ORIENTATION = 0x0112
TAG_MAKE = 0x010F
TAG_GPS_IFD = 0x8825


def png(width: int = 40, height: int = 30, color: tuple[int, ...] = (10, 120, 200)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def png_with_text(width: int = 40, height: int = 30) -> bytes:
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "secret camera note")
    info.add_text("Author", "someone")
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (1, 2, 3)).save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


def rgba_png(width: int = 40, height: int = 30) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGBA", (width, height), (200, 10, 10, 128)).save(buffer, format="PNG")
    return buffer.getvalue()


def jpeg(
    width: int = 40, height: int = 30, *, exif: bool = False, orientation: int | None = None
) -> bytes:
    image = Image.new("RGB", (width, height), (200, 100, 50))
    buffer = io.BytesIO()
    if exif or orientation is not None:
        data = Image.Exif()
        data[TAG_MAKE] = "TestCam"
        if orientation is not None:
            data[TAG_ORIENTATION] = orientation
        if exif:
            data[TAG_GPS_IFD] = {1: "N", 2: (12.0, 58.0, 0.0)}
        image.save(buffer, format="JPEG", exif=data.tobytes(), quality=90)
    else:
        image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


def webp(width: int = 40, height: int = 30) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (0, 200, 0)).save(buffer, format="WEBP")
    return buffer.getvalue()


def gif(width: int = 10, height: int = 10) -> bytes:
    buffer = io.BytesIO()
    Image.new("P", (width, height), 3).save(buffer, format="GIF")
    return buffer.getvalue()


def bmp(width: int = 10, height: int = 10) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height)).save(buffer, format="BMP")
    return buffer.getvalue()


def noisy_png(width: int, height: int) -> bytes:
    """A PNG that does not compress well (for size limits)."""
    import random

    rng = random.Random(7)  # deterministic test data, not security
    image = Image.frombytes("RGB", (width, height), rng.randbytes(width * height * 3))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


SVG = (
    b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg" width="10" height="10">'
    b"<script>alert(1)</script></svg>"
)
HTML = b"<!doctype html><html><body><script>alert(1)</script></body></html>"
# An ISO base media header with the HEIC brand (enough for the sniffer).
HEIC_HEAD = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64


# An EXIF block whose TIFF header is damaged ("XM" instead of "MM" or "II"):
# Pillow decodes the pixels but raises SyntaxError when it parses the EXIF.
BAD_EXIF = (
    b"XM\x00*\x00\x00\x00\x08\x00\x01\x12\x01\x03\x00\x01\x00\x00\x00\x06\x00\x00\x00\x00\x00"
    b"\x00\x00"
)


def png_bad_exif(width: int = 64, height: int = 48) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (5, 6, 7)).save(buffer, format="PNG", exif=BAD_EXIF)
    return buffer.getvalue()


def webp_bad_exif(width: int = 64, height: int = 48) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (5, 6, 7)).save(buffer, format="WEBP", exif=BAD_EXIF)
    return buffer.getvalue()


def big_rgba_png(width: int = 8000, height: int = 5000) -> bytes:
    """A small file that decodes to a large canvas (the memory test)."""
    buffer = io.BytesIO()
    Image.new("RGBA", (width, height), (10, 20, 30, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


def progressive_jpeg_with_scans(scans: int) -> bytes:
    """A baseline JPEG with extra start-of-scan markers spliced into an APP segment.

    Only the marker count matters to the scan guard, which runs before decoding.
    """
    base = jpeg(16, 16)
    payload = b"\xff\xda" * scans
    segment = b"\xff\xe9" + (len(payload) + 2).to_bytes(2, "big") + payload
    return base[:2] + segment + base[2:]
