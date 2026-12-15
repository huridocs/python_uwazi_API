"""Import task definitions from the CSV the runs table exports (pure).

The CSV carries the portable task definition: prompts, entity scope, test-set
recipe, entity-date window, AI allowance, and feedback. Lifecycle columns are
not part of the format, and the custom script-LLM provider is intentionally
absent. There is no legacy-format fallback: a file missing one of the required
columns is refused with a clear error.

Pure: no I/O, no NiceGUI. The web driver reads the uploaded bytes, calls
:func:`parse_tasks_csv`, then persists each task as ``NOT_PLANNED`` through
:func:`imported_manifest`; the AI generation/planning pass runs only when the
operator explicitly asks for it.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .entity_dates import EntityDateScope
from .llm_budget import LlmBudget
from .manifest import MigrationManifest, RunStatus
from .prompt_feedback import FeedbackEntry
from .run_name import free_copy_name, validate_run_name
from .script_llm import ScriptLlmConfig
from .task_export import EXPORT_COLUMNS
from .task_scope import TaskScopeConfig
from .validation import ValidationConfig

REQUIRED_COLUMNS: tuple[str, ...] = EXPORT_COLUMNS


@dataclass(frozen=True)
class ImportedTask:
    """One task definition recovered from a CSV row."""

    run_id: str
    prompt: str
    validated_prompt: str | None = None
    feedback: tuple[FeedbackEntry, ...] = ()
    task_scope: TaskScopeConfig | None = None
    validation_config: ValidationConfig | None = None
    entity_dates: EntityDateScope | None = None
    llm_budget: LlmBudget | None = None
    script_llm: ScriptLlmConfig | None = None


def imported_manifest(
    name: str,
    task: ImportedTask,
    *,
    created_at: datetime | None = None,
    snapshot_dir: str | None = None,
    created_by: str | None = None,
) -> MigrationManifest:
    """Build the prompt-only manifest for one imported task (pure).

    ``script`` is empty and the status is ``NOT_PLANNED``: importing must not
    spend AI. Planning later replaces this manifest through the normal
    generation path. ``created_by`` is the IMPORTING operator, not whoever
    authored the CSV row. ``script_llm`` is normally ``None`` for CSV imports
    (custom provider information is never exported) but is carried for in-app
    task copies.
    """
    name = validate_run_name(name)
    return MigrationManifest(
        run_id=name,
        created_at=created_at or datetime.now(timezone.utc),
        created_by=created_by,
        prompt=task.prompt,
        validated_prompt=task.validated_prompt,
        script="",
        status=RunStatus.NOT_PLANNED,
        snapshot_dir=snapshot_dir,
        task_scope=task.task_scope.model_dump(mode="json") if task.task_scope is not None else None,
        validation_config=(task.validation_config.model_dump(mode="json") if task.validation_config is not None else None),
        entity_dates=task.entity_dates,
        llm_budget=task.llm_budget,
        script_llm=task.script_llm,
    )


@dataclass(frozen=True)
class TaskImport:
    """The outcome of parsing an uploaded file: tasks, skipped rows, or an error."""

    tasks: tuple[ImportedTask, ...] = ()
    skipped: tuple[str, ...] = ()
    error: str = ""

    @property
    def ok(self) -> bool:
        """True when the file was understood well enough to import something."""
        return not self.error


def _model_cell(raw: str, model_type: Any, column: str) -> Any:
    """Parse one JSON object cell into a domain model (pure)."""
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"{column} must be a JSON object")
    return model_type.model_validate(parsed)


def parse_tasks_csv(text: str) -> TaskImport:
    """Parse exported task CSV text into importable tasks (pure).

    Every export column is required (no legacy fallback). A row without a
    prompt, with an unsafe run id, repeating an id already seen, or carrying
    invalid JSON/domain values is SKIPPED with a human-readable reason instead
    of aborting the whole file: an operator fixing a spreadsheet should not
    lose the good rows. A byte-order mark (Excel) is tolerated.
    """
    content = (text or "").lstrip("\ufeff")
    if not content.strip():
        return TaskImport(error="The file is empty")

    reader = csv.DictReader(io.StringIO(content))
    fields = {(name or "").strip() for name in (reader.fieldnames or ())}
    missing = [column for column in REQUIRED_COLUMNS if column not in fields]
    if missing:
        listed = ", ".join(repr(column) for column in missing)
        return TaskImport(error=f"The CSV is missing the column(s) {listed}. Export the tasks first and import that file.")

    tasks: list[ImportedTask] = []
    skipped: list[str] = []
    seen: set[str] = set()
    for line, row in enumerate(reader, start=2):
        values = {(key or "").strip(): value for key, value in row.items()}
        prompt = _cell(values.get("prompt"))
        if not prompt:
            skipped.append(f"line {line}: no prompt")
            continue
        try:
            run_id = validate_run_name(_cell(values.get("run_id")))
        except ValueError as exc:
            skipped.append(f"line {line}: {exc}")
            continue
        if run_id in seen:
            skipped.append(f"line {line}: duplicate run id {run_id!r}")
            continue
        raw_scope = _cell(values.get("task_scope"))
        raw_validation = _cell(values.get("validation_config"))
        raw_dates = _cell(values.get("entity_dates"))
        raw_budget = _cell(values.get("llm_budget"))
        try:
            task_scope = _model_cell(raw_scope, TaskScopeConfig, "task_scope") if raw_scope else None
            validation_config = (
                _model_cell(raw_validation, ValidationConfig, "validation_config") if raw_validation else None
            )
            entity_dates = _model_cell(raw_dates, EntityDateScope, "entity_dates") if raw_dates else None
            llm_budget = _model_cell(raw_budget, LlmBudget, "llm_budget") if raw_budget else None
            raw_feedback = _cell(values.get("feedback"))
            feedback: tuple[FeedbackEntry, ...] = ()
            if raw_feedback:
                parsed_feedback = json.loads(raw_feedback)
                if not isinstance(parsed_feedback, list):
                    raise ValueError("feedback must be a JSON list")
                feedback = tuple(FeedbackEntry.model_validate(item) for item in parsed_feedback)
        except Exception as exc:  # noqa: BLE001 — one bad row must not abort the import
            skipped.append(f"line {line}: invalid task definition: {exc}")
            continue
        seen.add(run_id)
        validated = _cell(values.get("validated_prompt")) or None
        # An identical copy is noise: generation falls back to the prompt anyway.
        tasks.append(
            ImportedTask(
                run_id=run_id,
                prompt=prompt,
                validated_prompt=None if validated == prompt else validated,
                feedback=feedback,
                task_scope=task_scope,
                validation_config=validation_config,
                entity_dates=entity_dates,
                llm_budget=llm_budget,
            )
        )

    if not tasks:
        reason = "; ".join(skipped) if skipped else "the file has no rows"
        return TaskImport(skipped=tuple(skipped), error=f"No task could be imported ({reason})")
    return TaskImport(tasks=tuple(tasks), skipped=tuple(skipped))


def assign_names(
    tasks: Iterable[ImportedTask],
    taken: Iterable[str],
) -> tuple[tuple[str, ImportedTask], ...]:
    """Pair each task with a run name that does not collide (pure).

    ``taken`` is the instance's existing run ids (plus any in-flight claims). A
    colliding id becomes ``"<id> copy"``/``"<id> copy 2"`` and the batch itself
    is checked too, so one file cannot produce two runs with the same folder.
    """
    used = {str(name).strip() for name in taken if str(name).strip()}
    planned: list[tuple[str, ImportedTask]] = []
    for task in tasks:
        name = task.run_id
        if name in used:
            name = free_copy_name(task.run_id, used)
        used.add(name)
        planned.append((name, task))
    return tuple(planned)


def _cell(value: object) -> str:
    """One CSV cell as stripped text (missing/None -> empty)."""
    return str(value).strip() if value is not None else ""


__all__ = [
    "REQUIRED_COLUMNS",
    "ImportedTask",
    "TaskImport",
    "assign_names",
    "imported_manifest",
    "parse_tasks_csv",
]
