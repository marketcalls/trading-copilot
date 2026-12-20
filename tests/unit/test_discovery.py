"""Live list parsing, the curated table, capability merge and default selection."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.db.models import LlmModel
from app.db.repositories import llm_models as models_repo
from app.services.llm import capabilities, discovery, selection
from app.services.llm.base import PROVIDER_KEY, PROVIDER_PLAN, ListedModel
from app.services.llm.errors import ModelListError
from app.services.llm.listing import parse_api_models, parse_plan_models

T0 = datetime(2026, 12, 1, tzinfo=UTC)


# Parsing.


def test_plan_list_keeps_listed_entries_in_server_order() -> None:
    body = {
        "models": [
            {"slug": "b-model", "display_name": "B", "visibility": "list"},
            {"slug": "hidden", "display_name": "H", "visibility": "hide"},
            {"slug": "a-model", "visibility": "list"},
            {"slug": "b-model", "display_name": "dup", "visibility": "list"},
            {"slug": "bad slug", "visibility": "list"},
            {"slug": "", "visibility": "list"},
            {"slug": 7, "visibility": "list"},
            "junk",
            {"slug": "c-model", "display_name": "x" * 500, "visibility": "list"},
            {"slug": "d-model", "display_name": "Bad\nName", "visibility": "list"},
        ]
    }
    models = parse_plan_models(body)
    assert [m.slug for m in models] == ["b-model", "a-model", "c-model", "d-model"]
    assert [m.server_order for m in models] == [0, 1, 2, 3]
    assert models[0].display_name == "B"
    assert models[1].display_name == "a-model"  # no display name: the slug
    assert models[2].display_name == "c-model"  # too long: the slug
    assert models[3].display_name == "d-model"  # not printable: the slug


@pytest.mark.parametrize("body", [None, [], {"data": []}, {"models": "x"}, "text"])
def test_plan_list_in_another_shape_is_an_error(body: object) -> None:
    with pytest.raises(ModelListError):
        parse_plan_models(body)


def test_api_list_filters_non_chat_models_and_orders_newest_first() -> None:
    body = {
        "object": "list",
        "data": [
            {"id": "gpt-old-chat", "created": 100},
            {"id": "text-embedding-3-large", "created": 900},
            {"id": "gpt-new-chat", "created": 500},
            {"id": "gpt-4o-realtime-preview", "created": 800},
            {"id": "whisper-1", "created": 700},
            {"id": "dall-e-3", "created": 600},
            {"id": "o9-mini", "created": 300},
            {"id": "babbage-002", "created": 50},
            {"id": "gpt-4o", "created": 10},  # in the curated table
        ],
    }
    models = parse_api_models(body)
    assert [m.slug for m in models] == ["gpt-new-chat", "o9-mini", "gpt-old-chat", "gpt-4o"]
    assert [m.server_order for m in models] == [0, 1, 2, 3]


def test_api_list_in_another_shape_is_an_error() -> None:
    with pytest.raises(ModelListError):
        parse_api_models({"models": []})


# Curated table.


def test_curated_table_is_tri_state_and_has_no_cost_keys() -> None:
    raw = json.loads(capabilities.DATA_FILE.read_text(encoding="utf-8"))
    assert "LiteLLM" in raw["_source"] and "MIT" in raw["_source"]
    assert raw["_seeded_on"]
    for provider in ("chatgpt_plan", "openai_key"):
        assert raw[provider], provider
        for slug, entry in raw[provider].items():
            assert set(entry) == {
                "supports_vision",
                "supports_tools",
                "supports_reasoning",
                "context_length",
            }, slug
            for key in ("supports_vision", "supports_tools", "supports_reasoning"):
                assert entry[key] in (True, False, None)
            assert entry["context_length"] is None or entry["context_length"] > 0
            assert not any("cost" in key for key in entry)


def test_parse_table_treats_bad_values_as_unknown() -> None:
    table = capabilities.parse_table(
        {
            "_note": "x",
            "chatgpt_plan": {
                "m": {"supports_vision": "yes", "supports_tools": True, "context_length": -1},
                "bad": "entry",
            },
        }
    )
    caps = table["chatgpt_plan"]["m"]
    assert caps.supports_vision is None and caps.supports_tools is True
    assert caps.context_length is None
    assert "bad" not in table["chatgpt_plan"]
    assert capabilities.parse_table("nope") == {}


# Merge.


def _listed(*slugs: str) -> list[ListedModel]:
    return [
        ListedModel(slug=slug, display_name=slug.upper(), server_order=index)
        for index, slug in enumerate(slugs)
    ]


@pytest.fixture
def curated(monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, capabilities.Capabilities]]:
    table = {
        PROVIDER_PLAN: {
            "vis-tools": capabilities.Capabilities(True, True, True, 400_000),
            "tools-only": capabilities.Capabilities(False, True, None, 128_000),
            "no-tools": capabilities.Capabilities(True, False, False, None),
        },
        PROVIDER_KEY: {},
    }
    monkeypatch.setattr(capabilities, "curated_table", lambda: table)
    return table


def test_merge_inserts_with_curated_or_unknown_capabilities(db: Session, curated: object) -> None:
    result = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "brand-new"), T0)
    db.commit()
    assert result.first_population and result.new_slugs == ()
    known = models_repo.get(db, PROVIDER_PLAN, "vis-tools")
    new = models_repo.get(db, PROVIDER_PLAN, "brand-new")
    assert known is not None and new is not None
    assert (known.supports_vision, known.supports_tools, known.supports_reasoning) == (
        True,
        True,
        True,
    )
    assert known.context_length == 400_000 and known.capability_source == "curated"
    assert (new.supports_vision, new.supports_tools, new.supports_reasoning) == (None, None, None)
    assert new.context_length is None and new.capability_source == "unknown"
    assert new.vision_probe == "unknown" and new.first_seen == T0 and new.last_seen == T0


def test_merge_detects_new_and_removed_models(db: Session, curated: object) -> None:
    discovery.merge_listing(db, PROVIDER_PLAN, _listed("a", "b"), T0)
    later = T0 + timedelta(days=1)
    result = discovery.merge_listing(db, PROVIDER_PLAN, _listed("c", "a"), later)
    db.commit()
    assert not result.first_population
    assert result.new_slugs == ("c",)
    assert result.removed_slugs == ("b",)
    rows = {r.slug: r for r in models_repo.list_for(db, PROVIDER_PLAN)}
    assert rows["b"].listed is False  # kept, not deleted
    assert rows["a"].first_seen == T0 and rows["a"].last_seen == later
    assert rows["a"].server_order == 1 and rows["c"].server_order == 0


def test_merge_keeps_a_probe_filled_vision_flag(db: Session, curated: object) -> None:
    discovery.merge_listing(db, PROVIDER_PLAN, _listed("brand-new"), T0)
    row = models_repo.get(db, PROVIDER_PLAN, "brand-new")
    assert row is not None
    row.supports_vision = True
    row.capability_source = "probe"
    discovery.merge_listing(db, PROVIDER_PLAN, _listed("brand-new"), T0 + timedelta(hours=1))
    assert row.supports_vision is True and row.capability_source == "probe"


def test_providers_are_kept_apart(db: Session, curated: object) -> None:
    discovery.merge_listing(db, PROVIDER_PLAN, _listed("same"), T0)
    discovery.merge_listing(db, PROVIDER_KEY, _listed("same"), T0)
    db.commit()
    assert len(models_repo.list_for(db, PROVIDER_PLAN)) == 1
    assert len(models_repo.list_for(db, PROVIDER_KEY)) == 1


# Default selection.


def _row(slug: str, *, tools: bool | None, vision: bool | None, seen: datetime, order: int,
         probe: str = "unknown", listed: bool = True) -> LlmModel:  # fmt: skip
    return LlmModel(
        provider=PROVIDER_PLAN,
        slug=slug,
        display_name=slug,
        server_order=order,
        listed=listed,
        supports_tools=tools,
        supports_vision=vision,
        vision_probe=probe,
        capability_source="curated",
        first_seen=seen,
        last_seen=seen,
    )


def test_default_is_newest_with_tools_and_vision() -> None:
    rows = [
        _row("old-vis", tools=True, vision=True, seen=T0, order=0),
        _row("new-vis", tools=True, vision=True, seen=T0 + timedelta(days=3), order=2),
        _row("newest-no-vision", tools=True, vision=False, seen=T0 + timedelta(days=9), order=1),
    ]
    pick = discovery.pick_default(rows)
    assert pick.slug == "new-vis" and pick.tier == "tools_vision" and pick.warning is None


def test_ties_are_broken_by_server_order() -> None:
    rows = [
        _row("second", tools=True, vision=True, seen=T0, order=1),
        _row("first", tools=True, vision=True, seen=T0, order=0),
    ]
    assert discovery.pick_default(rows).slug == "first"


def test_probe_result_counts_for_vision() -> None:
    rows = [
        _row("probe-failed", tools=True, vision=True, seen=T0 + timedelta(days=1), order=0,
             probe="failed"),
        _row("probe-passed", tools=True, vision=None, seen=T0, order=1, probe="passed"),
    ]  # fmt: skip
    assert discovery.pick_default(rows).slug == "probe-passed"


def test_tools_only_fallback_carries_a_warning() -> None:
    rows = [
        _row("no-tools", tools=False, vision=True, seen=T0, order=0),
        _row("tools", tools=True, vision=False, seen=T0, order=1),
    ]
    pick = discovery.pick_default(rows)
    assert pick.slug == "tools" and pick.tier == "tools_only"
    assert pick.warning and "images" in pick.warning


def test_unknown_capabilities_fallback_and_nothing_usable() -> None:
    unknown = [_row("mystery", tools=None, vision=None, seen=T0, order=0)]
    pick = discovery.pick_default(unknown)
    assert pick.slug == "mystery" and pick.tier == "unknown_capabilities" and pick.warning
    none = discovery.pick_default([_row("x", tools=False, vision=True, seen=T0, order=0)])
    assert none.slug is None and none.warning


def test_unlisted_rows_are_never_picked() -> None:
    rows = [_row("gone", tools=True, vision=True, seen=T0, order=0, listed=False)]
    assert discovery.pick_default(rows).slug is None


def test_first_refresh_sets_an_automatic_default(db: Session, curated: object) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("tools-only", "vis-tools"), T0)
    pick, note = discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    db.commit()
    assert pick.slug == "vis-tools" and note is None
    choice = selection.default_for(db, PROVIDER_PLAN)
    assert choice is not None and choice.slug == "vis-tools" and choice.auto is True
    assert selection.notice(db) is None


def test_new_better_model_creates_a_notice_and_keeps_the_default(
    db: Session, curated: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    curated[PROVIDER_PLAN]["vis-tools-2"] = capabilities.Capabilities(True, True, True, 1)  # type: ignore[index]
    later = T0 + timedelta(days=1)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "vis-tools-2"), later)
    discovery.apply_default(db, PROVIDER_PLAN, merge, later)
    db.commit()
    choice = selection.default_for(db, PROVIDER_PLAN)
    assert choice is not None and choice.slug == "vis-tools"  # never switched silently
    notice = selection.notice(db)
    assert notice is not None
    assert (notice.provider, notice.slug, notice.current_slug) == (
        PROVIDER_PLAN,
        "vis-tools-2",
        "vis-tools",
    )


def test_new_but_worse_model_creates_no_notice(db: Session, curated: object) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    later = T0 + timedelta(days=1)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "tools-only"), later)
    discovery.apply_default(db, PROVIDER_PLAN, merge, later)
    assert selection.notice(db) is None


def test_vanished_default_is_replaced_with_a_note(db: Session, curated: object) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "tools-only"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    later = T0 + timedelta(days=1)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("tools-only"), later)
    pick, note = discovery.apply_default(db, PROVIDER_PLAN, merge, later)
    choice = selection.default_for(db, PROVIDER_PLAN)
    assert choice is not None and choice.slug == "tools-only"
    assert note and "vis-tools" in note and pick.warning


def test_a_manual_default_survives_refreshes(db: Session, curated: object) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "tools-only"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    selection.set_default(db, PROVIDER_PLAN, "tools-only", auto=False)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "tools-only"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    choice = selection.default_for(db, PROVIDER_PLAN)
    assert choice is not None and choice.slug == "tools-only" and choice.auto is False


def test_invalid_stored_settings_are_ignored(db: Session) -> None:
    from app.db.repositories import settings as settings_repo

    settings_repo.set_value(
        db,
        selection.DEFAULTS_KEY,
        {PROVIDER_PLAN: {"slug": "bad slug!"}, "other": {"slug": "x"}, PROVIDER_KEY: "junk"},
    )
    settings_repo.set_value(db, selection.NOTICE_KEY, {"slug": 1})
    assert selection.defaults(db) == {}
    assert selection.notice(db) is None


# A notice for a new model whose capabilities are unknown (fix 9).


def test_a_new_unknown_model_raises_a_capabilities_unknown_notice(
    db: Session, curated: object
) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    later = T0 + timedelta(days=1)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("gpt-9-sol", "vis-tools"), later)
    discovery.apply_default(db, PROVIDER_PLAN, merge, later)
    db.commit()
    choice = selection.default_for(db, PROVIDER_PLAN)
    assert choice is not None and choice.slug == "vis-tools"  # never switched silently
    notice = selection.notice(db, PROVIDER_PLAN)
    assert notice is not None and notice.slug == "gpt-9-sol"
    assert notice.capabilities_unknown is True and notice.current_slug == "vis-tools"


def test_an_unknown_notice_never_replaces_a_known_better_one(
    db: Session, curated: object
) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    curated[PROVIDER_PLAN]["vis-tools-2"] = capabilities.Capabilities(True, True, True, 1)  # type: ignore[index]
    day1 = T0 + timedelta(days=1)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools-2", "vis-tools"), day1)
    discovery.apply_default(db, PROVIDER_PLAN, merge, day1)
    day2 = T0 + timedelta(days=2)
    merge = discovery.merge_listing(
        db, PROVIDER_PLAN, _listed("mystery", "vis-tools-2", "vis-tools"), day2
    )
    discovery.apply_default(db, PROVIDER_PLAN, merge, day2)
    notice = selection.notice(db, PROVIDER_PLAN)
    assert notice is not None and notice.slug == "vis-tools-2"
    assert notice.capabilities_unknown is False


def test_a_tool_probe_lets_an_unknown_model_qualify(db: Session, curated: object) -> None:
    discovery.merge_listing(db, PROVIDER_PLAN, _listed("mystery"), T0)
    db.commit()
    discovery.record_tool_probe(db, PROVIDER_PLAN, "mystery", "passed")
    row = models_repo.get(db, PROVIDER_PLAN, "mystery")
    assert row is not None and row.supports_tools is True and row.capability_source == "probe"
    # Inconclusive results and later probes never overwrite a known flag.
    discovery.record_tool_probe(db, PROVIDER_PLAN, "mystery", "failed")
    discovery.record_tool_probe(db, PROVIDER_PLAN, "mystery", "unknown")
    assert row.supports_tools is True


def test_an_inconclusive_tool_probe_changes_nothing(db: Session, curated: object) -> None:
    discovery.merge_listing(db, PROVIDER_PLAN, _listed("mystery"), T0)
    db.commit()
    discovery.record_tool_probe(db, PROVIDER_PLAN, "mystery", "unknown")
    row = models_repo.get(db, PROVIDER_PLAN, "mystery")
    assert row is not None and row.supports_tools is None and row.capability_source == "unknown"


# Notices are kept per provider (fix 14).


def _notice(provider: str, slug: str) -> selection.ModelNotice:
    return selection.ModelNotice(
        provider=provider, slug=slug, display_name=slug, current_slug="old", created_at=T0
    )


def test_notices_are_kept_per_provider(db: Session) -> None:
    selection.set_notice(db, _notice(PROVIDER_PLAN, "plan-new"))
    selection.set_notice(db, _notice(PROVIDER_KEY, "key-new"))
    assert set(selection.notices(db)) == {PROVIDER_PLAN, PROVIDER_KEY}
    assert selection.notice(db, PROVIDER_PLAN).slug == "plan-new"  # type: ignore[union-attr]
    assert selection.notice(db, PROVIDER_KEY).slug == "key-new"  # type: ignore[union-attr]
    selection.clear_notice(db, PROVIDER_KEY)
    assert selection.notice(db, PROVIDER_KEY) is None
    assert selection.notice(db, PROVIDER_PLAN) is not None
    selection.clear_notice(db)
    assert selection.notices(db) == {}


def test_the_legacy_single_notice_shape_is_still_read(db: Session) -> None:
    from app.db.repositories import settings as settings_repo

    legacy = _notice(PROVIDER_PLAN, "plan-new").model_dump(mode="json")
    settings_repo.set_value(db, selection.NOTICE_KEY, legacy)
    assert selection.notice(db, PROVIDER_PLAN).slug == "plan-new"  # type: ignore[union-attr]
    assert selection.notice(db, PROVIDER_KEY) is None


def test_one_refresh_keeps_both_providers_notices(db: Session, curated: object) -> None:
    curated[PROVIDER_KEY]["key-vis"] = capabilities.Capabilities(True, True, None, 1)  # type: ignore[index]
    for provider, first in ((PROVIDER_PLAN, "vis-tools"), (PROVIDER_KEY, "key-vis")):
        merge = discovery.merge_listing(db, provider, _listed(first), T0)
        discovery.apply_default(db, provider, merge, T0)
    curated[PROVIDER_PLAN]["vis-tools-2"] = capabilities.Capabilities(True, True, True, 1)  # type: ignore[index]
    curated[PROVIDER_KEY]["key-vis-2"] = capabilities.Capabilities(True, True, None, 1)  # type: ignore[index]
    later = T0 + timedelta(days=1)
    for provider, slugs in ((PROVIDER_PLAN, ("vis-tools-2", "vis-tools")),
                            (PROVIDER_KEY, ("key-vis-2", "key-vis"))):  # fmt: skip
        merge = discovery.merge_listing(db, provider, _listed(*slugs), later)
        discovery.apply_default(db, provider, merge, later)
    assert selection.notice(db, PROVIDER_PLAN).slug == "vis-tools-2"  # type: ignore[union-attr]
    assert selection.notice(db, PROVIDER_KEY).slug == "key-vis-2"  # type: ignore[union-attr]


# The refresh warning describes the default actually in use (fix 22).


def test_a_kept_manual_default_is_not_described_as_chosen(db: Session, curated: object) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("tools-only", "no-tools"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    selection.set_default(db, PROVIDER_PLAN, "no-tools", auto=False)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("tools-only", "no-tools"), T0)
    pick, warning = discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    assert pick.slug == "tools-only" and pick.warning  # the pick would warn...
    choice = selection.default_for(db, PROVIDER_PLAN)
    assert choice is not None and choice.slug == "no-tools"
    assert warning is None or "was chosen" not in warning  # ...but it was not applied
    assert warning is None or "tools-only" not in warning


def test_a_kept_default_without_known_vision_is_warned_about(
    db: Session, curated: object
) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "tools-only"), T0)
    discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    selection.set_default(db, PROVIDER_PLAN, "tools-only", auto=False)
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("vis-tools", "tools-only"), T0)
    _pick, warning = discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    assert warning and "tools-only" in warning and "was chosen" not in warning


def test_an_applied_pick_keeps_its_warning(db: Session, curated: object) -> None:
    merge = discovery.merge_listing(db, PROVIDER_PLAN, _listed("tools-only"), T0)
    pick, warning = discovery.apply_default(db, PROVIDER_PLAN, merge, T0)
    assert pick.slug == "tools-only" and warning == pick.warning and warning
