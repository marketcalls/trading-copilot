"""Browser test fixtures: the real app in a subprocess, driven by headless Chromium.

The browser tests are opt-in (``uv run pytest -m browser``) and deselected by
default like the live tests. They need Playwright's Chromium once:
``uv run playwright install chromium``.

``app_server`` starts tests/browser/fake_server.py on a free loopback port
with a temp data dir, fresh random app keys and a random admin password, all
passed through the subprocess environment only. Bars come from the fake
OpenAlgo SDK, so nothing leaves the machine. The process tree is killed and
the temp dir deleted at the end of the session.

Each test gets a fresh browser context logged in through the real /login
form, and fails if the page logged a console error or threw, unless the test
declared that error as expected (a 409 it provokes on purpose). It also fails
if the page ever opened a native alert, confirm or prompt dialog: the app
asks in its own in-page modal (static/js/modal.js), never with those.
Fixtures that build their own page call :func:`fail_on_native_dialogs` too.
"""

from __future__ import annotations

import base64
import contextlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# Screenshots go to a folder outside the repository: they are evidence for a
# run, not source. Override with COPILOT_BROWSER_SHOTS.
DEFAULT_SHOTS = Path(tempfile.gettempdir()) / "trading-copilot-browser-shots"
START_TIMEOUT_S = 60.0

playwright_api = pytest.importorskip("playwright.sync_api")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _random_b64(num_bytes: int = 32) -> str:
    return base64.b64encode(os.urandom(num_bytes)).decode("ascii")


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Stop the server and every child it started (uv, python, uvicorn)."""
    if proc.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603 - fixed arguments, our own child pid
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)],  # noqa: S607
            capture_output=True,
            check=False,
        )
    else:
        proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()


@dataclass(frozen=True)
class AppServer:
    base_url: str
    username: str
    password: str
    shots: Path


@pytest.fixture(scope="session")
def app_server() -> Iterator[AppServer]:
    port = _free_port()
    data_dir = Path(tempfile.mkdtemp(prefix="copilot-browser-"))
    username = "admin"
    password = _random_b64(18)
    env = {k: v for k, v in os.environ.items() if not k.startswith("COPILOT_")}
    env.update(
        {
            "COPILOT_ENCRYPTION_KEY": _random_b64(),
            "COPILOT_PEPPER": _random_b64(),
            "COPILOT_SALT": _random_b64(),
            "COPILOT_HOST": "127.0.0.1",
            "COPILOT_PORT": str(port),
            "COPILOT_DATA_DIR": str(data_dir / "data"),
            "COPILOT_LOG_LEVEL": "WARNING",
            "COPILOT_BROWSER_ADMIN_USER": username,
            "COPILOT_BROWSER_ADMIN_PASSWORD": password,
        }
    )
    log_path = data_dir / "server.log"
    log = log_path.open("wb")
    # Our own module, run with the test interpreter.
    proc = subprocess.Popen(
        [sys.executable, "-m", "tests.browser.fake_server"],
        cwd=PROJECT_ROOT,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
    base_url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + START_TIMEOUT_S
        while True:
            if proc.poll() is not None:
                log.flush()
                raise RuntimeError(
                    "browser test server exited:\n" + log_path.read_text(errors="replace")
                )
            try:
                if httpx.get(base_url + "/login", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline:
                raise RuntimeError("browser test server did not start in time")
            time.sleep(0.3)
        shots = Path(os.environ.get("COPILOT_BROWSER_SHOTS") or DEFAULT_SHOTS)
        shots.mkdir(parents=True, exist_ok=True)
        yield AppServer(base_url=base_url, username=username, password=password, shots=shots)
    finally:
        _kill_tree(proc)
        log.close()
        shutil.rmtree(data_dir, ignore_errors=True)


# Every native dialog any page of the shared browser opened, in order. The
# autouse fixture below fails the test during which one appeared, so the
# guard covers the whole browser suite, popups and fixtures that build their
# own page included, not only the pages that register a handler themselves.
NATIVE_DIALOGS: list[str] = []


def _describe(dialog: Any) -> str:
    return f"native {dialog.type} dialog opened: {dialog.message[:200]}"


def _dismiss(dialog: Any) -> None:
    # Two listeners (the context's and a page's) may both see one dialog;
    # the second dismiss finds it handled already, which is fine.
    with contextlib.suppress(Exception):
        dialog.dismiss()


def _record_dialog(dialog: Any) -> None:
    NATIVE_DIALOGS.append(_describe(dialog))
    _dismiss(dialog)


class _GuardedBrowser:
    """The Playwright browser, with the native dialog guard on every new context."""

    def __init__(self, browser: Any) -> None:
        self._browser = browser

    def new_context(self, *args: Any, **kwargs: Any) -> Any:
        context = self._browser.new_context(*args, **kwargs)
        context.on("dialog", _record_dialog)
        return context

    def new_page(self, *args: Any, **kwargs: Any) -> Any:
        page = self._browser.new_page(*args, **kwargs)
        page.context.on("dialog", _record_dialog)
        return page

    def __getattr__(self, name: str) -> Any:
        return getattr(self._browser, name)


@pytest.fixture(scope="session")
def chromium() -> Iterator[object]:
    with playwright_api.sync_playwright() as pw:
        browser = pw.chromium.launch()
        try:
            yield _GuardedBrowser(browser)
        finally:
            browser.close()


@pytest.fixture(autouse=True)
def _no_native_dialogs() -> Iterator[None]:
    """Fail any browser test during which a page opened a native alert, confirm or prompt."""
    seen = len(NATIVE_DIALOGS)
    yield
    opened = NATIVE_DIALOGS[seen:]
    if opened:
        pytest.fail("\n".join(opened), pytrace=False)


def fail_on_native_dialogs(page: Any, sink: list[str]) -> None:
    """Record (and dismiss) every native dialog the page opens, into ``sink``.

    The fixture then fails the test with that line, like a console error.
    Dismissing keeps the page from hanging on the dialog meanwhile. The
    suite-wide guard (``NATIVE_DIALOGS``) fails the test as well.
    """

    def on_dialog(dialog: Any) -> None:
        sink.append(_describe(dialog))
        _dismiss(dialog)

    page.on("dialog", on_dialog)


def confirm_modal(page: Any, label: str | None = None) -> None:
    """Pick the confirm button of the app's confirmation modal (it must be open)."""
    modal = page.locator("dialog#app-modal[open]")
    modal.wait_for()
    button = modal.locator("[data-modal-confirm]")
    if label is not None:
        assert button.inner_text().strip() == label
    button.click()
    page.wait_for_selector("dialog#app-modal[open]", state="detached")


