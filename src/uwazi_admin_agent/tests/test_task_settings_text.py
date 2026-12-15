"""Offline tests for editable entity-set/test-set texts and CSV service export."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from pathlib import Path

import pytest

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.adapters.validation_store import ValidationStore
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.instance_paths import InstancePaths, instance_paths
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.script_llm import OLLAMA_CLOUD, ScriptLlmConfig
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import VALIDATION_AUTOMATIC, VALIDATION_CUSTOM, ValidationConfig, ValidationSet
from uwazi_admin_agent.drivers.web.review_page.task_settings_dialogs import entities_set_summary
from uwazi_admin_agent.drivers.web.review_page.task_settings_dialogs import (
    test_set_summary as format_test_set_summary,
)
from uwazi_admin_agent.drivers.web.run_service.runs import export_tasks_csv
from uwazi_admin_agent.drivers.web.run_service.scope import run_task_scope, update_task_scope_text
from uwazi_admin_agent.drivers.web.run_service.validation import (
    run_validation_config,
    update_validation_config_text,
)

URL = "https://texts.example"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _paths(tmp_path: Path) -> InstancePaths:
    return instance_paths(URL, tmp_path / "instances")


def _scope() -> TaskScopeConfig:
    return TaskScopeConfig(
        mode="filter",
        template_names=["Recommendation"],
        target_property="states",
        selector_code="result = ['rec-1']",
        scope_filter="court is Kigali",
        selector_explanation="court is Kigali",
    )


def _custom_validation() -> ValidationConfig:
    return ValidationConfig(
        mode=VALIDATION_CUSTOM,
        property_name="states",
        property_type="text",
        template_names=["Recommendation"],
        sample_size=3,
        selector_code="result = ['rec-1']",
        selector_explanation="the 2024 recommendations",
        shared_ids=["rec-1", "rec-2"],
    )


def test_update_task_scope_text_persists_and_drops_the_compiled_selector(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    store.save_manifest(
        "run",
        MigrationManifest(
            run_id="run",
            created_at=NOW,
            prompt="p",
            script="",
            status=RunStatus.PLANNED,
            task_scope=_scope().model_dump(mode="json"),
        ),
    )

    updated = update_task_scope_text(URL, "run", "  court is Musanze  ", backup_store=store)

    assert updated.mode == "filter"
    assert updated.scope_filter == "court is Musanze"
    assert updated.selector_explanation == "court is Musanze"
    assert updated.selector_code == ""
    persisted = store.load_manifest("run").task_scope
    assert persisted is not None
    assert persisted["scope_filter"] == "court is Musanze"
    assert persisted["selector_code"] == ""
    assert run_task_scope(URL, "run", backup_store=store) == updated
    with pytest.raises(ValueError, match="cannot be empty"):
        update_task_scope_text(URL, "run", "   ", backup_store=store)


def test_update_task_scope_text_refuses_non_filter_or_missing_scope(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    store.save_manifest(
        "all",
        MigrationManifest(
            run_id="all",
            created_at=NOW,
            prompt="p",
            script="",
            task_scope=TaskScopeConfig(mode="all", template_names=["T"]).model_dump(mode="json"),
        ),
    )
    store.save_manifest(
        "legacy",
        MigrationManifest(run_id="legacy", created_at=NOW, prompt="p", script=""),
    )

    with pytest.raises(ValueError, match="filter-based"):
        update_task_scope_text(URL, "all", "anything", backup_store=store)
    with pytest.raises(ValueError, match="no entity-set recipe"):
        update_task_scope_text(URL, "legacy", "anything", backup_store=store)


def test_update_validation_config_text_persists_and_keeps_the_frozen_members(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    store.save_manifest(
        "run",
        MigrationManifest(
            run_id="run",
            created_at=NOW,
            prompt="p",
            script="",
            validation_config=_custom_validation().model_dump(mode="json"),
        ),
    )
    frozen = ValidationSet(
        run_id="run",
        property_name="states",
        property_type="text",
        template_names=["Recommendation"],
        shared_ids=["rec-1", "rec-2"],
        labels={"rec-1|en": "old"},
        mode=VALIDATION_CUSTOM,
        selector_code="result = ['rec-1']",
        selector_explanation="the 2024 recommendations",
        created_at=NOW,
    )
    set_store = ValidationStore(paths.runs_path / "run")
    set_store.save_set(frozen)

    updated = update_validation_config_text(URL, "run", "  the 2025 judgments  ", paths=paths, backup_store=store)

    assert updated.selector_explanation == "the 2025 judgments"
    assert updated.selector_code == ""
    assert updated.shared_ids == []
    manifest = store.load_manifest("run")
    assert manifest.validation_config is not None
    assert manifest.validation_config["selector_explanation"] == "the 2025 judgments"
    assert manifest.validation_config["selector_code"] == ""
    assert manifest.validation_config["shared_ids"] == []
    stored_set = set_store.load_set()
    assert stored_set is not None
    assert stored_set.selector_explanation == "the 2025 judgments"
    assert stored_set.shared_ids == ["rec-1", "rec-2"]
    assert stored_set.selector_code == "result = ['rec-1']"
    current = run_validation_config(URL, "run", paths=paths, backup_store=store)
    assert current is not None
    assert current.selector_explanation == "the 2025 judgments"
    assert current.shared_ids == ["rec-1", "rec-2"]
    with pytest.raises(ValueError, match="cannot be empty"):
        update_validation_config_text(URL, "run", "", paths=paths, backup_store=store)


def test_update_validation_config_text_refuses_non_custom_or_missing_recipe(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    store.save_manifest(
        "automatic",
        MigrationManifest(
            run_id="automatic",
            created_at=NOW,
            prompt="p",
            script="",
            validation_config=ValidationConfig(mode=VALIDATION_AUTOMATIC, property_name="states").model_dump(mode="json"),
        ),
    )
    store.save_manifest("none", MigrationManifest(run_id="none", created_at=NOW, prompt="p", script=""))

    with pytest.raises(ValueError, match="custom test set"):
        update_validation_config_text(URL, "automatic", "anything", paths=paths, backup_store=store)
    with pytest.raises(ValueError, match="no test-set recipe"):
        update_validation_config_text(URL, "none", "anything", paths=paths, backup_store=store)


def test_export_tasks_csv_carries_task_definition_and_omits_runtime_and_provider(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    feedback = SqliteFeedbackStore(paths.feedback_db)
    try:
        store.save_manifest(
            "run",
            MigrationManifest(
                run_id="run",
                created_at=NOW,
                created_by="creator",
                prompt="Original prompt",
                validated_prompt="Original prompt, clarified",
                script="result = 1",
                status=RunStatus.PLANNED,
                task_scope=_scope().model_dump(mode="json"),
                validation_config=_custom_validation().model_dump(mode="json"),
                entity_dates=EntityDateScope(created_from="2024-01-01", created_to="2024-12-31"),
                llm_budget=LlmBudget(
                    max_cost=2.5,
                    max_requests=50,
                    price=LlmPrice(model="m", input_per_mtok=0.1, output_per_mtok=0.2),
                ),
                script_llm=ScriptLlmConfig(provider=OLLAMA_CLOUD, model="m"),
            ),
        )

        exported = export_tasks_csv(URL, backup_store=store, feedback_store=feedback)
    finally:
        feedback.close()

    row = next(csv.DictReader(io.StringIO(exported)))
    assert row["run_id"] == "run"
    assert row["prompt"] == "Original prompt"
    assert row["validated_prompt"] == "Original prompt, clarified"
    assert '"mode":"filter"' in row["task_scope"]
    assert '"selector_explanation":"the 2024 recommendations"' in row["validation_config"]
    assert '"created_from":"2024-01-01"' in row["entity_dates"]
    assert '"max_cost":2.5' in row["llm_budget"]
    assert row["feedback"] == ""
    assert "status" not in row and "script_llm" not in row and "error" not in row


def test_dialog_summaries_describe_persisted_recipes() -> None:
    assert entities_set_summary(None) == "No entity-set recipe is recorded for this task."
    assert "filter in Recommendation" in entities_set_summary(_scope())
    assert "All entities in all templates." in entities_set_summary(TaskScopeConfig(mode="all"))
    assert "where states is empty" in entities_set_summary(
        TaskScopeConfig(mode="empty", template_names=["T"], target_property="states")
    )
    assert format_test_set_summary(None) == "No test set is recorded for this task."
    assert "custom rule: up to 3 entities" in format_test_set_summary(_custom_validation())
    automatic = ValidationConfig(mode=VALIDATION_AUTOMATIC, property_name="title", template_names=["T"], sample_size=1)
    assert "automatic sample: up to 1 entity from T, measuring title." in format_test_set_summary(automatic)
