"""Phase 6 chat composer: image attachments, Teach mode, lessons, lightbox.

The behaviour lives in static/js/chat/attach.js, teach.js and lightbox.js
(pure helpers unit tested under node in tests/js/chat_attach.test.mjs).
These tests cover the server-rendered part and the source-level rules: the
composer renders the attach controls and templates, nothing is inline (CSP),
images are only ever shown from same-origin authenticated URLs, uploads
carry the CSRF header, and image-estimated prices are labelled.
"""

from __future__ import annotations

import re
from pathlib import Path

from app.templating import templates
from tests.conftest import LoggedIn

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "app" / "static"
CHAT_JS = STATIC / "js" / "chat"
JS_TYPES = ("text/javascript", "application/javascript")
NEW_MODULES = ("attach.js", "lightbox.js", "teach.js")


def _code_only(source: str) -> str:
    """The source without comments, so prose about a rule never trips its check."""
    source = re.sub(r"/\*.*?\*/", "", source, flags=re.S)
    return re.sub(r"(?m)^\s*//.*$|\s//\s.*$", "", source)


def _code(name: str) -> str:
    return _code_only((CHAT_JS / name).read_text("utf-8"))


def _panel(page: str) -> str:
    start = page.index('id="chat-root"')
    return page[start : page.index("</aside>", start)]


def test_composer_renders_the_attach_controls(admin_client: LoggedIn) -> None:
    panel = _panel(admin_client.client.get("/workspace").text)
    for marker in (
        'id="chat-attach"',
        'id="chat-file"',
        'id="chat-attachments"',
        'id="chat-attach-note"',
        'id="chat-drop"',
        'id="chat-tpl-attachment"',
        'id="chat-tpl-user-image"',
        'id="chat-tpl-lesson"',
        'data-slot="attachments"',
        'data-slot="attach-state"',
        'data-slot="lessons"',
        'data-field="caption"',
        'data-field="symbol"',
        'data-field="exchange"',
        'data-field="timeframe"',
        'data-field="range_from"',
        'data-field="range_to"',
        "data-attach-remove",
        "Paste or drop images to attach them.",
    ):
        assert marker in panel, marker
    file_input = re.search(r'<input type="file" id="chat-file"[^>]*>', panel)
    assert file_input
    tag = file_input.group(0)
    assert " multiple" in tag and " hidden" in tag
    accept = re.search(r'accept="([^"]+)"', tag)
    assert accept
    types = accept.group(1).split(",")
    for wanted in ("image/png", "image/jpeg", "image/webp", "image/heic"):
        assert wanted in types, wanted
    # SVG and GIF are never offered (the server refuses them by magic bytes too).
    assert not any("svg" in t or "gif" in t for t in types)
    # The drop overlay and the empty strip start hidden.
    assert re.search(r'<div id="chat-drop"[^>]*\bhidden\b', panel)
    assert re.search(r'<ul id="chat-attachments"[^>]*\bhidden\b', panel)


def test_teach_toggle_and_banner(admin_client: LoggedIn) -> None:
    panel = _panel(admin_client.client.get("/workspace").text)
    toggle = re.search(r'<button type="button" id="chat-teach"[^>]*>', panel, re.S)
    assert toggle
    assert 'aria-pressed="false"' in toggle.group(0)
    assert 'aria-controls="chat-teach-banner"' in toggle.group(0)
    assert re.search(r'<div id="chat-teach-banner"[^>]*\bhidden\b', panel)
    assert 'href="/lessons"' in panel


def test_attach_ui_has_no_inline_script_style_or_handlers(admin_client: LoggedIn) -> None:
    page = admin_client.client.get("/workspace").text
    assert re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page) is None
    panel = _panel(page)
    assert " style=" not in panel and "<style" not in panel
    assert re.search(r"\son[a-z]+=", panel) is None
    assert "javascript:" not in panel
    # Templates carry no image source: thumbnails are set from server URLs.
    assert re.search(r"<img[^>]*\ssrc=", panel) is None


def test_limits_reach_the_composer_as_data_attributes(admin_client: LoggedIn) -> None:
    default = templates.env.get_template("partials/chat/_panel.html").render()
    assert 'data-upload-per-file-mb=""' in default
    html = templates.env.get_template("partials/chat/_panel.html").render(
        upload_limits={
            "max_file_mb": 8,
            "max_files_per_message": 4,
            "max_total_mb": 20,
            "max_pixels": 50000000,
        }
    )
    assert 'data-upload-per-file-mb="8"' in html
    assert 'data-upload-per-message="4"' in html
    assert 'data-upload-total-mb="20"' in html
    assert 'data-upload-max-pixels="50000000"' in html
    # The workspace page passes the stored limits (defaults here).
    panel = _panel(admin_client.client.get("/workspace").text)
    assert re.search(r'data-upload-per-message="\d+"', panel)
    assert re.search(r'data-upload-max-pixels="\d+"', panel)


