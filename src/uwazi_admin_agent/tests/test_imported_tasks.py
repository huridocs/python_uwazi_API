"""Offline tests for the prompt-only import persistence seam.

Real filesystem objects and a temporary instance root; no mocks, no network,
no Uwazi credentials. The AI/planning path is not exercised here.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths, instance_paths
from uwazi_admin_agent.domain.manifest import RunStatus
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry, FeedbackStatus
from uwazi_admin_agent.domain.task_import import ImportedTask
from uwazi_admin_agent.drivers.web.run_service.imports import create_not_planned_tasks

URL = "https://imports.example"


def _paths(tmp_path: Path) -> InstancePaths:
    return instance_paths(URL, tmp_path / "instances")


def test_import_writes_not_planned_manifests_and_prompt_yaml(tmp_path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)

    created = create_not_planned_tasks(
        URL,
        [
            ("first", ImportedTask("first", "do the first thing", "clarified first")),
            ("second", ImportedTask("second", "do the second thing")),
        ],
        created_by="importer",
        paths=paths,
        store=store,
    )

    assert created == ("first", "second")
    assert store.list_runs() == ["first", "second"]

    first = store.load_manifest("first")
    assert first.status is RunStatus.NOT_PLANNED
    assert first.script == ""
    assert first.prompt == "do the first thing"
    assert first.validated_prompt == "clarified first"
    assert first.snapshot_dir == str(paths.runs_path / "first")
    assert first.created_by == "importer"

    assert (paths.prompts_path / "first.yaml").is_file()
    assert (paths.runs_path / "first" / "first.yaml").is_file()
    assert "do the second thing" in (paths.prompts_path / "second.yaml").read_text(encoding="utf-8")


def test_import_refuses_an_existing_run_instead_of_overwriting_it(tmp_path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    task = ImportedTask("taken", "first prompt")

    create_not_planned_tasks(URL, [("taken", task)], paths=paths, store=store)

    with pytest.raises(FileExistsError):
        create_not_planned_tasks(URL, [("taken", task)], paths=paths, store=store)

    assert store.load_manifest("taken").prompt == "first prompt"


def test_import_persists_feedback_without_local_suggestion_link(tmp_path) -> None:
    paths = _paths(tmp_path)
    store = FilesystemBackupStore(paths.runs_path)
    feedback = SqliteFeedbackStore(paths.feedback_db)
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    entry = FeedbackEntry(
        run_id="source",
        suggestion_id=5,
        shared_id="entity-1",
        entity_title="Entity",
        current_value="old",
        proposed_value="new",
        reason="wrong",
        created_by="alice",
        task_prompt="do the thing",
        created_at=now,
        updated_at=now,
        status=FeedbackStatus.APPLIED,
        prompt_thread_id="thread-x",
        prompt_turn_id=2,
        prompt_version_id=3,
    )
    try:
        created = create_not_planned_tasks(
            URL,
            [
                ("with-feedback", ImportedTask("with-feedback", "do the thing", "do the thing, clarified", (entry,))),
                ("no-feedback", ImportedTask("no-feedback", "plain prompt")),
            ],
            created_by="importer",
            paths=paths,
            store=store,
            feedback_store=feedback,
        )

        assert created == ("with-feedback", "no-feedback")
        rows = feedback.list_feedback("with-feedback")
        assert len(rows) == 1
        imported = rows[0]
        assert imported.created_by == "alice"
        assert imported.reason == "wrong"
        assert imported.status is FeedbackStatus.APPLIED
        assert imported.task_prompt == "do the thing"
        assert imported.created_at == now
        assert imported.suggestion_id is None
        assert imported.prompt_thread_id is None
        assert imported.prompt_turn_id is None
        assert imported.prompt_version_id is None
        assert feedback.list_feedback("no-feedback") == []
    finally:
        feedback.close()
