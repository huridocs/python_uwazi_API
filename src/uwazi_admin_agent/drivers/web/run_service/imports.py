"""Persist CSV-imported tasks without generating them (web service layer).

An import is a local, prompt-only operation: it must not call Uwazi or spend AI.
Each row becomes a normal run manifest carrying ``NOT_PLANNED`` and an empty
script, so the table, export, rename and delete paths keep using the same run
registry. Planning is an explicit operator action later.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterable
from datetime import datetime, timezone

import yaml
from loguru import logger

from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths
from uwazi_admin_agent.domain.run_name import validate_run_name
from uwazi_admin_agent.domain.task_import import ImportedTask, imported_manifest
from uwazi_admin_agent.drivers.runtime import build_backup_store
from uwazi_admin_agent.ports.backup_store_port import BackupStorePort

from .wiring import _paths


def create_not_planned_tasks(
    url: str,
    planned: Iterable[tuple[str, ImportedTask]],
    *,
    created_by: str = "",
    paths: InstancePaths | None = None,
    store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> tuple[str, ...]:
    """Write imported task manifests + prompt YAMLs; never generate.

    ``created_by`` is the IMPORTING operator's username: an import attributes
    the task to whoever ran it, never to the (unknown, possibly different)
    author of the exported CSV row.

    ``paths``/``store`` are injectable so the filesystem seam can be exercised
    with real objects and a temporary root. Collisions are refused before any
    file is written; the caller's ``assign_names`` already resolves the usual
    ones, so a collision here means another import/writer won the race.
    """
    target = paths or _paths(url)
    backup_store = store or build_backup_store(url)
    items = [(validate_run_name(name), task) for name, task in planned]
    for name, _task in items:
        if (target.runs_path / name / "manifest.json").exists():
            raise FileExistsError(f"A run named {name!r} already exists.")

    target.prompts_path.mkdir(parents=True, exist_ok=True)
    created_at = datetime.now(timezone.utc)
    created: list[str] = []
    for name, task in items:
        # The prompt reaches both places generation uses, but ``active_run.yaml``
        # is deliberately untouched: an imported task is not the CLI's active
        # run until planning (generation) actually starts.
        prompt_text = yaml.dump({"prompt": task.prompt})
        prompt_path = target.prompts_path / f"{name}.yaml"
        prompt_path.write_text(prompt_text, encoding="utf-8")

        run_path = target.runs_path / name
        run_path.mkdir(parents=True, exist_ok=True)
        shutil.copy2(prompt_path, run_path / prompt_path.name)

        backup_store.save_manifest(
            name,
            imported_manifest(
                name,
                task,
                created_at=created_at,
                snapshot_dir=str(run_path),
                created_by=created_by or None,
            ),
        )
        if task.feedback:
            feedback = feedback_store or SqliteFeedbackStore(target.feedback_db)
            feedback.import_feedback(task.feedback, name)
        created.append(name)

    logger.info("imported {} not-planned task(s)", len(created))
    return tuple(created)


__all__ = ["create_not_planned_tasks"]
