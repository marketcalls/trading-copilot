from __future__ import annotations

import logging

import pytest

from app.logging import REDACTED, RedactingFormatter, RedactionFilter, redact, request_id_var

FAKE = "fakeValue123456789"  # not a real secret


@pytest.mark.parametrize(
    "text",
    [
        f"apikey={FAKE}",
        f"POST /history?api_key={FAKE}&symbol=X",
        f'{{"apikey": "{FAKE}", "symbol": "RELIANCE"}}',
        f"{{'apiKey': '{FAKE}'}}",
        f"password={FAKE}",
        f'"access_token": "{FAKE}"',
        f"refresh_token={FAKE}",
        f"Authorization: Bearer {FAKE}",
        f"{{'Authorization': 'Bearer {FAKE}'}}",
        f"ciphertext=v1:k1234abcd:{FAKE}AAAAAAAAAAAAAAAA",
        f"stored v1:k1234abcd:{FAKE}AAAAAAAAAAAAAAAA in db",
    ],
)
def test_redacts(text: str) -> None:
    out = redact(text)
    assert FAKE not in out
    assert REDACTED in out


def test_keeps_harmless_text() -> None:
    text = "symbol=RELIANCE exchange=NSE interval=D rows=280"
    assert redact(text) == text


def test_filter_redacts_args_and_sets_request_id() -> None:
    record = logging.LogRecord("t", logging.INFO, __file__, 1, "sent %s", (f"apikey={FAKE}",), None)
    token = request_id_var.set("req-1")
    try:
        assert RedactionFilter().filter(record)
    finally:
        request_id_var.reset(token)
    assert FAKE not in record.getMessage()
    assert record.request_id == "req-1"  # type: ignore[attr-defined]


def test_formatter_redacts_tracebacks() -> None:
    try:
        raise RuntimeError(f"token={FAKE}")
    except RuntimeError:
        import sys

        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "boom", None, sys.exc_info())
    output = RedactingFormatter("%(message)s").format(record)
    assert FAKE not in output