def cancel_modal(page: Any) -> None:
    """Pick Cancel in the app's confirmation modal (it must be open)."""
    modal = page.locator("dialog#app-modal[open]")
    modal.wait_for()
    modal.locator("[data-modal-cancel]").click()
    page.wait_for_selector("dialog#app-modal[open]", state="detached")


@dataclass
class ConsoleLog:
    errors: list[str] = field(default_factory=list)
    # Substrings of console errors a test provokes on purpose (for example
    # the browser's own "status of 409" line for a deliberate conflict).
    expected: list[str] = field(default_factory=list)

    def unexpected(self) -> list[str]:
        return [e for e in self.errors if not any(x in e for x in self.expected)]


@dataclass
class Session:
    page: object
    console: ConsoleLog
    server: AppServer

    def shot(self, name: str) -> Path:
        path = self.server.shots / f"{name}.png"
        self.page.screenshot(path=str(path))  # type: ignore[attr-defined]
        return path


@pytest.fixture
def session(app_server: AppServer, chromium: object) -> Iterator[Session]:
    context = chromium.new_context(  # type: ignore[attr-defined]
        viewport={"width": 1600, "height": 1000}, color_scheme="light"
    )
    page = context.new_page()
    page.set_default_timeout(15_000)
    console = ConsoleLog()
    page.on("console", lambda m: console.errors.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda e: console.errors.append(f"pageerror: {e}"))
    fail_on_native_dialogs(page, console.errors)
    page.goto(app_server.base_url + "/login")
    page.fill("input[name=username]", app_server.username)
    page.fill("input[name=password]", app_server.password)
    page.click("button[type=submit]")
    page.wait_for_url(lambda url: "/login" not in url)
    try:
        yield Session(page=page, console=console, server=app_server)
        assert console.unexpected() == [], "\n".join(console.unexpected())
    finally:
        context.close()
