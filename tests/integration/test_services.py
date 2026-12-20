"""Repositories and the shared settings and secrets services."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.crypto import SecretBox
from app.db.base import utcnow
from app.db.models import Secret, Timeframe
from app.db.repositories import ohlcv as ohlcv_repo
from app.db.repositories import timeframes as tf_repo
from app.db.repositories import users as users_repo
from app.services.secrets_service import (
    OPENALGO_API_KEY,
    SecretsService,
    SecretUnavailableError,
)
from app.services.settings_service import ConnectionCheck, SettingsService, TestSymbol

FAKE_KEY = "fake-openalgo-key-not-real-0123456789"


# Settings service


def test_settings_defaults(db: Session) -> None:
    prefs = SettingsService().get_all(db)
    assert prefs.openalgo_host == "http://127.0.0.1:5000"
    assert prefs.default_tf_stack == ["M", "W", "D", "1h"]
    assert prefs.answer_style == "structured_brief"
    assert prefs.theme == "system"
    assert prefs.test_symbol == TestSymbol(symbol="RELIANCE", exchange="NSE")
    assert prefs.last_connection_check is None


def test_settings_set_and_get(db: Session) -> None:
    service = SettingsService()
    seen: list[tuple[str, object]] = []
    service.subscribe(lambda key, value: seen.append((key, value)))
    service.set(db, "openalgo_host", "http://127.0.0.1:5001/")
    assert service.openalgo_host(db) == "http://127.0.0.1:5001"
    assert seen == [("openalgo_host", "http://127.0.0.1:5001")]
    service.set(db, "default_tf_stack", ["D", "1H", "15m"])
    assert service.default_tf_stack(db) == ["D", "1h", "15m"]
    service.set(db, "test_symbol", {"symbol": "infy", "exchange": "nse"})
    assert service.test_symbol(db) == TestSymbol(symbol="INFY", exchange="NSE")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("openalgo_host", "ftp://127.0.0.1"),
        ("openalgo_host", "http://user:pw@127.0.0.1:5000"),
        ("default_tf_stack", []),
        ("default_tf_stack", ["D", "D"]),
        ("answer_style", "rambling"),
        ("theme", "neon"),
        ("test_symbol", {"symbol": "RELIANCE", "exchange": "NASDAQ"}),
    ],
)
def test_settings_reject_invalid(db: Session, key: str, value: object) -> None:
    with pytest.raises(ValidationError):
        SettingsService().set(db, key, value)


def test_settings_unknown_key(db: Session) -> None:
    with pytest.raises(KeyError):
        SettingsService().get(db, "nope")


def test_settings_update_is_atomic(db: Session) -> None:
    service = SettingsService()
    with pytest.raises(ValidationError):
        service.update(db, {"theme": "dark", "answer_style": "bad"})
    assert service.theme(db) == "system"
    prefs = service.update(db, {"theme": "dark", "answer_style": "concise"})
    assert prefs.theme == "dark"
    assert service.get(db, "answer_style") == "concise"


def test_corrupt_setting_falls_back_to_default(db: Session) -> None:
    from app.db.repositories import settings as settings_repo

    settings_repo.set_value(db, "theme", "neon")
    db.commit()
    assert SettingsService().theme(db) == "system"


def test_record_connection_check(db: Session) -> None:
    service = SettingsService()
    at = datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    service.record_connection_check(db, ok=False, checked_at=at, error_type="connection_error")
    check = service.get(db, "last_connection_check")
    assert isinstance(check, ConnectionCheck)
    assert check.checked_at == at
    assert check.error_type == "connection_error"


# Secrets service


@pytest.fixture
def secrets_service() -> SecretsService:
    return SecretsService(SecretBox.from_master(os.urandom(32), os.urandom(32)))


def test_secret_put_get_info(db: Session, secrets_service: SecretsService) -> None:
    changed: list[str] = []
    secrets_service.subscribe(changed.append)
    info = secrets_service.put(db, OPENALGO_API_KEY, f"  {FAKE_KEY}  ")
    assert changed == [OPENALGO_API_KEY]
    assert info.fingerprint.startswith("...6789 #")
    assert secrets_service.get(db, OPENALGO_API_KEY) == FAKE_KEY
    assert secrets_service.has(db, OPENALGO_API_KEY)

    row = db.scalar(select(Secret).where(Secret.name == OPENALGO_API_KEY))
    assert row is not None
    assert row.ciphertext.startswith("v1:")
    assert FAKE_KEY not in row.ciphertext
    assert FAKE_KEY not in repr(row)
    assert row.last_used_at is None


def test_secret_touch_replace_delete(db: Session, secrets_service: SecretsService) -> None:
    secrets_service.put(db, OPENALGO_API_KEY, FAKE_KEY)
    secrets_service.touch_last_used(db, OPENALGO_API_KEY)
    info = secrets_service.info(db, OPENALGO_API_KEY)
    assert info is not None and info.last_used_at is not None
    secrets_service.put(db, OPENALGO_API_KEY, FAKE_KEY + "x")
    info = secrets_service.info(db, OPENALGO_API_KEY)
    assert info is not None and info.last_used_at is None
    assert secrets_service.delete(db, OPENALGO_API_KEY)
    assert secrets_service.get(db, OPENALGO_API_KEY) is None
    assert secrets_service.fingerprint(db, OPENALGO_API_KEY) is None
    assert not secrets_service.delete(db, OPENALGO_API_KEY)


def test_secret_wrong_key_unavailable(db: Session, secrets_service: SecretsService) -> None:
    secrets_service.put(db, OPENALGO_API_KEY, FAKE_KEY)
    other = SecretsService(SecretBox.from_master(os.urandom(32), os.urandom(32)))
    with pytest.raises(SecretUnavailableError):
        other.get(db, OPENALGO_API_KEY)


def test_secret_copied_between_names_fails(db: Session, secrets_service: SecretsService) -> None:
    secrets_service.put(db, OPENALGO_API_KEY, FAKE_KEY)
    secrets_service.put(db, "oauth:chatgpt", "other-fake-value-123456")
    source = db.scalar(select(Secret).where(Secret.name == OPENALGO_API_KEY))
    target = db.scalar(select(Secret).where(Secret.name == "oauth:chatgpt"))
    assert source is not None and target is not None
    target.ciphertext = source.ciphertext
    db.commit()
    with pytest.raises(SecretUnavailableError):
        secrets_service.get(db, "oauth:chatgpt")


@pytest.mark.parametrize("name", ["", "UPPER", "has space", "x" * 65])
def test_secret_bad_name(db: Session, secrets_service: SecretsService, name: str) -> None:
    with pytest.raises(ValueError):
        secrets_service.put(db, name, FAKE_KEY)


def test_secret_empty_value(db: Session, secrets_service: SecretsService) -> None:
    with pytest.raises(ValueError):
        secrets_service.put(db, OPENALGO_API_KEY, "   ")


# Repositories


def test_users_repo(db: Session) -> None:
    assert not users_repo.any_exist(db)
    user = users_repo.create(db, "admin", "$argon2id$fake")
    db.commit()
    assert users_repo.count(db) == 1
    assert users_repo.get_by_username(db, "admin") == user
    until = utcnow() + timedelta(minutes=5)
    assert users_repo.record_login_failure(db, user.id, max_failures=2, lock_until=until) == (
        1,
        None,
    )
    db.commit()
    db.refresh(user)
    users_repo.record_login_success(db, user)
    assert user.failed_logins == 0 and user.last_login_at is not None
    assert user.last_login_at.tzinfo is not None
    with pytest.raises(IntegrityError):
        users_repo.create(db, "admin", "x")


def test_timeframes_repo(db: Session) -> None:
    tf_repo.upsert(db, "1h", display="1H", unit="hour", multiplier=1, source="broker", sort_order=1)
    tf_repo.upsert(db, "D", display="D", unit="day", multiplier=1, source="broker", sort_order=2)
    tf_repo.upsert(
        db, "W", display="W", unit="week", multiplier=1, source="resampled", base_code="D"
    )
    tf_repo.upsert(
        db,
        "75m",
        display="75m",
        unit="minute",
        multiplier=75,
        source="custom",
        base_code="15m",
        rule_json={"combine": 5},
        session_anchor="09:15",
    )
    db.commit()
    assert tf_repo.mark_unavailable_except(db, "broker", ["D"]) == 1
    db.commit()
    available = [t.code for t in tf_repo.list_all(db, available_only=True)]
    assert "1h" not in available and "D" in available and "75m" in available
    custom = tf_repo.get_by_code(db, "75m")
    assert custom is not None and custom.rule_json == {"combine": 5}


def test_timeframe_constraints(db: Session) -> None:
    db.add(Timeframe(code="X", display="X", unit="day", multiplier=1, source="resampled"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()
    db.add(Timeframe(code="Y", display="Y", unit="day", multiplier=1, source="vendor"))
    with pytest.raises(IntegrityError):
        db.commit()


def test_ohlcv_repo(db: Session) -> None:
    key = ohlcv_repo.SeriesKey("RELIANCE", "NSE", "D")
    bar = {"open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10.0, "oi": 0.0}
    rows = [{"ts": 1_700_000_000 + i * 86400, **bar} for i in range(3)]
    assert ohlcv_repo.upsert_bars(db, key, rows) == 3  # type: ignore[arg-type]
    rows[0] = {**rows[0], "close": 9.0}
    ohlcv_repo.upsert_bars(db, key, rows[:1])  # type: ignore[arg-type]
    db.commit()
    bars = ohlcv_repo.get_bars(db, key)
    assert [b.ts for b in bars] == sorted(b.ts for b in bars)
    assert ohlcv_repo.count_bars(db, key) == 3
    assert bars[0].close == 9.0
    feed = ohlcv_repo.bars_as_dicts(bars)
    assert set(feed[0]) == {"time", "open", "high", "low", "close", "volume", "oi"}
    assert isinstance(feed[0]["time"], int)

    ohlcv_repo.replace_coverage(db, key, [(rows[0]["ts"], rows[2]["ts"], True)])  # type: ignore[index]
    db.commit()
    assert len(ohlcv_repo.list_coverage(db, key)) == 1

    ohlcv_repo.add_fetch_log(
        db, key, start_ts=1, end_ts=2, rows=3, status="ok", duration_ms=5, request_id="r1"
    )
    db.commit()
    assert ohlcv_repo.has_bars(db, key, None, None)
    assert not ohlcv_repo.has_bars(db, key, rows[2]["ts"] + 1, None)  # type: ignore[index]
    assert len(ohlcv_repo.recent_fetch_logs(db)) == 1


def test_ohlcv_bulk_upsert_chunks(db: Session) -> None:
    key = ohlcv_repo.SeriesKey("X", "NSE", "1m")
    rows = [
        {"ts": i * 60, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 0, "oi": 0}
        for i in range(1234)
    ]
    ohlcv_repo.upsert_bars(db, key, rows)  # type: ignore[arg-type]
    db.commit()
    assert ohlcv_repo.count_bars(db, key) == 1234
