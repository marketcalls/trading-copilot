from __future__ import annotations

from pathlib import Path

from scripts.init_env import create_env_file, main, render_env


def _parse(text: str) -> dict[str, str]:
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    return dict(line.split("=", 1) for line in lines)


def test_render_has_all_names() -> None:
    values = _parse(render_env())
    assert set(values) == {
        "COPILOT_ENCRYPTION_KEY",
        "COPILOT_PEPPER",
        "COPILOT_SALT",
        "COPILOT_HOST",
        "COPILOT_PORT",
        "COPILOT_DATA_DIR",
        "COPILOT_LOG_LEVEL",
    }
    assert values["COPILOT_HOST"] == "127.0.0.1"
    assert values["COPILOT_PORT"] == "8100"


def test_keys_are_random() -> None:
    a, b = _parse(render_env()), _parse(render_env())
    assert a["COPILOT_ENCRYPTION_KEY"] != b["COPILOT_ENCRYPTION_KEY"]
    assert a["COPILOT_PEPPER"] != b["COPILOT_PEPPER"]


def test_never_overwrites(tmp_path: Path) -> None:
    target = tmp_path / ".env"
    assert create_env_file(target)
    original = target.read_text(encoding="utf-8")
    assert not create_env_file(target)
    assert main(["--env-file", str(target)]) == 0
    assert target.read_text(encoding="utf-8") == original


def test_env_example_lists_names_only() -> None:
    example = Path(__file__).resolve().parents[2] / ".env.example"
    values = _parse(example.read_text(encoding="utf-8"))
    assert set(values) == set(_parse(render_env()))
    assert all(v == "" for v in values.values())