def test_new_modules_are_served_as_javascript(admin_client: LoggedIn) -> None:
    for name in NEW_MODULES:
        response = admin_client.client.get(f"/static/js/chat/{name}")
        assert response.status_code == 200, name
        assert response.headers["content-type"].split(";")[0] in JS_TYPES, name


def test_chat_module_wires_the_new_modules() -> None:
    chat = _code("chat.js")
    assert 'from "./attach.js"' in chat
    assert 'from "./teach.js"' in chat
    assert 'from "./lightbox.js"' in chat
    assert 'case "attachments"' in chat
    assert 'case "lesson"' in chat
    assert '"no_vision"' in chat
    assert "attachment_ids" in _code("attach.js")


def test_uploads_send_csrf_and_check_magic_bytes_first() -> None:
    attach = _code("attach.js")
    assert 'UPLOAD_URL = "/api/attachments"' in attach
    assert '"X-CSRF-Token"' in attach
    assert 'xhr.open("POST", UPLOAD_URL)' in attach
    # The type comes from the bytes, checked before any upload starts.
    add = attach[attach.index("async addFiles(") :]
    assert add.index("sniffImageType(") < add.index("this.upload(")
    assert "file.type" not in add


def test_images_only_from_authenticated_same_origin_urls() -> None:
    for name in ("attach.js", "lightbox.js", "chat.js"):
        code = _code(name)
        # CSP img-src 'self': no blob: or data: previews, no remote images.
        assert "createObjectURL" not in code, name
        assert "readAsDataURL" not in code, name
        assert "innerHTML" not in code, name
        assert 'setAttribute("style"' not in code, name
        assert ".style." not in code, name
    assert "/attachments/" in _code("attach.js")
    assert "isAllowedImageUrl" in _code("lightbox.js")


def test_lightbox_is_a_modal_dialog_with_keyboard_support() -> None:
    box = _code("lightbox.js")
    assert 'createElement("dialog")' in box
    assert "showModal()" in box
    assert '"ArrowLeft"' in box and '"ArrowRight"' in box
    assert ".focus()" in box


def test_teach_posts_to_the_session_route() -> None:
    teach = _code("teach.js")
    assert "/api/chat/sessions/" in teach and "/teach" in teach
    assert "aria-pressed" in teach


def _item(annotation: dict) -> str:
    return templates.env.get_template("partials/_annotation_item.html").render(
        annotation=annotation,
        symbol="NIFTY",
        exchange="NSE_INDEX",
        timeframe="D",
        include_rejected=False,
        csrf_field=lambda: "",
    )


def _annotation(status: str, source: str) -> dict:
    return {
        "id": "a1",
        "version": 1,
        "status": status,
        "author": "agent",
        "tool": "hline",
        "semantic": "resistance",
        "timeframe": "D",
        "label": "Upper edge",
        "points": [{"time": 1_700_000_000, "price": 22600.0, "price_source": source}],
    }


def test_annotation_panel_badges_image_estimated_prices() -> None:
    assert "estimated from image" in _item(_annotation("proposed", "estimated_image"))
    assert "estimated from image" in _item(_annotation("rejected", "estimated_image"))
    assert "estimated from image" not in _item(_annotation("accepted", "estimated_image"))
    # Per point: an edited drawing keeps the label while a point is still an estimate.
    assert "estimated from image" in _item(_annotation("edited", "estimated_image"))
    assert "estimated from image" not in _item(_annotation("edited", "human"))
    assert "estimated from image" not in _item(_annotation("proposed", "snapped"))
    no_points = _annotation("proposed", "tool")
    no_points["points"] = [{"time": 1, "price": 1.0}]
    assert "estimated from image" not in _item(no_points)


def test_drawings_label_image_estimated_prices() -> None:
    native = (STATIC / "js" / "workspace" / "native.js").read_text("utf-8")
    assert 'ESTIMATED_IMAGE_TEXT = "estimated from image"' in native
    assert 'p.price_source === "estimated_image"' in native


def test_no_dashes_or_emoji_in_phase6_sources() -> None:
    files = [CHAT_JS / n for n in NEW_MODULES]
    files += [ROOT / "tests" / "js" / "chat_attach.test.mjs", Path(__file__)]
    files.append(ROOT / "app" / "templates" / "partials" / "_annotation_item.html")
    for path in files:
        text = path.read_text("utf-8")
        assert "\u2013" not in text and "\u2014" not in text, path.name
        assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", text), path.name
