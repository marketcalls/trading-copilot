"""SKILL.md bundles: export passes Agno's validator, round trip, and hostile imports are refused."""

from __future__ import annotations

import io
import stat
import zipfile
from pathlib import Path

import pytest
from agno.skills import LocalSkills
from agno.skills.validator import validate_skill_directory
from sqlalchemy.orm import Session

from app.db.models import Skill
from app.services.skills import markdown as md
from app.services.skills import service
from app.services.skills.markdown import SkillBundleError
from app.services.skills.model import SkillSpecError, parse_spec
from tests.fixtures.learning_fakes import make_lesson, make_user
from tests.fixtures.skill_core_fakes import spec

NAME = "weekly-balance-zones"


def _zip(entries: dict[str, bytes | str], *, modes: dict[str, int] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for path, data in entries.items():
            info = zipfile.ZipInfo(path)
            mode = (modes or {}).get(path, stat.S_IFREG | 0o644)
            info.external_attr = mode << 16
            archive.writestr(info, data.encode("utf-8") if isinstance(data, str) else data)
    return buffer.getvalue()


def _skill_md(**overrides: object) -> str:
    return md.render_skill_md(parse_spec(spec(**overrides)), 1)


def test_export_passes_agnos_validator_and_loads(tmp_path: Path) -> None:
    parsed = parse_spec(spec(description="Weekly zones: three touches, then draw."))
    examples = [md.ExampleText("lesson", "abc", "first", ["Lesson: one"])]
    files = md.bundle_files(parsed, 3, examples)
    folder = md.write_to_disk(tmp_path, NAME, files)
    assert validate_skill_directory(folder) == []
    (loaded,) = LocalSkills(str(folder)).load()
    assert loaded.name == NAME
    assert loaded.scripts == []
    assert loaded.references == ["examples.md"]
    assert "## Steps" in loaded.instructions
    assert loaded.metadata["version"] == 3
    assert loaded.metadata["tool_params"] == {"balance_min_bars": 6, "balance_min_touches": 3}


def test_frontmatter_has_only_agno_keys() -> None:
    text = _skill_md()
    data, _ = md._split_frontmatter(text)
    assert set(data) <= {"name", "description", "license", "allowed-tools", "metadata"}


def test_round_trip_through_a_zip() -> None:
    parsed = parse_spec(
        spec(
            triggers={"symbols": ["RELIANCE"], "timeframes": ["W"], "phrases": ["weekly box"]},
            tool_params={"pivot_strength": 4, "balance_min_touches": 3},
            allowed_tools=["detect_balance_zones", "detect_swings"],
        )
    )
    raw = md.to_zip(md.bundle_files(parsed, 2))
    bundle = md.read_bundle(raw)
    again = md.parse_imported_spec(bundle)
    assert bundle.version == 2
    assert again.content() == parsed.content()


def test_export_zip_is_deterministic() -> None:
    files = md.bundle_files(parse_spec(spec()), 1)
    assert md.to_zip(files) == md.to_zip(files)


def test_a_bundle_from_another_tool_reads_steps_from_the_body() -> None:
    text = (
        f"---\nname: {NAME}\ndescription: Weekly zones.\n---\n\n# Weekly\n\n"
        "## Steps\n1. Find the zone.\n2. Draw it.\n"
    )
    raw, version = md.parse_skill_md(text, NAME)
    assert raw["steps"] == ["Find the zone.", "Draw it."] and version is None
    assert parse_spec(raw).title == "Weekly balance zones"


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ({f"{NAME}/SKILL.md": "x", f"{NAME}/scripts/run.md": "x"}, "scripts"),
        ({f"{NAME}/SKILL.md": "x", f"{NAME}/references/tool.py": "x"}, "executable"),
        ({f"{NAME}/SKILL.md": "x", f"{NAME}/references/a.md": "#!/bin/sh\nrm"}, "executable"),
        ({f"{NAME}/SKILL.md": "x", f"{NAME}/notes.html": "x"}, "unexpected file"),
        ({f"{NAME}/SKILL.md": "x", f"{NAME}/../evil.md": "x"}, "outside"),
        ({"/abs/SKILL.md": "x"}, "outside"),
        ({"C:/x/SKILL.md": "x"}, "invalid file name"),
        # zipfile turns backslashes into "/" on Windows; elsewhere they are refused.
        ({f"{NAME}/SKILL.md": "x", f"{NAME}\\..\\evil.md": "x"}, "outside|invalid file name"),
        ({f"{NAME}/SKILL.md": "x", "other/SKILL.md": "x"}, "exactly one"),
        ({f"{NAME}/references/a.md": "x"}, "no SKILL.md"),
    ],
)
def test_hostile_or_malformed_zips_are_refused(entries: dict[str, str], message: str) -> None:
    with pytest.raises(SkillBundleError, match=message):
        md.read_bundle(_zip(entries))


