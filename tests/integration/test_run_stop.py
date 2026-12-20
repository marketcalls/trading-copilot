"""Stop ends a Reflection run on the server, also while the model sends nothing.

The Learning page's Stop (static/js/learning/stop.js) needs the run id. When
the button is pressed before the stream named the run, it asks
GET /api/learning/runs for the active run and sends
POST /api/learning/runs/{id}/stop with that id. This test drives the same
calls against a model that hangs (it never answers), so only the server
side stop can end the run: the run must end as "stopped", free the
one-run-at-a-time gate, and leave no task behind.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.learning import reflection_runs
from app.services.learning.reflection_runs import GATE
from app.services.llm.chatgpt_plan import ChatGptPlanProvider
from app.services.llm.service import LlmService
from tests.conftest import LoggedIn, create_admin, login_as
from tests.fakes.fake_responses import FakeResponses, StaticCredential
from tests.fixtures.fake_openalgo import FakeOpenAlgo, install_fakes
from tests.fixtures.reflection_fixtures import balance_lessons

PLAN_TOKEN = "fake-plan-token-stop"  # made up for tests


class HangingModel(httpx.AsyncBaseTransport):
    """Delegates to the fake until ``hang`` is set; then a model call never answers."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.hang = False
        self.waiting = threading.Event()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.hang and request.method == "POST":
            self.waiting.set()
            await asyncio.sleep(3600)
        return await self.inner.handle_async_request(request)


@pytest.fixture
def stack(
    settings: Settings, db_path: Any, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[LoggedIn, HangingModel]]:
    # The backstop that cancels a run whose model sends nothing: short here.
    monkeypatch.setattr(reflection_runs, "STOP_GRACE_SECONDS", 0.3)
    app = create_app(settings)
    install_fakes(app, FakeOpenAlgo())
    model = HangingModel(FakeResponses().async_transport())
    with TestClient(app, base_url="http://127.0.0.1:8100", follow_redirects=False) as client:
        app.state.llm_service = LlmService(
            app.state.session_factory,
            app.state.secrets_service,
            providers=[
                ChatGptPlanProvider(credential=StaticCredential(PLAN_TOKEN), async_inner=model)
            ],
        )
        with app.state.session_factory() as db:
            user = create_admin(db, app.state.password_hasher)
            balance_lessons(db, user.id)
        csrf = login_as(client, user.id)
        refreshed = client.post(
            "/settings/models/refresh", headers={"X-CSRF-Token": csrf, "HX-Request": "true"}
        )
        assert refreshed.status_code == 200
        yield LoggedIn(client=client, user=user, csrf=csrf), model
    assert GATE.current() is None


def _wait_for(predicate: Any, seconds: float = 15.0) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_stop_with_the_looked_up_run_id_ends_the_run(
    stack: tuple[LoggedIn, HangingModel],
) -> None:
    logged, model = stack
    client = logged.client
    headers = {"X-CSRF-Token": logged.csrf}
    model.hang = True
    started = client.post("/api/learning/reflect", json={"stream": False}, headers=headers)
    assert started.status_code == 202, started.text
    run_id = started.json()["run_id"]
    assert model.waiting.wait(15), "the run never called the model"

    # What the page does when Stop is pressed before it knows the id.
    active = client.get("/api/learning/runs?limit=1").json()["active"]
    assert active == run_id
    stopped = client.post(f"/api/learning/runs/{active}/stop", json={}, headers=headers)
    assert stopped.json() == {"stopped": True, "run_id": run_id}

    run = _wait_for(
        lambda: (
            (r := client.get(f"/api/learning/runs/{run_id}").json())["status"] != "running" and r
        )
    )
    assert run["status"] == "stopped"
    assert client.get("/api/learning/runs?limit=1").json()["active"] is None
    _wait_for(lambda: GATE.current() is None)

    # A second Stop (pressed twice, or after the end) changes nothing.
    again = client.post(f"/api/learning/runs/{run_id}/stop", json={}, headers=headers)
    assert again.json() == {"stopped": False}

    # The next run can start: the gate was freed cleanly.
    model.hang = False
    model.waiting.clear()
    nxt = client.post("/api/learning/reflect", json={"stream": False}, headers=headers)
    assert nxt.status_code == 202
    _wait_for(
        lambda: (
            client.get(f"/api/learning/runs/{nxt.json()['run_id']}").json()["status"] != "running"
        )
    )


def test_stop_needs_csrf(stack: tuple[LoggedIn, HangingModel]) -> None:
    logged, _model = stack
    assert logged.client.post("/api/learning/runs/x/stop", json={}).status_code == 403
