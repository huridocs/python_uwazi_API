"""Offline unit tests for the task CSV import seam (pure).

Per ``AGENTS.md``: literal inputs, plain assertions, no mocks, no network, no
NiceGUI rendering.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone

from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry, FeedbackStatus
from uwazi_admin_agent.domain.script_llm import OPENCODE_GO, ScriptLlmConfig
from uwazi_admin_agent.domain.task_export import (
    EXPORT_COLUMNS,
    EXPORT_FORMAT_VERSION,
    task_definition_row,
    tasks_csv,
)
from uwazi_admin_agent.domain.task_import import (
    ImportedTask,
    assign_names,
    imported_manifest,
    parse_tasks_csv,
)
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import VALIDATION_CUSTOM, ValidationConfig

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _scope() -> TaskScopeConfig:
    return TaskScopeConfig(
        mode="filter",
        template_names=["Recommendation"],
        target_property="states",
        property_type="text",
        scope_filter="court is Kigali",
        selector_code="result = ['rec-1']",
        selector_explanation="court is Kigali",
        language="fr",
        sources=["main_pdf", "metadata"],
        input_language_mode="specific_fallback",
        input_languages=["fr", "en"],
        output_language_mode="specific",
        output_languages=["en"],
        input_properties=["judge"],
    )


def _validation() -> ValidationConfig:
    return ValidationConfig(
        mode=VALIDATION_CUSTOM,
        property_name="states",
        property_type="text",
        template_names=["Recommendation"],
        sample_size=7,
        selector_code="result = ['rec-1', 'rec-2']",
        selector_explanation="the 2024 recommendations",
        shared_ids=["rec-1", "rec-2"],
        language="fr",
        sources=["main_pdf", "metadata"],
        input_language_mode="specific_fallback",
        input_languages=["fr", "en"],
        output_language_mode="specific",
        output_languages=["en"],
        input_properties=["judge"],
    )


def _budget() -> LlmBudget:
    return LlmBudget(
        max_cost=2.5,
        max_requests=50,
        price=LlmPrice(model="m", input_per_mtok=0.1, output_per_mtok=0.2),
    )


def _manifest(
    run_id: str = "classify",
    prompt: str = "do the thing",
    validated_prompt: str | None = None,
    **fields: object,
) -> MigrationManifest:
    return MigrationManifest(
        run_id=run_id,
        created_at=NOW,
        prompt=prompt,
        validated_prompt=validated_prompt,
        script="",
        **fields,
    )


def _export(
    *,
    run_id: str = "classify",
    prompt: str = "do the thing",
    validated_prompt: str | None = None,
    feedback: tuple[FeedbackEntry, ...] = (),
    **fields: object,
) -> str:
    manifest = _manifest(run_id, prompt, validated_prompt, **fields)
    return tasks_csv([task_definition_row(manifest, feedback)])


def _flat_row(run_id: str, prompt: str = "work", **overrides: object) -> dict[str, str]:
    row = task_definition_row(_manifest(run_id, prompt))
    row.update({key: str(value) for key, value in overrides.items()})
    return row


def test_export_round_trips_through_the_import_parser() -> None:
    exported = _export(prompt="Line one\nLine two", validated_prompt="Line one\nLine two, clarified")

    result = parse_tasks_csv(exported)

    assert result.ok
    assert result.skipped == ()
    assert result.tasks == (ImportedTask("classify", "Line one\nLine two", "Line one\nLine two, clarified"),)
    assert result.tasks[0].feedback == ()


def test_export_flattens_the_whole_task_definition_into_readable_columns() -> None:
    scope = _scope()
    validation = _validation()
    script_llm = ScriptLlmConfig(
        provider=OPENCODE_GO,
        model="deepseek-v4.1-flash",
        base_url="https://proxy.test/v1",
    )
    exported = _export(
        run_id="full",
        prompt="do the thing",
        validated_prompt="do the thing, clarified",
        task_scope=scope.model_dump(mode="json"),
        validation_config=validation.model_dump(mode="json"),
        entity_dates=EntityDateScope(created_from="2024-01-01", created_to="2024-12-31"),
        llm_budget=_budget(),
        script_llm=script_llm,
    )

    row = next(csv.DictReader(io.StringIO(exported)))
    assert row["format_version"] == EXPORT_FORMAT_VERSION
    assert row["task_name"] == "full"
    assert row["scope_mode"] == "filter"
    assert row["scope_templates"] == "Recommendation"
    assert row["scope_target_property"] == "states"
    assert row["scope_language"] == "fr"
    assert row["scope_sources"] == "main_pdf; metadata"
    assert row["scope_input_language_mode"] == "specific_fallback"
    assert row["scope_input_languages"] == "fr; en"
    assert row["scope_output_language_mode"] == "specific"
    assert row["scope_output_languages"] == "en"
    assert row["scope_input_properties"] == "judge"
    assert row["scope_selector_code"] == "result = ['rec-1']"
    assert row["test_set_mode"] == VALIDATION_CUSTOM
    assert row["test_set_property"] == "states"
    assert row["test_set_sample_size"] == "7"
    assert row["test_set_language"] == "fr"
    assert row["test_set_sources"] == "main_pdf; metadata"
    assert row["test_set_input_language_mode"] == "specific_fallback"
    assert row["test_set_input_languages"] == "fr; en"
    assert row["test_set_output_language_mode"] == "specific"
    assert row["test_set_output_languages"] == "en"
    assert row["test_set_input_properties"] == "judge"
    assert row["test_set_shared_ids"] == "rec-1; rec-2"
    assert row["test_set_selector_code"] == "result = ['rec-1', 'rec-2']"
    assert row["created_from"] == "2024-01-01"
    assert row["created_to"] == "2024-12-31"
    assert row["ai_max_cost"] == "2.5"
    assert row["ai_max_requests"] == "50"
    assert row["ai_price_model"] == "m"
    assert row["ai_input_per_mtok"] == "0.1"
    assert row["ai_output_per_mtok"] == "0.2"
    assert row["script_llm_provider"] == OPENCODE_GO
    assert row["script_llm_model"] == "deepseek-v4.1-flash"
    assert row["script_llm_base_url"] == "https://proxy.test/v1"
    for legacy in ("run_id", "task_scope", "test_set_config", "validation_config", "entity_dates", "llm_budget"):
        assert legacy not in row

    result = parse_tasks_csv(exported)

    assert result.ok
    task = result.tasks[0]
    assert task.prompt == "do the thing"
    assert task.validated_prompt == "do the thing, clarified"
    assert task.task_scope == scope
    assert task.validation_config == validation
    assert task.entity_dates == EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")
    assert task.llm_budget == _budget()
    assert task.script_llm == script_llm


def test_export_omits_the_script_llm_api_key() -> None:
    secret = "super-secret-key"
    config = ScriptLlmConfig(provider=OPENCODE_GO, model="m", api_key=secret)

    exported = _export(script_llm=config)

    assert secret not in exported
    row = next(csv.DictReader(io.StringIO(exported)))
    assert "api_key" not in row
    assert row["script_llm_model"] == "m"


def test_list_cells_escape_separators_and_backslashes() -> None:
    scope = TaskScopeConfig(mode="all", template_names=["A; B", r"C\D"])

    exported = _export(task_scope=scope.model_dump(mode="json"))

    row = next(csv.DictReader(io.StringIO(exported)))
    assert row["scope_templates"] == r"A\; B; C\\D"
    result = parse_tasks_csv(exported)
    assert result.ok
    assert result.tasks[0].task_scope == scope


def test_export_round_trips_feedback_json_through_the_import_parser() -> None:
    entry = FeedbackEntry(
        run_id="classify",
        suggestion_id=4,
        shared_id="entity-1",
        entity_title="Entity One",
        property_name="document_ref",
        current_value="old",
        proposed_value="new",
        reason="because",
        created_by="alice",
        task_prompt="do the thing",
        created_at=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        updated_at=datetime(2026, 1, 1, 12, 5, tzinfo=timezone.utc),
        status=FeedbackStatus.APPLIED,
    )
    row = task_definition_row(_manifest("classify", "do the thing", "clarified"))
    row["feedback"] = json.dumps([entry.model_dump(mode="json")], ensure_ascii=False)
    exported = tasks_csv([row])

    result = parse_tasks_csv(exported)

    assert result.ok
    assert len(result.tasks) == 1
    imported = result.tasks[0]
    assert imported.feedback == (entry,)
    assert imported.feedback[0].created_by == "alice"


def test_malformed_flat_task_definition_skips_only_that_row() -> None:
    exported = tasks_csv(
        [
            _flat_row("bad-scope", scope_mode="bogus"),
            _flat_row("bad-test-set", test_set_mode="custom", test_set_sample_size="many"),
            _flat_row("bad-budget", ai_max_cost="not a number"),
            _flat_row("bad-feedback", feedback="{}"),
            _flat_row("bad-provider", script_llm_provider="bogus", script_llm_model="m"),
            _flat_row("bad-version", format_version="2"),
            _flat_row("good"),
        ]
    )

    result = parse_tasks_csv(exported)

    assert [task.run_id for task in result.tasks] == ["good"]
    assert len(result.skipped) == 6
    assert sum("invalid task definition" in reason for reason in result.skipped) == 5
    assert any("format_version" in reason for reason in result.skipped)


def test_import_tolerates_a_byte_order_mark_and_strips_cells() -> None:
    row = _flat_row("spaced", "do the thing")
    row["task_name"] = "  spaced  "
    row["prompt"] = "  do the thing  "
    row["scope_mode"] = "all"
    row["scope_templates"] = " Recommendation ; Case "
    text = "\ufeff" + tasks_csv([row])

    result = parse_tasks_csv(text)

    assert result.ok
    task = result.tasks[0]
    assert task.run_id == "spaced"
    assert task.prompt == "do the thing"
    assert task.task_scope is not None
    assert task.task_scope.template_names == ["Recommendation", "Case"]


def test_a_row_without_prompt_is_skipped_and_the_rest_imported() -> None:
    result = parse_tasks_csv(tasks_csv([_flat_row("good"), _flat_row("empty", "")]))

    assert [task.run_id for task in result.tasks] == ["good"]
    assert result.skipped and "no prompt" in result.skipped[0]


def test_duplicate_run_ids_and_unsafe_names_are_skipped() -> None:
    text = tasks_csv([_flat_row("same", "a"), _flat_row("same", "b"), _flat_row("../escape", "c")])

    result = parse_tasks_csv(text)

    assert [task.run_id for task in result.tasks] == ["same"]
    assert any("duplicate" in reason for reason in result.skipped)
    assert any("cannot contain" in reason for reason in result.skipped)


def test_a_validated_prompt_equal_to_the_prompt_is_dropped() -> None:
    result = parse_tasks_csv(_export(prompt="same text", validated_prompt="same text"))

    assert result.tasks[0].validated_prompt is None
    row = next(csv.DictReader(io.StringIO(_export(prompt="same text", validated_prompt="same text"))))
    assert row["validated_prompt"] == ""


def test_a_missing_required_column_is_a_clear_error() -> None:
    result = parse_tasks_csv('"task_name","format_version"\n"x","1"\n')

    assert not result.ok
    assert "'prompt'" in result.error
    assert "'scope_mode'" in result.error


def test_legacy_lifecycle_csv_is_refused_without_backwards_compatibility() -> None:
    legacy_header = '"run_id","status","created_at","prompt","modified","deleted","created","rewired","error"\n'
    legacy_row = '"r","planned","2026-01-01","do it","0","0","0","0",""\n'

    result = parse_tasks_csv(legacy_header + legacy_row)

    assert not result.ok
    assert "'format_version'" in result.error
    assert "'task_name'" in result.error


def test_the_old_json_columns_are_not_accepted() -> None:
    old_header = (
        '"run_id","prompt","validated_prompt","task_scope","test_set_config","entity_dates","llm_budget","feedback"\n'
        '"r","do it","","{}","{}","{}","{}",""\n'
    )

    result = parse_tasks_csv(old_header)

    assert not result.ok
    assert "'format_version'" in result.error
    assert "'scope_mode'" in result.error


def test_empty_file_is_an_error() -> None:
    assert parse_tasks_csv("   ").error == "The file is empty"


def test_assign_names_keeps_free_names_and_renames_collisions() -> None:
    tasks = (ImportedTask("fresh", "p"), ImportedTask("taken", "p"), ImportedTask("taken copy", "p"))

    planned = assign_names(tasks, ["taken"])

    assert [name for name, _task in planned] == ["fresh", "taken copy", "taken copy copy"]
    assert [task.run_id for _name, task in planned] == ["fresh", "taken", "taken copy"]


def test_imported_manifest_carries_every_task_definition_field() -> None:
    created = datetime(2026, 1, 2, 3, 4, tzinfo=timezone.utc)
    scope = _scope()
    validation = _validation()
    dates = EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")
    script_llm = ScriptLlmConfig(provider=OPENCODE_GO, model="deepseek-v4.1-flash")
    task = ImportedTask(
        "classify",
        "do the thing",
        "do the thing, clarified",
        task_scope=scope,
        validation_config=validation,
        entity_dates=dates,
        llm_budget=_budget(),
        script_llm=script_llm,
    )

    manifest = imported_manifest("classify-copy", task, created_at=created, snapshot_dir="/runs/classify-copy")

    assert manifest.run_id == "classify-copy"
    assert manifest.status is RunStatus.NOT_PLANNED
    assert manifest.script == ""
    assert manifest.prompt == "do the thing"
    assert manifest.validated_prompt == "do the thing, clarified"
    assert manifest.task_scope == scope.model_dump(mode="json")
    assert manifest.validation_config == validation.model_dump(mode="json")
    assert manifest.entity_dates == dates
    assert manifest.llm_budget == _budget()
    assert manifest.script_llm == script_llm
    assert manifest.created_at == created
    assert manifest.snapshot_dir == "/runs/classify-copy"
    assert manifest.error is None and manifest.error_step is None


def test_export_columns_omit_runtime_and_legacy_json_columns() -> None:
    for column in (
        "status",
        "created_at",
        "last_executed_at",
        "modified",
        "deleted",
        "created",
        "rewired",
        "error",
        "script",
        "run_id",
        "task_scope",
        "validation_config",
        "test_set_config",
        "entity_dates",
        "llm_budget",
    ):
        assert column not in EXPORT_COLUMNS
    for column in (
        "format_version",
        "task_name",
        "scope_language",
        "scope_sources",
        "scope_input_language_mode",
        "scope_input_languages",
        "scope_output_language_mode",
        "scope_output_languages",
        "scope_input_properties",
        "test_set_language",
        "test_set_sources",
        "test_set_input_language_mode",
        "test_set_input_languages",
        "test_set_output_language_mode",
        "test_set_output_languages",
        "test_set_input_properties",
        "test_set_shared_ids",
        "script_llm_provider",
        "script_llm_model",
        "script_llm_base_url",
    ):
        assert column in EXPORT_COLUMNS
    assert "script_llm" not in EXPORT_COLUMNS
