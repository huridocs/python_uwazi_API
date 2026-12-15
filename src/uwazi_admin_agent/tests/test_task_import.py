"""Offline unit tests for the task CSV import seam (pure).

Per ``AGENTS.md``: literal inputs, plain assertions, no mocks, no network, no
NiceGUI rendering.
"""

from __future__ import annotations

from datetime import datetime, timezone

from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice
from uwazi_admin_agent.domain.manifest import RunStatus
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry, FeedbackStatus
from uwazi_admin_agent.domain.script_llm import OPENCODE_GO, ScriptLlmConfig
from uwazi_admin_agent.domain.task_export import EXPORT_COLUMNS, tasks_csv
from uwazi_admin_agent.domain.task_import import (
    ImportedTask,
    assign_names,
    imported_manifest,
    parse_tasks_csv,
)
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import VALIDATION_CUSTOM, ValidationConfig


def _row(run_id: str, prompt: str, validated_prompt: str = "", **cells: object) -> dict[str, object]:
    return {
        "run_id": run_id,
        "prompt": prompt,
        "validated_prompt": validated_prompt,
        "task_scope": "",
        "validation_config": "",
        "entity_dates": "",
        "llm_budget": "",
        "feedback": "",
        **cells,
    }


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
        input_properties=["judge"],
    )


def _budget() -> LlmBudget:
    return LlmBudget(
        max_cost=2.5,
        max_requests=50,
        price=LlmPrice(model="m", input_per_mtok=0.1, output_per_mtok=0.2),
    )


def test_export_round_trips_through_the_import_parser() -> None:
    exported = tasks_csv([_row("classify", "Line one\nLine two", "Line one\nLine two, clarified")])

    result = parse_tasks_csv(exported)

    assert result.ok
    assert result.skipped == ()
    assert result.tasks == (ImportedTask("classify", "Line one\nLine two", "Line one\nLine two, clarified"),)
    assert result.tasks[0].feedback == ()


def test_export_round_trips_the_whole_wizard_owned_task_definition() -> None:
    scope = _scope()
    validation = _validation()
    dates = EntityDateScope(created_from="2024-01-01", created_to="2024-12-31")
    exported = tasks_csv(
        [
            _row(
                "full",
                "do the thing",
                "do the thing, clarified",
                task_scope=scope,
                validation_config=validation,
                entity_dates=dates,
                llm_budget=_budget(),
            )
        ]
    )

    result = parse_tasks_csv(exported)

    assert result.ok
    task = result.tasks[0]
    assert task.prompt == "do the thing"
    assert task.validated_prompt == "do the thing, clarified"
    assert task.task_scope == scope
    assert task.validation_config == validation
    assert task.entity_dates == dates
    assert task.llm_budget == _budget()
    assert task.script_llm is None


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
    cell = entry.model_dump(mode="json")
    exported = tasks_csv([_row("classify", "do the thing", "clarified", feedback=[cell])])

    result = parse_tasks_csv(exported)

    assert result.ok
    assert len(result.tasks) == 1
    imported = result.tasks[0]
    assert imported.feedback == (entry,)
    assert imported.feedback[0].created_by == "alice"


def test_malformed_task_definition_json_skips_only_that_row() -> None:
    exported = tasks_csv(
        [
            _row("bad-scope", "work", task_scope="not json"),
            _row("non-object-validation", "work", validation_config="[]"),
            _row("bad-budget", "work", llm_budget="{}"),
            _row("bad-feedback", "work", feedback="{}"),
            _row("good", "work"),
        ]
    )

    result = parse_tasks_csv(exported)

    assert [task.run_id for task in result.tasks] == ["good"]
    assert len(result.skipped) == 4
    assert all("invalid task definition" in reason for reason in result.skipped)


def test_import_tolerates_a_byte_order_mark_and_strips_cells() -> None:
    text = "\ufeff" + tasks_csv([_row("  spaced  ", "  do the thing  ")])

    result = parse_tasks_csv(text)

    assert result.ok
    assert result.tasks[0].run_id == "spaced"
    assert result.tasks[0].prompt == "do the thing"


def test_a_row_without_prompt_is_skipped_and_the_rest_imported() -> None:
    result = parse_tasks_csv(tasks_csv([_row("good", "work"), _row("empty", "")]))

    assert [task.run_id for task in result.tasks] == ["good"]
    assert result.skipped and "no prompt" in result.skipped[0]


def test_duplicate_run_ids_and_unsafe_names_are_skipped() -> None:
    text = tasks_csv([_row("same", "a"), _row("same", "b"), _row("../escape", "c")])

    result = parse_tasks_csv(text)

    assert [task.run_id for task in result.tasks] == ["same"]
    assert any("duplicate" in reason for reason in result.skipped)
    assert any("cannot contain" in reason for reason in result.skipped)


def test_a_validated_prompt_equal_to_the_prompt_is_dropped() -> None:
    result = parse_tasks_csv(tasks_csv([_row("r", "same text", "same text")]))

    assert result.tasks[0].validated_prompt is None


def test_a_missing_required_column_is_a_clear_error() -> None:
    result = parse_tasks_csv('"name","prompt"\n"x","y"\n')

    assert not result.ok
    assert "'run_id'" in result.error


def test_legacy_lifecycle_csv_is_refused_without_backwards_compatibility() -> None:
    legacy_header = '"run_id","status","created_at","prompt","modified","deleted","created","rewired","error"\n'
    legacy_row = '"r","planned","2026-01-01","do it","0","0","0","0",""\n'

    result = parse_tasks_csv(legacy_header + legacy_row)

    assert not result.ok
    assert "'task_scope'" in result.error
    assert "'llm_budget'" in result.error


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


def test_export_columns_omit_runtime_and_custom_provider_columns() -> None:
    for column in (
        "status",
        "created_at",
        "last_executed_at",
        "modified",
        "deleted",
        "created",
        "rewired",
        "error",
        "script_llm",
    ):
        assert column not in EXPORT_COLUMNS