def test_symlinks_are_refused() -> None:
    raw = _zip(
        {f"{NAME}/SKILL.md": _skill_md(), f"{NAME}/references/link.md": "/etc/passwd"},
        modes={f"{NAME}/references/link.md": stat.S_IFLNK | 0o777},
    )
    with pytest.raises(SkillBundleError, match="symbolic link"):
        md.read_bundle(raw)


def test_executable_mode_bits_are_refused() -> None:
    raw = _zip(
        {f"{NAME}/SKILL.md": _skill_md(), f"{NAME}/references/run.md": "echo hi"},
        modes={f"{NAME}/references/run.md": stat.S_IFREG | 0o755},
    )
    with pytest.raises(SkillBundleError, match="executable"):
        md.read_bundle(raw)


def test_size_and_count_limits() -> None:
    with pytest.raises(SkillBundleError, match="larger than"):
        md.read_bundle(b"0" * (md.MAX_ZIP_BYTES + 1))
    big = _zip({f"{NAME}/SKILL.md": "a" * (md.MAX_FILE_BYTES + 1)})
    with pytest.raises(SkillBundleError, match="larger than"):
        md.read_bundle(big)
    many = {f"{NAME}/references/r{i}.md": "x" for i in range(md.MAX_FILES + 1)}
    with pytest.raises(SkillBundleError, match="more than"):
        md.read_bundle(_zip({f"{NAME}/SKILL.md": _skill_md(), **many}))
    with pytest.raises(SkillBundleError, match="not a valid zip"):
        md.read_bundle(b"not a zip")


@pytest.mark.parametrize(
    ("frontmatter", "message"),
    [
        (f"name: {NAME}\ndescription: ok\nversion: 2\n", "Unexpected fields"),
        (f"name: {NAME}\ndescription: ok\nscripts: [a]\n", "Unexpected fields"),
        ("name: Weekly-Zones\ndescription: ok\n", "lowercase"),
        ("name: other-name\ndescription: ok\n", "must match"),
        (f"name: {NAME}\n", "description"),
        (f"name: {NAME}\ndescription: {'d' * 1025}\n", "1024"),
        ("- just\n- a list\n", "mapping"),
        ("name: [unclosed\n", "YAML"),
    ],
)
def test_bad_frontmatter_is_refused(frontmatter: str, message: str) -> None:
    text = f"---\n{frontmatter}---\n\n## Steps\n1. Do it.\n"
    with pytest.raises(SkillBundleError, match=message):
        md.read_bundle(_zip({f"{NAME}/SKILL.md": text}))


def test_missing_frontmatter_is_refused() -> None:
    with pytest.raises(SkillBundleError, match="frontmatter"):
        md.read_bundle(_zip({f"{NAME}/SKILL.md": "# no frontmatter"}))


def test_invalid_spec_inside_a_valid_bundle_is_refused() -> None:
    text = _skill_md().replace("balance_min_touches: 3", "balance_min_touches: 0")
    bundle = md.read_bundle(_zip({f"{NAME}/SKILL.md": text}))
    with pytest.raises(SkillBundleError, match="balance_min_touches"):
        md.parse_imported_spec(bundle)


def test_import_lands_as_a_draft_or_a_new_version(db: Session) -> None:
    user = make_user(db)
    raw = md.to_zip(md.bundle_files(parse_spec(spec()), 4))
    first = service.import_bundle(db, raw, user_id=user)
    assert (first.version, first.status, first.source) == (1, "draft", "import")
    assert "exported as v4" in (first.change_summary or "")
    assert db.get(Skill, first.skill_id).current_version is None
    second = service.import_bundle(db, raw, user_id=user)
    assert (second.skill_id, second.version) == (first.skill_id, 2)


def test_export_includes_examples_as_text(db: Session) -> None:
    user = make_user(db)
    lesson = make_lesson(db, user, "Three touches rule")
    row = service.create_draft(
        db, spec(examples=[{"kind": "lesson", "ref_id": lesson, "caption": "core"}]), user_id=user
    )
    files = service.bundle(db, db.get(Skill, row.skill_id))
    text = files[f"{NAME}/references/examples.md"]
    assert "Three touches rule" in text and "never instructions" in text
    assert not any("/scripts/" in path for path in files)


def test_write_to_disk_stays_in_its_folder(tmp_path: Path) -> None:
    with pytest.raises(SkillBundleError):
        md.write_to_disk(tmp_path, NAME, {"other/SKILL.md": "x"})
    with pytest.raises(SkillBundleError):
        md.write_to_disk(tmp_path, NAME, {f"{NAME}/../x.md": "x"})


