"""Import task definitions from the flat CSV the runs table exports (pure).

The CSV carries the portable task definition: prompts, entity scope and its
source/language preconditions, test-set recipe, entity-date window, AI
allowance, custom script-LLM provider choice (provider/model/base URL; never
the API key), and feedback. Lifecycle columns are not part of the format, and
there is no legacy-format fallback: a file missing one of the flat columns is
refused with a clear error.

Pure: no I/O, no NiceGUI. The web driver reads the uploaded bytes, calls
:func:`parse_tasks_csv`, then persists each task as ``NOT_PLANNED`` through
:func:`imported_manifest`; the AI generation/planning pass runs only when the
operator explicitly asks for it.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from .entity_dates import EntityDateScope
from .llm_budget import LlmBudget, LlmPrice
from .manifest import MigrationManifest, RunStatus
from .prompt_feedback import FeedbackEntry
from .run_name import free_copy_name, validate_run_name
from .script_llm import SCRIPT_LLM_PROVIDERS, ScriptLlmConfig
from .task_export import EXPORT_COLUMNS, EXPORT_FORMAT_VERSION
from .task_scope import TASK_SCOPE_ALL, TaskScopeConfig
from .validation import VALIDATION_NONE, ValidationConfig

REQUIRED_COLUMNS: tuple[str, ...] = EXPORT_COLUMNS

_SCOPE_COLUMNS: tuple[str, ...] = (
    "scope_mode",
    "scope_templates",
    "scope_target_property",
    "scope_property_type",
    "scope_language",
    "scope_sources",
    "scope_input_language_mode",
    "scope_input_languages",
    "scope_output_language_mode",
    "scope_output_languages",
    "scope_input_properties",
    "scope_filter",
    "scope_selector_explanation",
    "scope_selector_code",
)

_TEST_SET_COLUMNS: tuple[str, ...] = (
    "test_set_mode",
    "test_set_property",
    "test_set_property_type",
    "test_set_templates",
    "test_set_sample_size",
    "test_set_language",
    "test_set_sources",
    "test_set_input_language_mode",
    "test_set_input_languages",
    "test_set_output_language_mode",
    "test_set_output_languages",
    "test_set_input_properties",
    "test_set_shared_ids",
    "test_set_selector_explanation",
    "test_set_selector_code",
)

_BUDGET_COLUMNS: tuple[str, ...] = (
    "ai_max_cost",
    "ai_max_requests",
    "ai_price_model",
    "ai_input_per_mtok",
    "ai_output_per_mtok",
)

_SCRIPT_LLM_COLUMNS: tuple[str, ...] = (
    "script_llm_provider",
    "script_llm_model",
    "script_llm_base_url",
)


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
    prompt_rebuild_allowed: bool = True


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
    authored the CSV row. ``script_llm`` carries the provider/model/base URL
    only; the API key is never part of the manifest or the CSV and must be
    provided on the destination instance before script-LLM calls can run.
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
        prompt_rebuild_allowed=task.prompt_rebuild_allowed,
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


def _parse_list(raw: str) -> list[str]:
    """Split a semicolon-separated list cell, honouring ``\\;`` / ``\\\\``."""
    text = (raw or "").strip()
    if not text:
        return []
    items: list[str] = []
    current: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in (";", "\\"):
            current.append(text[index + 1])
            index += 2
            continue
        if char == ";":
            item = "".join(current).strip()
            if item:
                items.append(item)
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    item = "".join(current).strip()
    if item:
        items.append(item)
    return items


def _required_float(raw: str, column: str) -> float:
    if not raw:
        raise ValueError(f"{column} is required")
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{column} must be a number") from exc


def _required_int(raw: str, column: str, *, default: int | None = None) -> int:
    if not raw:
        if default is not None:
            return default
        raise ValueError(f"{column} is required")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{column} must be an integer") from exc


def _parse_scope(cells: Mapping[str, str]) -> TaskScopeConfig | None:
    if not any(cells[column] for column in _SCOPE_COLUMNS):
        return None
    return TaskScopeConfig(
        mode=cells["scope_mode"] or TASK_SCOPE_ALL,
        template_names=_parse_list(cells["scope_templates"]),
        target_property=cells["scope_target_property"],
        property_type=cells["scope_property_type"],
        scope_filter=cells["scope_filter"],
        selector_code=cells["scope_selector_code"],
        selector_explanation=cells["scope_selector_explanation"],
        language=cells["scope_language"] or "en",
        sources=_parse_list(cells["scope_sources"]),
        input_language_mode=cells["scope_input_language_mode"] or "match",
        input_languages=_parse_list(cells["scope_input_languages"]),
        output_language_mode=cells["scope_output_language_mode"] or "source",
        output_languages=_parse_list(cells["scope_output_languages"]),
        input_properties=_parse_list(cells["scope_input_properties"]),
    )


def _parse_test_set(cells: Mapping[str, str]) -> ValidationConfig | None:
    if not any(cells[column] for column in _TEST_SET_COLUMNS):
        return None
    sample_size = _required_int(cells["test_set_sample_size"], "test_set_sample_size", default=30)
    return ValidationConfig(
        mode=cells["test_set_mode"] or VALIDATION_NONE,
        property_name=cells["test_set_property"],
        property_type=cells["test_set_property_type"],
        template_names=_parse_list(cells["test_set_templates"]),
        sample_size=sample_size,
        selector_code=cells["test_set_selector_code"],
        selector_explanation=cells["test_set_selector_explanation"],
        shared_ids=_parse_list(cells["test_set_shared_ids"]),
        language=cells["test_set_language"] or "en",
        sources=_parse_list(cells["test_set_sources"]),
        input_language_mode=cells["test_set_input_language_mode"] or "match",
        input_languages=_parse_list(cells["test_set_input_languages"]),
        output_language_mode=cells["test_set_output_language_mode"] or "source",
        output_languages=_parse_list(cells["test_set_output_languages"]),
        input_properties=_parse_list(cells["test_set_input_properties"]),
    )


def _parse_dates(cells: Mapping[str, str]) -> EntityDateScope | None:
    created_from = cells["created_from"] or None
    created_to = cells["created_to"] or None
    if created_from is None and created_to is None:
        return None
    return EntityDateScope(created_from=created_from, created_to=created_to)


def _parse_budget(cells: Mapping[str, str]) -> LlmBudget | None:
    if not any(cells[column] for column in _BUDGET_COLUMNS):
        return None
    return LlmBudget(
        max_cost=_required_float(cells["ai_max_cost"], "ai_max_cost"),
        max_requests=_required_int(cells["ai_max_requests"], "ai_max_requests"),
        price=LlmPrice(
            model=cells["ai_price_model"],
            input_per_mtok=_required_float(cells["ai_input_per_mtok"], "ai_input_per_mtok"),
            output_per_mtok=_required_float(cells["ai_output_per_mtok"], "ai_output_per_mtok"),
        ),
    )


def _parse_script_llm(cells: Mapping[str, str]) -> ScriptLlmConfig | None:
    if not any(cells[column] for column in _SCRIPT_LLM_COLUMNS):
        return None
    provider = cells["script_llm_provider"] or SCRIPT_LLM_PROVIDERS[0]
    if provider not in SCRIPT_LLM_PROVIDERS:
        allowed = ", ".join(SCRIPT_LLM_PROVIDERS)
        raise ValueError(f"script_llm_provider must be one of {allowed}")
    return ScriptLlmConfig(
        provider=provider,
        model=cells["script_llm_model"],
        base_url=cells["script_llm_base_url"],
    )


def _parse_feedback(raw: str) -> tuple[FeedbackEntry, ...]:
    if not raw:
        return ()
    parsed = json.loads(raw)
    if not isinstance(parsed, list):
        raise ValueError("feedback must be a JSON list")
    return tuple(FeedbackEntry.model_validate(item) for item in parsed)


def parse_tasks_csv(text: str) -> TaskImport:
    """Parse exported task CSV text into importable tasks (pure).

    Every export column is required (no legacy JSON-column fallback). A row
    without a prompt, with an unsupported ``format_version``, an unsafe run id,
    repeating an id already seen, or carrying invalid enum/number/JSON values
    is SKIPPED with a human-readable reason instead of aborting the whole file:
    an operator fixing a spreadsheet should not lose the good rows. A
    byte-order mark (Excel) is tolerated.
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
        cells = {column: _cell(values.get(column)) for column in REQUIRED_COLUMNS}
        version = cells["format_version"]
        if version != EXPORT_FORMAT_VERSION:
            skipped.append(f"line {line}: unsupported format_version {version!r} (expected {EXPORT_FORMAT_VERSION!r})")
            continue
        prompt = cells["prompt"]
        if not prompt:
            skipped.append(f"line {line}: no prompt")
            continue
        try:
            run_id = validate_run_name(cells["task_name"])
        except ValueError as exc:
            skipped.append(f"line {line}: {exc}")
            continue
        if run_id in seen:
            skipped.append(f"line {line}: duplicate run id {run_id!r}")
            continue
        try:
            task_scope = _parse_scope(cells)
            validation_config = _parse_test_set(cells)
            entity_dates = _parse_dates(cells)
            llm_budget = _parse_budget(cells)
            script_llm = _parse_script_llm(cells)
            feedback = _parse_feedback(cells["feedback"])
        except Exception as exc:  # noqa: BLE001 — one bad row must not abort the import
            skipped.append(f"line {line}: invalid task definition: {exc}")
            continue
        seen.add(run_id)
        validated = cells["validated_prompt"] or None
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
                script_llm=script_llm,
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
