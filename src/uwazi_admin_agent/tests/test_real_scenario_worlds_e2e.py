"""Real scenario lab: generated worlds, full property coverage, boundaries.

These scenarios run with ``just real_test`` against localhost:3000. They seed
disposable templates/entities through the real Uwazi API through
:class:`ScenarioLab`; deterministic scripts exercise the production planning,
apply and revert paths without spending LLM tokens. Live-model scenarios live
in ``test_real_model_tolerance_e2e.py``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest

from uwazi_admin_agent.domain.cap_enforcement import CapExceededError, enforce_cap
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.snapshot import EntityIdentity
from uwazi_admin_agent.domain.suggestion import SuggestionFilter
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.drivers.web.run_service import (
    GenerateError,
    create_and_generate,
    get_operation_rows,
)
from uwazi_admin_agent.tests.e2e_support import update_template_script
from uwazi_admin_agent.tests.real_support import check_suite_budget
from uwazi_admin_agent.tests.scenario_lab import LabConfig, ScenarioLab
from uwazi_api.testing.e2e_guard import require_local_e2e_target

pytestmark = [pytest.mark.e2e, pytest.mark.real]


@pytest.fixture(autouse=True)
def _live_guard() -> None:
    config = LabConfig.from_env()
    require_local_e2e_target(config.url)
    check_suite_budget()


def test_full_property_world_is_seeded_and_round_trips_through_apply_revert() -> None:
    """A generated world covers every property type; a multi-type write reverts exactly."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("full_props") as world:
        catalog = world.create_catalog()
        info = world.create_full_template()
        value_bearing_types = {
            "text",
            "markdown",
            "numeric",
            "date",
            "daterange",
            "multidate",
            "multidaterange",
            "select",
            "multiselect",
            "link",
            "geolocation",
            "relationship",
            "generatedid",
            "image",
            "media",
            "preview",
        }
        assert value_bearing_types.issubset(set(info.property_types.values()))
        # Uwazi's organization feature flag can refuse the template-only `nested`
        # type; it is called out explicitly instead of silently dropping it.
        assert "nested" in info.property_types.values() or "nested" in info.unsupported_types
        assert world.relation_type_id is not None
        assert catalog.template_id == world.catalog_template_id

        target_id = world.catalog_entity_ids[0]
        metadata = world.full_metadata(info, relationship_target=target_id, relationship_label="Alpha")
        entity_id = world.add_entity(title=f"{world.namespace}_full", metadata=metadata)
        empty_id = world.add_entity(title=f"{world.namespace}_empty", metadata={})
        assert entity_id and empty_id
        raw = world.raw(entity_id) or {}
        seeded_metadata = raw.get("metadata") or {}
        for key in (
            "text",
            "markdown",
            "numeric",
            "date",
            "daterange",
            "multidate",
            "multidaterange",
            "select",
            "multiselect",
            "link",
            "geolocation",
            "relationship",
            "generatedid",
            "image",
            "media",
        ):
            assert info.name_of(key) in seeded_metadata, f"missing seeded value for {key}"

        before = world.snapshot()
        prop = info.name_of
        replacement_target = world.catalog_entity_ids[1]
        metadata_update = {
            prop("text"): "updated-text",
            prop("markdown"): "**updated-markdown**",
            prop("numeric"): 99,
            prop("date"): "2030-01-01",
            prop("daterange"): {"from": "2030-01-01", "to": "2030-01-05"},
            prop("multidate"): ["2030-01-01", "2030-02-01"],
            prop("multidaterange"): [{"from": "2030-01-01", "to": "2030-01-05"}],
            prop("select"): "Beta",
            prop("multiselect"): ["Gamma"],
            prop("link"): {"label": "Updated", "url": "https://example.org/updated"},
            prop("geolocation"): [3.0, 4.0],
            prop("relationship"): [replacement_target],
            prop("image"): "https://example.org/updated.png",
            prop("media"): "https://example.org/updated.mp4",
        }
        script = (
            f"update_entities([\n"
            f"    {{\n"
            f"        'shared_id': {entity_id!r},\n"
            f"        'template_name': {info.template_name!r},\n"
            f"        'language': {world.default_language!r},\n"
            f"        'metadata': {metadata_update!r},\n"
            f"        'context': 'source span used for the update',\n"
            f"    }}\n"
            f"], language={world.default_language!r})\n"
            "result = 'updated every value-bearing property type'\n"
        )
        run_id = world.new_run(script, label="full-props")
        rows = world.suggestions(run_id)
        assert rows, "the planning pass produced no review rows"
        assert all(row.shared_id == entity_id for row in rows)
        assert any(row.context == "source span used for the update" for row in rows)

        world.apply(run_id)
        after_apply = world.raw(entity_id) or {}
        after_meta = after_apply.get("metadata") or {}
        assert (after_meta.get(prop("text")) or [])[0]["value"] == "updated-text"
        assert (after_meta.get(prop("numeric")) or [])[0]["value"] == 99
        assert (after_meta.get(prop("select")) or [])[0]["value"]
        assert (after_meta.get(prop("relationship")) or [])[0]["value"] == replacement_target

        world.revert(run_id)
        world.assert_matches(before)