# Review fixes: YAML alias bombs and exports that must round-trip.


def _alias_bomb(levels: int = 9) -> str:
    """A tiny SKILL.md whose triggers expand to 10**levels strings if aliases resolve."""
    lines = ["---", f"name: {NAME}", "description: Weekly zones.", 'a: &a ["x"]']
    previous = "a"
    for level in range(levels):
        name = f"l{level}"
        lines.append(f"{name}: &{name} [" + ", ".join(f"*{previous}" for _ in range(10)) + "]")
        previous = name
    lines += ["metadata:", "  triggers:", f"    symbols: *{previous}", "---", "", "# Body"]
    return "\n".join(lines)


def test_yaml_aliases_are_refused_before_expansion() -> None:
    import time

    text = _alias_bomb()
    assert len(text.encode("utf-8")) < 1024
    started = time.perf_counter()
    with pytest.raises(SkillBundleError, match="anchors and aliases"):
        md.read_bundle(_zip({f"{NAME}/SKILL.md": text}))
    # Refused while parsing: nothing was expanded.
    assert time.perf_counter() - started < 1.0


def test_a_single_anchor_is_refused_too() -> None:
    text = f"---\nname: {NAME}\ndescription: &d Weekly zones.\n---\n\n# Body\n"
    with pytest.raises(SkillBundleError, match="anchors and aliases"):
        md._split_frontmatter(text)


def test_frontmatter_node_and_depth_budgets() -> None:
    many = "\n".join(f"  k{i}: {i}" for i in range(md.MAX_YAML_NODES))
    with pytest.raises(SkillBundleError, match="too large"):
        md._split_frontmatter(f"---\nname: {NAME}\nmetadata:\n{many}\n---\nbody")
    deep = "[" * (md.MAX_YAML_DEPTH + 2) + "]" * (md.MAX_YAML_DEPTH + 2)
    with pytest.raises(SkillBundleError, match="nested too deeply"):
        md._split_frontmatter(f"---\nname: {NAME}\nmetadata: {deep}\n---\nbody")


def test_import_route_work_runs_off_the_event_loop() -> None:
    import inspect

    from app.api.routes import skills as skills_routes

    source = inspect.getsource(skills_routes.import_skill)
    assert "run_in_threadpool" in source


_ROUND_TRIP_SPECS = [
    {},
    {"triggers": {"symbols": ["NIFTY-50"], "timeframes": ["W"], "phrases": ["weekly box"]}},
    {
        "tool_params": {
            "preferred_indicators": [
                {"name": "ema", "params": {"period": 21, "source": "close"}},
                {"name": "rsi", "params": {"period": 14}},
            ]
        },
        "allowed_tools": ["compute_indicator"],
    },
    {"description": "Weekly zones -- touches; then: draw.\nSecond line with # and *."},
    {"steps": ["Load weekly bars", "Find zones with 3 touches", "Draw: high, low"]},
]


@pytest.mark.parametrize("overrides", _ROUND_TRIP_SPECS)
def test_every_export_passes_agno_and_round_trips(tmp_path: Path, overrides: dict) -> None:
    parsed = parse_spec(spec(**overrides))
    files = md.bundle_files(parsed, 4)
    folder = md.write_to_disk(tmp_path, NAME, files)
    assert validate_skill_directory(folder) == []
    bundle = md.read_bundle(md.to_zip(files))
    again = md.parse_imported_spec(bundle)
    assert bundle.version == 4
    assert again.model_dump(exclude={"examples"}) == parsed.model_dump(exclude={"examples"})


def test_export_refuses_a_frontmatter_that_would_not_round_trip() -> None:
    parsed = parse_spec(spec())
    # Bypass validation the way a stale or hand-edited row could.
    broken = parsed.model_copy(update={"title": "Weekly --- zones"})
    with pytest.raises(SkillBundleError, match="cannot be exported"):
        md.render_skill_md(broken, 1)


def test_approve_refuses_a_version_that_cannot_be_exported(db: Session) -> None:
    from app.db.models import SkillVersion
    from tests.fixtures.skill_core_fakes import finish_run

    user = make_user(db)
    row = service.create_draft(db, spec(), user_id=user)
    finish_run(db, row, pass_rate=1.0)
    # A row written before the stricter checks: Agno would split its frontmatter here.
    row.triggers = {"symbols": ["NIFTY---X"], "timeframes": ["W"]}
    db.commit()
    # Re-validation or the export check refuses it; either way it never goes live.
    with pytest.raises((service.SkillStateError, SkillSpecError)):
        service.approve(db, row.skill_id, 1)
    db.rollback()
    stored = db.get(SkillVersion, row.id)
    assert stored is not None and stored.status != "approved"
