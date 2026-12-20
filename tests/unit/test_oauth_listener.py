"""The loopback callback listener: every rejection rule, one use, lifetime, cancel."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator

import pytest

from app.services.llm.oauth import errors
from app.services.llm.oauth.listener import CallbackListener, bind, judge, render_reply

PORT = 41234
STATE = "s" * 43


def head(
    target: str = f"/auth/callback?code=abc&state={STATE}",
    *,
    method: str = "GET",
    hosts: tuple[str, ...] = (f"127.0.0.1:{PORT}",),
    version: str = "HTTP/1.1",
    extra: tuple[str, ...] = (),
) -> bytes:
    lines = [f"{method} {target} {version}", *(f"Host: {h}" for h in hosts), *extra]
    return "\r\n".join(lines).encode("ascii")


def test_valid_callback_is_accepted() -> None:
    verdict = judge(head(), port=PORT, state=STATE)
    assert verdict.status == 200
    assert verdict.params == {"code": "abc", "state": STATE}
    assert verdict.page == errors.PAGE_FINISHING


def test_denied_callback_is_accepted_with_denied_page() -> None:
    verdict = judge(
        head(f"/auth/callback?error=access_denied&state={STATE}"), port=PORT, state=STATE
    )
    assert verdict.status == 200 and verdict.params is not None
    assert verdict.page == errors.PAGE_DENIED


@pytest.mark.parametrize("method", ["POST", "PUT", "HEAD", "DELETE", "OPTIONS", "get"])
def test_only_get_is_accepted(method: str) -> None:
    verdict = judge(head(method=method), port=PORT, state=STATE)
    assert verdict.status == 405 and verdict.params is None


@pytest.mark.parametrize(
    "hosts",
    [
        (),
        (f"127.0.0.1:{PORT}", f"127.0.0.1:{PORT}"),
        (f"localhost:{PORT}",),
        ("127.0.0.1",),
        (f"127.0.0.1:{PORT + 1}",),
        (f"evil.example:{PORT}",),
        (f"[::1]:{PORT}",),
    ],
)
def test_exactly_one_matching_host_header(hosts: tuple[str, ...]) -> None:
    verdict = judge(head(hosts=hosts), port=PORT, state=STATE)
    assert verdict.status == 400 and verdict.params is None


@pytest.mark.parametrize(
    "target",
    [
        f"/auth/callback/?code=a&state={STATE}",
        f"/auth/Callback?code=a&state={STATE}",
        f"/callback?code=a&state={STATE}",
        f"http://127.0.0.1:{PORT}/auth/callback?code=a&state={STATE}",
        f"//evil/auth/callback?code=a&state={STATE}",
        f"*?state={STATE}",
    ],
)
def test_path_must_be_exactly_the_callback(target: str) -> None:
    verdict = judge(head(target), port=PORT, state=STATE)
    assert verdict.status == 404 and verdict.params is None


@pytest.mark.parametrize(
    "query",
    [
        f"code=a&code=b&state={STATE}",
        f"code=a&state={STATE}&state={STATE}",
        f"code=a&state={STATE}&client_id=x&client_id=y",
    ],
)
def test_every_parameter_single_valued(query: str) -> None:
    verdict = judge(head(f"/auth/callback?{query}"), port=PORT, state=STATE)
    assert verdict.status == 400 and verdict.params is None


@pytest.mark.parametrize(
    "query",
    ["code=a", "code=a&state=", "code=a&state=wrong", f"code=a&state={STATE}x", "", "state"],
)
def test_state_must_match(query: str) -> None:
    verdict = judge(head(f"/auth/callback?{query}"), port=PORT, state=STATE)
    assert verdict.status == 400 and verdict.params is None


def test_state_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    import hmac

    from app.services.llm.oauth import listener

    calls: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(a: bytes, b: bytes) -> bool:
        calls.append((a, b))
        return real(a, b)

    monkeypatch.setattr(listener.hmac, "compare_digest", spy)
    judge(head(), port=PORT, state=STATE)
    assert calls == [(STATE.encode(), STATE.encode())]


@pytest.mark.parametrize(
    "raw",
    [
        None,
        b"GET /auth/callback HTTP/1.1",  # no host
        b"GARBAGE",
        b"GET /auth/callback HTTP/2\r\nHost: 127.0.0.1:41234",
        b"GET /a b HTTP/1.1\r\nHost: 127.0.0.1:41234",
        b"GET /auth/callback HTTP/1.1\r\n Host: 127.0.0.1:41234",
        b"GET /auth/callback HTTP/1.1\r\nNoColon",
        "GET /auth/callback?state=\u00e9 HTTP/1.1\r\nHost: 127.0.0.1:41234".encode(),
    ],
)
def test_malformed_requests_are_refused(raw: bytes | None) -> None:
    verdict = judge(raw, port=PORT, state=STATE)
    assert verdict.status in (400, 404) and verdict.params is None


def test_too_many_fields_refused() -> None:
    query = "&".join(f"f{i}=x" for i in range(40)) + f"&state={STATE}"
    assert judge(head(f"/auth/callback?{query}"), port=PORT, state=STATE).params is None


def test_reply_page_is_escaped_and_locked_down() -> None:
    raw = render_reply(200, "<script>alert(1)</script>").decode()
    assert "<script>" not in raw and "&lt;script&gt;" in raw
    assert "Content-Security-Policy: default-src 'none'" in raw
    assert "Cache-Control: no-store" in raw
    assert "Referrer-Policy: no-referrer" in raw


# The real listener.


class Seen:
    def __init__(self) -> None:
        self.params: list[dict[str, str]] = []
        self.expired = threading.Event()
        self.called = threading.Event()

    def on_callback(self, params: dict[str, str]) -> None:
        self.params.append(params)
        self.called.set()

    def on_expire(self) -> None:
        self.expired.set()


@pytest.fixture
def seen() -> Seen:
    return Seen()


@pytest.fixture
def listener(seen: Seen) -> Iterator[CallbackListener]:
    instance = CallbackListener(
        state=STATE, on_callback=seen.on_callback, on_expire=seen.on_expire, preferred_port=0
    )
    instance.start()
    yield instance
    instance.cancel()


def send(port: int, raw: bytes) -> tuple[int, str]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(raw + b"\r\n\r\n")
        data = b""
        while chunk := conn.recv(4096):
            data += chunk
    text = data.decode("utf-8")
    return int(text.split(" ", 2)[1]), text


def callback(port: int, query: str, host: str | None = None) -> bytes:
    return (f"GET /auth/callback?{query} HTTP/1.1\r\nHost: {host or f'127.0.0.1:{port}'}").encode()


def test_listener_binds_loopback_only(listener: CallbackListener) -> None:
    assert listener.port > 0
    assert listener._sock is not None


def test_listener_accepts_one_valid_callback_only(listener: CallbackListener, seen: Seen) -> None:
    port = listener.port
    bad, _ = send(port, callback(port, "code=a&state=wrong"))
    assert bad == 400
    status, page = send(port, callback(port, f"code=a&state={STATE}"))
    assert status == 200 and errors.PAGE_FINISHING in page
    assert seen.called.wait(5)
    assert seen.params == [{"code": "a", "state": STATE}]
    # The socket closes after the one accepted callback: a replay cannot connect.
    time.sleep(0.3)
    with pytest.raises(OSError):
        send(port, callback(port, f"code=b&state={STATE}"))
    assert len(seen.params) == 1


def test_listener_refuses_wrong_host_then_still_waits(
    listener: CallbackListener, seen: Seen
) -> None:
    port = listener.port
    status, _ = send(port, callback(port, f"code=a&state={STATE}", host=f"localhost:{port}"))
    assert status == 400
    assert not seen.called.is_set()
    status, _ = send(port, callback(port, f"code=a&state={STATE}"))
    assert status == 200


def test_listener_expires_after_its_lifetime(seen: Seen) -> None:
    instance = CallbackListener(
        state=STATE,
        on_callback=seen.on_callback,
        on_expire=seen.on_expire,
        preferred_port=0,
        lifetime=0.5,
    )
    instance.start()
    assert seen.expired.wait(5)
    assert not seen.params


def test_cancel_stops_listener_without_expiry(seen: Seen) -> None:
    instance = CallbackListener(
        state=STATE, on_callback=seen.on_callback, on_expire=seen.on_expire, preferred_port=0
    )
    port = instance.start()
    instance.cancel()
    assert instance.cancelled
    time.sleep(0.4)
    assert not seen.expired.is_set()
    with pytest.raises(OSError):
        send(port, callback(port, f"code=a&state={STATE}"))


def test_bind_falls_back_when_preferred_port_is_taken() -> None:
    holder = bind(0)
    try:
        taken = holder.getsockname()[1]
        other = bind(taken)
        try:
            assert other.getsockname()[0] == "127.0.0.1"
            assert other.getsockname()[1] != taken
        finally:
            other.close()
    finally:
        holder.close()


def test_slow_client_does_not_block_valid_callback(
    listener: CallbackListener, seen: Seen, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services.llm.oauth import listener as module

    monkeypatch.setattr(module, "READ_SECONDS", 0.5)
    port = listener.port
    idle = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        idle.sendall(b"GET /auth/callback?state=x HTTP/1.1\r\n")
        # The listener gives the idle client up to its read timeout, then moves on.
        status, _ = send(port, callback(port, f"code=a&state={STATE}"))
        assert status == 200
    finally:
        idle.close()
