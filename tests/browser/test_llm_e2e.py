"""Phase 4 end to end: Sign in with ChatGPT, model discovery and probes, in a real browser.

The real app runs in a subprocess (tests/browser/llm_server.py) with
COPILOT_ENV=test, a temp data dir and random app keys. Its two test-only
endpoint variables point at fakes this test process runs on free 127.0.0.1
ports:

* COPILOT_TEST_SIWC_ISSUER: the synthetic issuer (tests/fakes/fake_siwc.py).
  Its authorize page approves at once and redirects the browser to the app's
  loopback listener (127.0.0.1:1455, or an ephemeral port when 1455 is busy).
* COPILOT_TEST_OPENAI_API_BASE: the fake Responses server
  (tests/fakes/fake_responses.py). It accepts only bearers the issuer minted
  and the run's made-up API key, and it "sees" images on vision models only.

Headless Chromium drives the Settings page like a user. The tests run in file
order and share the server; each starts from whatever sign-in state it needs.
The last test searches every page and response body the browser received, the
listener's own pages, the server log and the raw database for any token, ID
token, authorization code, PKCE verifier or API key that was minted during the
run. The process tree is killed and the temp dir deleted at the end.

Opt in with ``uv run pytest -m browser tests/browser/test_llm_e2e.py``.
"""

from __future__ import annotations

import contextlib
import io
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image as PILImage

from app.core.crypto import DerivedKeys
from app.services.llm import probe
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN
from app.services.llm.oauth.constants import SECRET_NAME
from app.services.llm.oauth.record import parse_record
from app.services.secrets_service import SecretsService
from tests.browser.conftest import (
    PROJECT_ROOT,
    START_TIMEOUT_S,
    _free_port,
    _kill_tree,
    _random_b64,
    confirm_modal,
    fail_on_native_dialogs,
)
from tests.browser.llm_server import (
    API_NON_CHAT,
    API_UNKNOWN,
    API_VISION,
    PLAN_NEW,
    PLAN_TEXT_ONLY,
    PLAN_TOOLS_ONLY,
    PLAN_VISION,
)
from tests.fakes.fake_responses import (
    IMAGE_REFUSED_CODE,
    FakeResponses,
    Reply,
    _json,
    _sse,
    input_images,
    stream_events,
    text,
)
from tests.fakes.fake_siwc import SyntheticIssuer

pytestmark = pytest.mark.browser

playwright_api = pytest.importorskip("playwright.sync_api")

EMAIL = "trader@example.com"  # the synthetic issuer's default account
MASKED_EMAIL = "t***r@example.com"
TEST_REPLY = ("Rea", "dy")  # streamed as two deltas


def _plan_listing(*slugs: str) -> list[dict[str, Any]]:
    names = {
        PLAN_VISION: "E2E Tools and Vision",
        PLAN_TOOLS_ONLY: "E2E Tools Only",
        PLAN_TEXT_ONLY: "E2E Text Only",
        PLAN_NEW: "E2E Vision Next",
    }
    listing = [{"slug": s, "display_name": names[s], "visibility": "list"} for s in slugs]
    # A hidden model must never be offered.
    listing.insert(1, {"slug": "e2e-hidden", "display_name": "Hidden", "visibility": "hide"})
    return listing


API_LISTING = [
    {"id": API_VISION, "object": "model", "created": 1_760_000_000, "owned_by": "x"},
    {"id": API_UNKNOWN, "object": "model", "created": 1_700_000_000, "owned_by": "x"},
    {"id": API_NON_CHAT, "object": "model", "created": 1_800_000_000, "owned_by": "x"},
]


