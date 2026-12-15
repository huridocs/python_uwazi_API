"""Offline tests for copying a task definition (real temp stores, no mocks)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.instance_paths import InstancePaths, instance_paths
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.script_llm import OLLAMA_CLOUD, ScriptLlmConfig
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import VALIDATION_CUSTOM, ValidationConfig
from uwazi_admin_agent.drivers.web.run_service.runs import copy_task
from uwazi_admin_agent.drivers.web.run_service.scope import update_task_scope_text
from uwazi_admin_agent.drivers.web.run_service.validation import update_validation_config_text

URL = "https://copy.example"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _paths(tmp_path: Path) -> InstancePaths:
    return instance_paths(URL, tmp_path / "instances")


def _source_manifest() -> MigrationManifest:
    return MigrationManifest(
        run_id="source",
        created_at=NOW,
        created_by="creator",
        prompt="Original prompt",
        validated_prompt="Original prompt, clarified",
        script="result = 1",
        status=RunStatus.PLANNED,
        snapshot_dir="/runs/source",
        task_scope=TaskScopeConfig(
            mode="filter",
            template_names=["Recommendation"],
            target_property="states",
            scope_filter="court is Kigali",
            selector_code="result = ['rec-1']",
            selector_explanation="court is Kigali",
            language="en",
        ).model_dump(mode="json"),
        validation_config=ValidationConfig(
            mode=VALIDATION_CUSTOM,
            property_name="states",
            property_type="text",
            template_names=["Recommendation"],
            sample_size=3,
            selector_code="result = ['rec-1', 'rec-2']",
            selector_explanation="the 2024 recommendations",
            shared_ids=["rec-1", "rec-2"],
            language="en",
        ).model_dump(mode="json"),
        entity_dates=EntityDateScope(created_from="2024-01-01", created_to="2024-12-31"),
        llm_budget=LlmBudget(
            max_cost=2.5,
            max_requests=50,
            price=LlmPrice(model="ollama/m", input_per_mtok=0.1, output_per_mtok=0.2),
        ),
        script_llm=ScriptLlmConfig(
            provider=OLLAMA_CLOUD,
            model="deepseek-v4.1-flash",
            base_url="https://proxy.test/v1",
        ),
    )


def test_copy_task_copies_the_whole_definition_as_a_fresh_draft(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    source = _source_manifest()
    store.save_manifest("source", source)

    new_name = copy_task(URL, "source", "copier", paths=paths, backup_store=store)

    assert new_name == "source copy"
    copied = store.load_manifest(new_name)
    assert copied.run_id == new_name
    assert copied.status is RunStatus.NOT_PLANNED
    assert copied.script == ""
    assert copied.created_by == "copier"
    assert copied.prompt == source.prompt
    assert copied.validated_prompt == source.validated_prompt
    assert copied.task_scope == source.task_scope
    assert copied.validation_config == source.validation_config
    assert copied.entity_dates == source.entity_dates
    assert copied.llm_budget == source.llm_budget
    assert copied.script_llm == source.script_llm
    assert copied.snapshot_dir == str(paths.runs_path / new_name)
    assert (paths.prompts_path / f"{new_name}.yaml").is_file()
    assert (paths.runs_path / new_name / f"{new_name}.yaml").is_file()
    # Runtime state and feedback do not travel.
    assert copied.modified == [] and copied.applied_writes == []
    assert copied.error is None


def test_copy_task_numbers_collisions_and_refuses_a_missing_source(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    store.save_manifest("source", _source_manifest())
    store.save_manifest("source copy", _source_manifest())

    new_name = copy_task(URL, "source", "copier", paths=paths, backup_store=store)

    assert new_name == "source copy 2"
    assert store.load_manifest(new_name).prompt == "Original prompt"
    with pytest.raises(FileNotFoundError):
        copy_task(URL, "missing", "copier", paths=paths, backup_store=store)


def test_copy_task_carries_operator_edits_to_the_scope_and_test_set_texts(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    store.save_manifest("source", _source_manifest())
    update_task_scope_text(URL, "source", "court is Musanze", backup_store=store)
    update_validation_config_text(URL, "source", "the 2025 judgments", paths=paths, backup_store=store)

    new_name = copy_task(URL, "source", "copier", paths=paths, backup_store=store)

    copied = store.load_manifest(new_name)
    assert copied.task_scope is not None
    assert copied.task_scope["scope_filter"] == "court is Musanze"
    assert copied.task_scope["selector_code"] == ""
    assert copied.validation_config is not None
    assert copied.validation_config["selector_explanation"] == "the 2025 judgments"
    assert copied.validation_config["selector_code"] == ""
    assert copied.validation_config["shared_ids"] == []


def test_copy_task_falls_back_to_the_frozen_validation_set_when_manifest_recipe_is_absent(tmp_path: Path) -> None:
    from uwazi_admin_agent.adapters.validation_store import ValidationStore
    from uwazi_admin_agent.domain.validation import ValidationSet, label_key

    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    source = _source_manifest().model_copy(update={"validation_config": None})
    store.save_manifest("source", source)
    frozen = ValidationSet(
        run_id="source",
        property_name="states",
        property_type="text",
        template_names=["Recommendation"],
        shared_ids=["rec-1"],
        labels={label_key("rec-1", "en"): "old"},
        mode=VALIDATION_CUSTOM,
        selector_code="result = ['rec-1']",
        selector_explanation="the frozen description",
        created_at=NOW,
    )
    ValidationStore(paths.runs_path / "source").save_set(frozen)

    new_name = copy_task(URL, "source", "copier", paths=paths, backup_store=store)

    copied = store.load_manifest(new_name)
    assert copied.validation_config is not None
    assert copied.validation_config["selector_explanation"] == "the frozen description"
    assert copied.validation_config["shared_ids"] == ["rec-1"]
