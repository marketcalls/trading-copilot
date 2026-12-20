from __future__ import annotations

import base64
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import PROJECT_ROOT, Settings


def _b64(n: int) -> str:
    return base64.b64encode(os.urandom(n)).decode()


def test_valid_settings(settings: Settings) -> None:
    assert settings.host == "127.0.0.1"
    assert settings.port == 8100
    assert len(settings.encryption_key_bytes) == 32
    assert settings.db_path.name == "copilot.db"
    assert settings.database_url.startswith("sqlite:///")


@pytest.mark.parametrize("name", ["COPILOT_ENCRYPTION_KEY", "COPILOT_PEPPER", "COPILOT_SALT"])
def test_missing_key_fails(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, name: str):
    monkeypatch.delenv(name)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("COPILOT_ENCRYPTION_KEY", _b64(16)),
        ("COPILOT_ENCRYPTION_KEY", _b64(33)),
        ("COPILOT_ENCRYPTION_KEY", "not base64 !!"),
        ("COPILOT_PEPPER", _b64(8)),
        ("COPILOT_SALT", _b64(8)),
        ("COPILOT_SALT", ""),
    ],
)
def test_short_or_bad_key_fails(
    test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_error_does_not_echo_key(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    bad = _b64(16)
    monkeypatch.setenv("COPILOT_ENCRYPTION_KEY", bad)
    with pytest.raises(ValidationError) as info:
        Settings(_env_file=None)  # type: ignore[call-arg]
    assert bad not in str(info.value)


def test_urlsafe_base64_accepted(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch):
    key = base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")
    monkeypatch.setenv("COPILOT_ENCRYPTION_KEY", key)
    assert len(Settings(_env_file=None).encryption_key_bytes) == 32  # type: ignore[call-arg]


def test_bad_host_and_port(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_HOST", "example.com")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("COPILOT_HOST", "127.0.0.1")
    monkeypatch.setenv("COPILOT_PORT", "70000")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_relative_data_dir_resolves_to_project(
    test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COPILOT_DATA_DIR", "data")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.resolved_data_dir == (PROJECT_ROOT / "data").resolve()


def test_secrets_hidden_in_repr(settings: Settings) -> None:
    text = repr(settings)
    assert settings.encryption_key.get_secret_value() not in text
    assert settings.pepper.get_secret_value() not in text


def test_reads_env_file(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    from scripts.init_env import create_env_file

    for name in ("COPILOT_ENCRYPTION_KEY", "COPILOT_PEPPER", "COPILOT_SALT"):
        monkeypatch.delenv(name)
    env_file = tmp_path / ".env"
    assert create_env_file(env_file)
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert len(settings.encryption_key_bytes) == 32


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::"])  # noqa: S104  (refusal is the point)
def test_non_loopback_host_needs_explicit_opt_in(
    test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("COPILOT_HOST", host)
    with pytest.raises(ValidationError, match="not a loopback"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    # Opting in still requires Secure cookies: no session over plain HTTP on a LAN.
    monkeypatch.setenv("COPILOT_ALLOW_NON_LOOPBACK", "true")
    with pytest.raises(ValidationError, match="COOKIE_SECURE"):
        Settings(_env_file=None)  # type: ignore[call-arg]
    monkeypatch.setenv("COPILOT_COOKIE_SECURE", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert not settings.is_loopback


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "::1", "localhost", "LOCALHOST"])
def test_loopback_hosts_accepted(
    test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    monkeypatch.setenv("COPILOT_HOST", host)
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.is_loopback


def test_allowed_hosts(test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COPILOT_HOST", "::1")
    monkeypatch.setenv("COPILOT_EXTRA_HOSTS", "copilot.lan, Other.Lan")
    hosts = Settings(_env_file=None).allowed_hosts  # type: ignore[call-arg]
    assert set(hosts) == {"127.0.0.1", "localhost", "[::1]", "copilot.lan", "other.lan"}


def test_non_loopback_logs_a_startup_warning(
    test_env: dict[str, str], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.main import create_app

    monkeypatch.setenv("COPILOT_HOST", "0.0.0.0")  # noqa: S104  (explicit opt-in test)
    monkeypatch.setenv("COPILOT_ALLOW_NON_LOOPBACK", "true")
    monkeypatch.setenv("COPILOT_COOKIE_SECURE", "true")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    create_app(settings)
    assert "non-loopback address 0.0.0.0" in caplog.text