def read_probe_image(data: bytes) -> tuple[str, int]:
    """What a vision model would say: the square's colour and the two-digit number."""
    picture = PILImage.open(io.BytesIO(data)).convert("RGB")
    left, top, right, bottom = probe.SQUARE_BOX
    pixel = picture.getpixel(((left + right) // 2, (top + bottom) // 2))
    colour = next(name for name, rgb in probe.COLOURS.items() if rgb == pixel)
    number = 0
    for box in probe.DIGIT_BOXES:
        lit = ""
        for name, (x0, y0, x1, y1) in probe._segment_boxes(box).items():
            if picture.getpixel(((x0 + x1) // 2, (y0 + y1) // 2)) == (0, 0, 0):
                lit += name
        digit = next(d for d, segments in probe.SEGMENTS.items() if set(segments) == set(lit))
        number = number * 10 + digit
    return colour, number


class SeeingFake(FakeResponses):
    """The fake Responses server, with per-model image support.

    Vision models read the probe image and answer it; any other model gets the
    plan's real refusal for an ``input_image``. Text requests stream
    :data:`TEST_REPLY` unless a reply was queued.
    """

    def __init__(self, *, vision: set[str], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.vision = vision

    def _responses(self, body: Any) -> tuple[int, dict[str, str], bytes]:
        if isinstance(body, dict) and body.get("stream") is True:
            model = str(body.get("model"))
            images = input_images(body)
            reply: Reply | None = None
            if images and model not in self.vision:
                return _json(
                    400,
                    {
                        "error": {
                            "message": "Images are not supported for this request.",
                            "type": "invalid_request_error",
                            "code": IMAGE_REFUSED_CODE,
                        }
                    },
                )
            if images:
                colour, number = read_probe_image(images[0])
                reply = text(colour.capitalize(), f" {number}")
            elif not self.pending:
                reply = text(*TEST_REPLY)
            if reply is not None:
                return 200, {"content-type": "text/event-stream"}, _sse(stream_events(model, reply))
        return super()._responses(body)

    def responses_for(self, model: str) -> list[Any]:
        return [
            r
            for r in self.requests
            if r.path.endswith("/responses")
            and isinstance(r.body, dict)
            and r.body.get("model") == model
        ]


@dataclass
class Stack:
    base_url: str
    username: str
    password: str
    issuer: SyntheticIssuer
    fake: SeeingFake
    api_key: str
    data_dir: Path
    log_path: Path
    env: dict[str, str]
    shots: Path
    # Every page and response body the browser saw, for the leak check.
    seen: list[str] = field(default_factory=list)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "data" / "copilot.db"

    def secrets_service(self) -> SecretsService:
        keys = DerivedKeys.from_master(
            _b64(self.env["COPILOT_ENCRYPTION_KEY"]), _b64(self.env["COPILOT_SALT"])
        )
        return SecretsService(keys.secret_box)

    def sealed_record(self) -> dict[str, Any] | None:
        """The sign-in row, opened with this run's keys, or None when the row is absent."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        engine = create_engine(f"sqlite:///{self.db_path.as_posix()}")
        try:
            with Session(engine) as db:
                value = self.secrets_service().get(db, SECRET_NAME)
        finally:
            engine.dispose()
        if value is None:
            return None
        record = parse_record(value)
        assert record is not None, "the sign-in row does not parse"
        return {"signed_in": record.tokens is not None, "email": record.email}

    def secret_row_exists(self) -> bool:
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            row = conn.execute("SELECT 1 FROM secrets WHERE name = ?", (SECRET_NAME,)).fetchone()
        return row is not None


def _b64(value: str) -> bytes:
    import base64

    return base64.b64decode(value)


@pytest.fixture(scope="module")
def stack() -> Iterator[Stack]:
    issuer = SyntheticIssuer()
    api_key = "fake-e2e-key-" + secrets.token_hex(16)  # made up per run
    fake = SeeingFake(
        vision={PLAN_VISION, PLAN_NEW, API_VISION},
        models=_plan_listing(PLAN_VISION, PLAN_TOOLS_ONLY, PLAN_TEXT_ONLY),
        api_models=API_LISTING,
        tokens=issuer.access_tokens,  # live view: only bearers the issuer minted
        api_keys={api_key},
    )
    port = _free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="copilot-llm-e2e-"))
    password = _random_b64(18)
    with contextlib.ExitStack() as exits:
        # Callbacks run last-in first-out: the temp dir goes after the server
        # is killed and the log file is closed (Windows cannot delete an open file).
        exits.callback(shutil.rmtree, data_dir, ignore_errors=True)
        exits.callback(issuer.close)
        api_base = exits.enter_context(fake.serve())
        env = {k: v for k, v in os.environ.items() if not k.startswith("COPILOT_")}
        env.update(
            {
                "COPILOT_ENCRYPTION_KEY": _random_b64(),
                "COPILOT_PEPPER": _random_b64(),
                "COPILOT_SALT": _random_b64(),
                "COPILOT_HOST": "127.0.0.1",
                "COPILOT_PORT": str(port),
                "COPILOT_DATA_DIR": str(data_dir / "data"),
                "COPILOT_LOG_LEVEL": "INFO",
                "COPILOT_BROWSER_ADMIN_USER": "admin",
                "COPILOT_BROWSER_ADMIN_PASSWORD": password,
                # The documented test-only overrides (README, Phase 4).
                "COPILOT_ENV": "test",
                "COPILOT_TEST_SIWC_ISSUER": issuer.origin,
                "COPILOT_TEST_OPENAI_API_BASE": api_base,
            }
        )
        log_path = data_dir / "server.log"
        log = exits.enter_context(log_path.open("wb"))
        proc = subprocess.Popen(
            [sys.executable, "-m", "tests.browser.llm_server"],
            cwd=PROJECT_ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        exits.callback(_kill_tree, proc)
        base_url = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                log.flush()
                raise RuntimeError("e2e server exited:\n" + log_path.read_text(errors="replace"))
            with contextlib.suppress(httpx.HTTPError):
                if httpx.get(base_url + "/login", timeout=2).status_code == 200:
                    break
            if time.monotonic() > deadline:
                raise RuntimeError("e2e server did not start in time")
            time.sleep(0.3)
        shots = Path(
            os.environ.get("COPILOT_BROWSER_SHOTS")
            or Path(tempfile.gettempdir()) / "trading-copilot-browser-shots"
        )
        shots.mkdir(parents=True, exist_ok=True)
        yield Stack(
            base_url=base_url,
            username="admin",
            password=password,
            issuer=issuer,
            fake=fake,
            api_key=api_key,
            data_dir=data_dir,
            log_path=log_path,
            env=env,
            shots=shots,
        )


@dataclass
class UI:
    """One logged-in browser page plus the capture hooks for the leak check."""

    page: Any
    context: Any
    stack: Stack
    responses: list[Any] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def capture(self) -> None:
        """Keep the current DOM and every response body received so far."""
        self.stack.seen.append(self.page.content())
        pending, self.responses = self.responses, []
        for response in pending:
            with contextlib.suppress(Exception):
                self.stack.seen.append(response.text())

    def shot(self, name: str) -> None:
        self.page.screenshot(path=str(self.stack.shots / f"llm-{name}.png"))

    def goto(self, path: str) -> None:
        self.page.goto(self.stack.base_url + path)
        self.capture()

    def flash(self) -> str:
        return " ".join(
            self.page.locator(
                ".alert-success, .alert-error, .alert-warning, .alert-info"
            ).all_inner_texts()
        )

    def post_form(self, path: str, data: dict[str, str]) -> tuple[int, str]:
        status, body = self.page.evaluate(
            """async ([path, data]) => {
              const token = document.querySelector('meta[name="csrf-token"]').content;
              const r = await fetch(path, { method: 'POST', credentials: 'same-origin',
                headers: { 'X-CSRF-Token': token, 'HX-Request': 'true' },
                body: new URLSearchParams(data) });
              return [r.status, await r.text()];
            }""",
            [path, data],
        )
        self.stack.seen.append(body)
        return int(status), str(body)


@pytest.fixture
def ui(stack: Stack, chromium: Any) -> Iterator[UI]:
    context = chromium.new_context(viewport={"width": 1600, "height": 1100})
    page = context.new_page()
    page.set_default_timeout(20_000)
    view = UI(page=page, context=context, stack=stack)
    # Confirmations use the in-page modal; a native dialog fails the test.
    fail_on_native_dialogs(page, view.errors)
    page.on("console", lambda m: view.errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: view.errors.append(f"pageerror: {e}"))
    context.on(
        "response",
        lambda r: view.responses.append(r) if r.url.startswith(stack.base_url) else None,
    )
    page.goto(stack.base_url + "/login")
    page.fill("input[name=username]", stack.username)
    page.fill("input[name=password]", stack.password)
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: "/login" not in url)
    try:
        yield view
        view.capture()
        assert view.errors == [], "\n".join(view.errors)
    finally:
        context.close()


# Steps shared by the tests.


def panel_text(ui: UI) -> str:
    return str(ui.page.inner_text("#chatgpt-panel"))


def sign_in(ui: UI) -> None:
    """Click Sign in with ChatGPT and let the browser follow the authorize URL."""
    ui.goto("/settings?tab=secrets")
    button = ui.page.locator("[data-chatgpt-signin]").first
    with ui.context.expect_page() as popup_info:
        button.click()
    popup = popup_info.value
    # Issuer authorize page, 302 to the loopback listener, which answers.
    popup.wait_for_url(re.compile(r"^http://127\.0\.0\.1:\d+/auth/callback\?"))
    popup.wait_for_load_state()
    callback_page = popup.content()
    ui.stack.seen.append(callback_page)
    assert "Trading Copilot" in callback_page
    popup.close()
    # The panel polls every 2 s while waiting, then shows "Signed in". The
    # masked email alone is not enough: it stays visible after a plain sign-out.
    ui.page.wait_for_selector("#chatgpt-panel .badge-success")
    ui.page.wait_for_selector("[data-testid=chatgpt-email]")
    ui.capture()


def sign_out(ui: UI, *, forget: bool = False) -> None:
    ui.goto("/settings?tab=secrets")
    label = "Sign out and forget account" if forget else "Sign out"
    ui.page.get_by_role("button", name=label, exact=True).click()
    confirm_modal(ui.page, "Sign out and forget" if forget else "Sign out")
    ui.page.wait_for_selector("#chatgpt-panel [data-chatgpt-signin]")
    ui.capture()


def ensure_signed_in(ui: UI) -> None:
    ui.goto("/settings?tab=secrets")
    if ui.page.locator("#chatgpt-panel .badge-success").count() == 0:
        sign_in(ui)


def open_models(ui: UI) -> None:
    ui.goto("/settings?tab=models")
    ui.page.wait_for_selector("#models-panel")
    ui.capture()


def refresh_models(ui: UI) -> None:
    ui.page.get_by_role("button", name="Refresh models").click()
    ui.page.wait_for_function(
        "() => [...document.querySelectorAll('.alert-success, .alert-error, .alert-warning')]"
        ".some(e => /refresh/i.test(e.textContent))"
    )
    ui.page.wait_for_load_state("networkidle")
    ui.capture()


def row(ui: UI, slug: str) -> Any:
    return ui.page.locator(f"tr[data-slug='{slug}']")


def click_in_row(ui: UI, slug: str, label: str) -> None:
    row(ui, slug).get_by_role("button", name=label).click()
    ui.page.wait_for_load_state("networkidle")


def wait_for(predicate: Callable[[], bool], timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        time.sleep(0.1)


# The tests, in the order a user would go.


def test_sign_in_shows_connected_with_a_masked_email(ui: UI, stack: Stack) -> None:
    ui.goto("/settings?tab=secrets")
    assert "Not signed in" in panel_text(ui)
    sign_in(ui)
    text_now = panel_text(ui)
    assert "Signed in" in text_now
    assert ui.page.inner_text("[data-testid=chatgpt-email]").strip() == MASKED_EMAIL
    assert EMAIL not in ui.page.content()
    assert "Valid until" in text_now
    # The app registered itself through dynamic_agent_client with its own hint
    # and exchanged the code once, with PKCE.
    exchanges = stack.issuer.token_posts("authorization_code")
    assert len(exchanges) == 1 and exchanges[0]["code_verifier"]
    authorize = [path for method, path, _ in stack.issuer.requests if "/authorize" in path]
    assert authorize and "agent_name_hint=trading-copilot" in authorize[-1]
    assert "client_id=dynamic_agent_client" in authorize[-1]
    # Sealed in the secrets table under its own name.
    sealed = stack.sealed_record()
    assert sealed == {"signed_in": True, "email": EMAIL}
    ui.shot("signed-in")


def test_refresh_models_default_notice_and_switch(ui: UI, stack: Stack) -> None:
    ensure_signed_in(ui)
    open_models(ui)
    assert "Using ChatGPT plan" in ui.page.inner_text("[data-testid=active-provider]")
    refresh_models(ui)
    plan = ui.page.locator(f"section[data-provider={PROVIDER_PLAN}]")
    slugs = plan.locator("tr[data-slug]").evaluate_all("rows => rows.map(r => r.dataset.slug)")
    assert slugs == [PLAN_VISION, PLAN_TOOLS_ONLY, PLAN_TEXT_ONLY]  # server order, hidden dropped
    assert "e2e-hidden" not in ui.page.content()
    # Capabilities really differ, from the curated table.
    vision_cells = [row(ui, s).locator("td").nth(2).inner_text().strip() for s in slugs]
    tools_cells = [row(ui, s).locator("td").nth(1).inner_text().strip() for s in slugs]
    assert vision_cells == ["Yes", "No", "No"]
    assert tools_cells == ["Yes", "Yes", "No"]
    # The rule: the newest model with tool calling and vision.
    assert f"Default {PLAN_VISION} (automatic)" in plan.inner_text()
    assert ui.page.locator("[data-testid=models-notice]").count() == 0
    # The model list went to the fake with the plan bearer the issuer minted.
    listing = [r for r in stack.fake.requests if r.path.endswith("/models")]
    assert listing and listing[-1].bearer in stack.issuer.access_tokens
    ui.shot("models-first-refresh")

    # A newer model appears: the default stays, a notice offers the switch.
    stack.fake.models = _plan_listing(PLAN_VISION, PLAN_TOOLS_ONLY, PLAN_TEXT_ONLY, PLAN_NEW)
    time.sleep(1.1)  # a later first_seen than the first three
    refresh_models(ui)
    plan = ui.page.locator(f"section[data-provider={PROVIDER_PLAN}]")
    assert f"Default {PLAN_VISION} (automatic)" in plan.inner_text()
    notice = ui.page.locator("[data-testid=models-notice]")
    assert PLAN_NEW in notice.inner_text() or "E2E Vision Next" in notice.inner_text()

    # Every page shows the notice with a one-click switch.
    ui.goto("/")
    top = ui.page.locator("[data-testid=model-notice]")
    top.wait_for()
    ui.shot("model-notice")
    top.get_by_role("button", name=f"Switch to {PLAN_NEW}").click()
    ui.page.wait_for_function("() => !document.querySelector('[data-testid=model-notice]')")
    open_models(ui)
    plan = ui.page.locator(f"section[data-provider={PROVIDER_PLAN}]")
    assert f"Default {PLAN_NEW}" in plan.inner_text()
    assert "(automatic)" not in plan.locator(".card-header").inner_text()


def test_per_agent_override(ui: UI) -> None:
    ensure_signed_in(ui)
    open_models(ui)
    form = ui.page.locator("form:has(#override-analyst)")
    form.locator("select").select_option(PLAN_TOOLS_ONLY)
    form.get_by_role("button", name="Save").click()
    ui.page.wait_for_function("() => /Analyst now uses/.test(document.body.textContent)")
    open_models(ui)
    assert ui.page.locator("#override-analyst").input_value() == PLAN_TOOLS_ONLY
    assert ui.page.locator("#override-research").input_value() == ""


def test_test_model_streams_text(ui: UI, stack: Stack) -> None:
    ensure_signed_in(ui)
    open_models(ui)
    before = len(stack.fake.responses_for(PLAN_NEW))
    click_in_row(ui, PLAN_NEW, "Test model")
    ui.page.wait_for_function(f"() => /{PLAN_NEW} answered in/.test(document.body.textContent)")
    assert "Ready" in ui.flash()
    sent = stack.fake.responses_for(PLAN_NEW)[before:]
    assert len(sent) == 1
    body = sent[0].body
    assert body["stream"] is True and body["store"] is False
    assert sent[0].bearer in stack.issuer.access_tokens
    assert "OK" in row(ui, PLAN_NEW).locator("td").nth(6).inner_text()
    ui.capture()


def test_image_probe_passes_on_vision_and_fails_on_non_vision(ui: UI, stack: Stack) -> None:
    ensure_signed_in(ui)
    open_models(ui)
    click_in_row(ui, PLAN_VISION, "Test image support")
    ui.page.wait_for_function(
        f"() => /{PLAN_VISION} read the test image correctly/.test(document.body.textContent)"
    )
    click_in_row(ui, PLAN_TOOLS_ONLY, "Test image support")
    ui.page.wait_for_function(
        f"() => /{PLAN_TOOLS_ONLY} did not pass the image test/.test(document.body.textContent)"
    )
    # Both probes really sent a PNG.
    for slug in (PLAN_VISION, PLAN_TOOLS_ONLY):
        images = [input_images(r.body) for r in stack.fake.responses_for(slug)]
        assert any(i and i[0].startswith(b"\x89PNG") for i in images)
    # Recorded per model: still there after a reload.
    open_models(ui)
    assert "Passed" in row(ui, PLAN_VISION).locator("td").nth(5).inner_text()
    assert "Failed" in row(ui, PLAN_TOOLS_ONLY).locator("td").nth(5).inner_text()
    assert "Not tested" in row(ui, PLAN_TEXT_ONLY).locator("td").nth(5).inner_text()
    with contextlib.closing(sqlite3.connect(stack.db_path)) as conn:
        rows = dict(
            conn.execute(
                "SELECT slug, vision_probe FROM llm_models"
                " WHERE provider = ? AND probed_at IS NOT NULL",
                (PROVIDER_PLAN,),
            ).fetchall()
        )
    assert rows == {PLAN_VISION: "passed", PLAN_TOOLS_ONLY: "failed"}
    ui.shot("image-probe")


def test_expired_access_token_is_refreshed_once_for_five_concurrent_callers(
    ui: UI, stack: Stack
) -> None:
    issuer = stack.issuer
    ui.goto("/settings?tab=secrets")
    if ui.page.locator("#chatgpt-panel .badge-success").count():
        sign_out(ui)
    # Sign in again with an access token that is inside the 60 s renewal
    # margin two seconds later. This also covers "sign out and back in".
    issuer.knobs.exchange_expires_in = 62
    try:
        sign_in(ui)
    finally:
        issuer.knobs.exchange_expires_in = 3600
    time.sleep(2.5)
    refreshes_before = len(issuer.token_posts("refresh_token"))
    tokens_before = set(issuer.access_tokens)
    requests_before = len(stack.fake.responses_for(PLAN_NEW))
    issuer.knobs.refresh_delay = 1.0  # keep the refresh in flight while all five arrive
    try:
        statuses = ui.page.evaluate(
            """async (slug) => {
              const token = document.querySelector('meta[name="csrf-token"]').content;
              const one = () => fetch('/settings/models/' + slug + '/test', {
                method: 'POST', credentials: 'same-origin',
                headers: { 'X-CSRF-Token': token, 'HX-Request': 'true' },
                body: new URLSearchParams({ provider: 'chatgpt_plan' }) });
              const answers = await Promise.all([one(), one(), one(), one(), one()]);
              return Promise.all(answers.map(async (r) => [r.status, await r.text()]));
            }""",
            PLAN_NEW,
        )
    finally:
        issuer.knobs.refresh_delay = 0.0
    for status, body in statuses:
        stack.seen.append(body)
        assert status == 200
        assert f"{PLAN_NEW} answered in" in body
    assert len(issuer.token_posts("refresh_token")) == refreshes_before + 1
    sent = stack.fake.responses_for(PLAN_NEW)[requests_before:]
    assert len(sent) == 5
    bearers = {r.bearer for r in sent}
    assert len(bearers) == 1, "all five callers must use the one renewed token"
    assert bearers.pop() not in tokens_before
    # The renewed record was saved.
    assert stack.sealed_record() == {"signed_in": True, "email": EMAIL}


def test_sign_out_revokes_and_forget_removes_the_row(ui: UI, stack: Stack) -> None:
    ensure_signed_in(ui)
    revoked_before = len(stack.issuer.revoked)
    sign_out(ui)
    assert "Not signed in" in panel_text(ui)
    assert len(stack.issuer.revoked) == revoked_before + 1
    revoked = stack.issuer.revoked[-1]
    assert revoked["token"] in stack.issuer.grants  # the refresh token was revoked
    # Tokens are gone; only the registration (no token) may stay for re-sign-in.
    assert stack.sealed_record() in (None, {"signed_in": False, "email": EMAIL})
    if stack.secret_row_exists():
        ui.page.get_by_role("button", name="Forget saved account").click()
        confirm_modal(ui.page, "Sign out and forget")
        ui.page.wait_for_function(
            "() => !/Forget saved account/"
            ".test(document.querySelector('#chatgpt-panel').textContent)"
        )
        ui.capture()
    assert not stack.secret_row_exists()
    # Model calls on the plan now stop locally: nothing is sent.
    open_models(ui)
    assert "Using ChatGPT plan" not in ui.page.inner_text("[data-testid=active-provider]")


def test_openai_api_key_fallback(ui: UI, stack: Stack) -> None:
    ui.goto("/settings?tab=secrets")
    if ui.page.locator("#chatgpt-panel .badge-success").count():
        sign_out(ui, forget=True)
    open_models(ui)
    assert "No provider set up" in ui.page.inner_text("[data-testid=active-provider]")
    ui.page.fill("#openai_api_key", stack.api_key)
    ui.page.get_by_role("button", name="Save key").click()
    ui.page.wait_for_selector("[data-testid=openai-key-fingerprint]")
    assert stack.api_key not in ui.page.content()
    assert ui.page.locator("#openai_api_key").input_value() == ""
    assert "Using OpenAI API key" in ui.page.inner_text("[data-testid=active-provider]")
    refresh_models(ui)
    api = ui.page.locator(f"section[data-provider={PROVIDER_KEY}]")
    slugs = api.locator("tr[data-slug]").evaluate_all("rows => rows.map(r => r.dataset.slug)")
    assert slugs == [API_VISION, API_UNKNOWN]  # newest created first, non-chat id dropped
    assert f"Default {API_VISION}" in api.inner_text()
    before = len(stack.fake.responses_for(API_VISION))
    click_in_row(ui, API_VISION, "Test model")
    ui.page.wait_for_function(f"() => /{API_VISION} answered in/.test(document.body.textContent)")
    sent = stack.fake.responses_for(API_VISION)[before:]
    assert len(sent) == 1 and sent[0].bearer == stack.api_key
    # The plan rules (forced streaming, dropped fields) are not applied to the key path,
    # but the key never reaches the page or the log.
    ui.shot("api-key-fallback")
    # Remove the key again so the leak check also covers the delete path.
    ui.page.get_by_role("button", name="Delete key").click()
    confirm_modal(ui.page, "Delete key")
    ui.page.wait_for_function(
        "() => !document.querySelector('[data-testid=openai-key-fingerprint]')"
    )
    ui.capture()


def test_no_secret_in_any_page_response_log_or_raw_database(stack: Stack) -> None:
    issuer = stack.issuer
    with issuer.lock:
        secrets_minted = set(issuer.access_tokens) | set(issuer.grants) | set(issuer.id_tokens)
    for form in issuer.token_posts("authorization_code"):
        secrets_minted.update({form["code"], form["code_verifier"]})
    secrets_minted.add(stack.api_key)
    assert len(secrets_minted) > 6  # the run really minted tokens
    assert stack.seen, "no pages were captured"
    pages = "\n".join(stack.seen)
    logs = stack.log_path.read_text(encoding="utf-8", errors="replace")
    for path in (stack.data_dir / "data" / "logs").glob("*"):
        logs += path.read_text(encoding="utf-8", errors="replace")
    assert "GET /settings" in logs or "/settings" in logs  # the log is not empty
    raw_db = b"".join(p.read_bytes() for p in stack.db_path.parent.glob("copilot.db*"))
    for value in secrets_minted:
        assert value not in pages, "a token or key reached a page"
        assert value not in logs, "a token or key reached the server log"
        assert value.encode() not in raw_db, "a token or key is stored unencrypted"
    # The fake saw the SDK's placeholder key never; only real bearers.
    assert all(r.bearer != "copilot-placeholder" for r in stack.fake.requests)
