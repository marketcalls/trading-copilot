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
from app.services.skills.model import parse_spec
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