def test_world_generates_languages_duplicate_names_empty_deleted_and_catalog() -> None:
    """Languages, duplicate titles, empty rows, deleted entities and a relationship catalog."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("mixed_world") as world:
        catalog = world.create_catalog(titles=("Alpha", "Beta"))
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        if world.secondary_language is None:
            pytest.skip("the local instance has only one language")

        duplicate_title = f"{world.namespace}_duplicate"
        first = world.add_entity(title=duplicate_title, metadata={notes: "first"})
        second = world.add_entity(
            title=duplicate_title,
            metadata={notes: "second"},
            secondary_title=f"{duplicate_title}_es",
            secondary_metadata={notes: "segundo"},
        )
        empty = world.add_entity(title=f"{world.namespace}_empty", metadata={})
        deleted = world.add_entity(title=f"{world.namespace}_deleted", metadata={notes: "gone"})

        raw_secondary = world.raw(second, world.secondary_language) or {}
        assert raw_secondary.get("language") == world.secondary_language
        assert ((raw_secondary.get("metadata") or {}).get(notes) or [])[0]["value"] == "segundo"
        empty_meta = (world.raw(empty) or {}).get("metadata") or {}
        assert not empty_meta.get(notes)

        # Duplicate titles are two distinct live entities, both searchable and reviewable.
        assert (world.raw(first) or {}).get("title") == duplicate_title
        assert (world.raw(second) or {}).get("title") == duplicate_title
        mixed_script = update_template_script(
            info.template_name, f"{world.namespace}_", world.default_language, "planned", property_name=notes
        )
        run_id = world.new_run(mixed_script, label="mixed")
        rows = world.suggestions(run_id)
        row_ids = {row.shared_id for row in rows}
        assert {first, second, empty}.issubset(row_ids)

        # A deleted entity disappears from the live table on the next sync.
        world.delete_entity(deleted)
        result = world.update_table(run_id)
        assert deleted not in {row.shared_id for row in world.suggestions(run_id)}
        assert result is not None

        # The catalog template and its entities are separate from the target template.
        assert catalog.template_name != info.template_name
        assert len(world.catalog_entity_ids) == 2
        assert all(world.raw(sid) is not None for sid in world.catalog_entity_ids)


def test_review_pagination_and_execute_batch_boundaries_never_drop_entities() -> None:
    """26/25 page and 51/50 execute-batch boundaries keep every entity visible and written."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("pagination") as world:
        info = world.create_text_template(("notes",))
        notes = info.name_of("notes")
        count = 51  # crosses EXECUTE_BATCH_SIZE=50 and two REVIEW_PAGE_SIZE=25 pages
        shared_ids = world.add_entities(
            count,
            template_id=info.template_id,
            label="page",
            metadata_factory=lambda index: {notes: f"original-{index}"},
        )
        assert len(shared_ids) == count
        before = world.snapshot(shared_ids)

        batch_script = update_template_script(
            info.template_name, f"{world.namespace}_page_", world.default_language, "batch-updated", property_name=notes
        )
        run_id = world.new_run(batch_script, label="batch")
        assert len(world.suggestions(run_id)) == count

        # The review table's 25-row pages cover all 51 entities exactly once.
        seen: list[str] = []
        for offset in (0, 25, 50):
            page, total = get_operation_rows(world.url, run_id, SuggestionFilter(limit=25, offset=offset))
            assert total == count
            seen.extend(row.shared_id for row in page)
        assert len(seen) == count
        assert set(seen) == set(shared_ids)

        world.apply(run_id)
        for shared_id in shared_ids:
            assert (world.raw(shared_id) or {})["metadata"][notes][0]["value"] == "batch-updated"
        world.revert(run_id)
        world.assert_matches(before)


def test_scope_accounting_zero_scope_fails_loudly_and_cap_boundaries_match() -> None:
    """Empty scopes fail before generation; cap boundaries allow 10,000 and refuse 10,001."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("empty_scope") as world:
        info = world.create_text_template(("notes", "summary"))
        run_id = world.next_run_id("empty")
        world.register_run(run_id)
        config = TaskScopeConfig(
            mode="all",
            template_names=[info.template_name],
            target_property=info.name_of("notes"),
            property_type="text",
            language=world.default_language,
        )
        with pytest.raises(GenerateError, match="selected no entities"):
            asyncio.run(
                create_and_generate(
                    url=world.url,
                    name=run_id,
                    prompt="fill notes for everything in this empty template",
                    user=world.user,
                    password=world.password,
                    task_scope=config,
                )
            )

    # 9999/10,000/10,001 are impossible to seed cheaply as live entities, so the
    # cap oracle is the production enforcement function with real manifests.
    def manifest_with(count: int) -> MigrationManifest:
        return MigrationManifest(
            run_id="cap",
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            prompt="cap",
            script="x = 1",
            status=RunStatus.PLANNED,
            modified=[EntityIdentity(shared_id=f"e{i}") for i in range(count)],
        )

    enforce_cap(manifest_with(9999), cap=10000)
    enforce_cap(manifest_with(10000), cap=10000)
    with pytest.raises(CapExceededError):
        enforce_cap(manifest_with(10001), cap=10000)
