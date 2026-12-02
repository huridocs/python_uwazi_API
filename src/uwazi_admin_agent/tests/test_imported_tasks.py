"""Offline tests for the prompt-only import persistence seam.

Real filesystem objects and a temporary instance root; no mocks, no network,
no Uwazi credentials. The AI/planning path is not exercised here.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths, instance_paths
from uwazi_admin_agent.domain.manifest import RunStatus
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
