"""Task export: portable task definitions as flat CSV (pure).

The file carries only what is needed to recreate a task from the wizard:
identity, prompts, entity scope (including the harness source/language
preconditions), test-set recipe, entity-date window, AI allowance, the custom
script-LLM provider choice (provider/model/base URL; the API key never leaves
the instance), and review feedback. Runtime state (status, counters, execution
dates, errors, script) is deliberately excluded.

Every wizard-owned setting is its own column with a plain value: dates as ISO
days, numbers as numbers, enums as words, and lists separated by ``; `` (with
``\\;`` / ``\\\\`` escaping). The only JSON column is ``feedback``, which is
multi-valued per task and kept last.

Pure: no I/O, no NiceGUI. The run service reads the manifests and passes the
rows in; the web driver only offers the bytes to the browser.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import Iterable
from typing import Any

from .manifest import MigrationManifest
from .prompt_feedback import FeedbackEntry, portable_feedback
from .task_scope import TaskScopeConfig
from .validation import ValidationConfig

EXPORT_FORMAT_VERSION = "1"
LIST_SEPARATOR = "; "

# Identity/configuration first, then the long free-text prompts/selectors and
# finally the multi-valued feedback JSON.
EXPORT_COLUMNS: tuple[str, ...] = (
    "format_version",
    "task_name",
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
    "created_from",
    "created_to",
    "ai_max_cost",
    "ai_max_requests",
    "ai_price_model",
    "ai_input_per_mtok",
    "ai_output_per_mtok",
    "script_llm_provider",
    "script_llm_model",
    "script_llm_base_url",
    "scope_filter",
    "scope_selector_explanation",
    "scope_selector_code",
    "test_set_selector_explanation",
    "test_set_selector_code",
    "prompt",
    "validated_prompt",
    "feedback",
)


def _text(value: Any) -> str:
    """One plain scalar as stripped display text (``None`` -> empty)."""
    if value is None:
        return ""
    return str(value).strip()


def _number(value: Any) -> str:
    """A numeric cell without JSON wrapping (``None`` -> empty)."""
    return "" if value is None else str(value)


def _join_list(values: Iterable[Any] | None) -> str:
    """Encode a list in one readable cell: ``a; b`` with ``\\;``/``\\\\`` escapes."""
    if not values:
        return ""
    escaped = []
    for value in values:
        text = str(value).replace("\\", "\\\\").replace(";", "\\;")
        escaped.append(text)
    return LIST_SEPARATOR.join(escaped)


def _feedback_cell(entries: Iterable[FeedbackEntry] | None) -> str:
    """Multi-valued feedback as JSON in the last, optional column."""
    items = [portable_feedback(entry).model_dump(mode="json") for entry in (entries or ())]
    if not items:
        return ""
    return json.dumps(items, ensure_ascii=False)


def task_definition_row(
    manifest: MigrationManifest,
    feedback: Iterable[FeedbackEntry] | None = None,
) -> dict[str, str]:
    """Flatten one manifest (+ its feedback entries) into flat CSV cells (pure)."""
    row = {column: "" for column in EXPORT_COLUMNS}
    row["format_version"] = EXPORT_FORMAT_VERSION
    row["task_name"] = _text(manifest.run_id)
    row["prompt"] = _text(manifest.prompt)

    validated = _text(manifest.validated_prompt)
    # An identical copy adds noise: generation falls back to the prompt anyway.
    if validated and validated != row["prompt"]:
        row["validated_prompt"] = validated

    scope = TaskScopeConfig.model_validate(manifest.task_scope) if manifest.task_scope else None
    if scope is not None:
        row.update(
            {
                "scope_mode": scope.mode,
                "scope_templates": _join_list(scope.template_names),
                "scope_target_property": _text(scope.target_property),
                "scope_property_type": _text(scope.property_type),
                "scope_language": _text(scope.language),
                "scope_sources": _join_list(scope.sources),
                "scope_input_language_mode": _text(scope.input_language_mode),
                "scope_input_languages": _join_list(scope.input_languages),
                "scope_output_language_mode": _text(scope.output_language_mode),
                "scope_output_languages": _join_list(scope.output_languages),
                "scope_input_properties": _join_list(scope.input_properties),
                "scope_filter": _text(scope.scope_filter),
                # Usually the same wording as scope_filter; kept explicit when a
                # manifest records a different explanation.
                "scope_selector_explanation": _text(scope.selector_explanation),
                "scope_selector_code": scope.selector_code,
            }
        )

    test_set = ValidationConfig.model_validate(manifest.validation_config) if manifest.validation_config else None
    if test_set is not None:
        row.update(
            {
                "test_set_mode": test_set.mode,
                "test_set_property": _text(test_set.property_name),
                "test_set_property_type": _text(test_set.property_type),
                "test_set_templates": _join_list(test_set.template_names),
                "test_set_sample_size": str(test_set.sample_size),
                "test_set_language": _text(test_set.language),
                "test_set_sources": _join_list(test_set.sources),
                "test_set_input_language_mode": _text(test_set.input_language_mode),
                "test_set_input_languages": _join_list(test_set.input_languages),
                "test_set_output_language_mode": _text(test_set.output_language_mode),
                "test_set_output_languages": _join_list(test_set.output_languages),
                "test_set_input_properties": _join_list(test_set.input_properties),
                "test_set_shared_ids": _join_list(test_set.shared_ids),
                "test_set_selector_explanation": _text(test_set.selector_explanation),
                "test_set_selector_code": test_set.selector_code,
            }
        )

    dates = manifest.entity_dates
    if dates is not None:
        row["created_from"] = _text(dates.created_from)
        row["created_to"] = _text(dates.created_to)

    budget = manifest.llm_budget
    if budget is not None:
        row.update(
            {
                "ai_max_cost": _number(budget.max_cost),
                "ai_max_requests": _number(budget.max_requests),
                "ai_price_model": _text(budget.price.model),
                "ai_input_per_mtok": _number(budget.price.input_per_mtok),
                "ai_output_per_mtok": _number(budget.price.output_per_mtok),
            }
        )

    script_llm = manifest.script_llm
    if script_llm is not None:
        row.update(
            {
                "script_llm_provider": _text(script_llm.provider),
                "script_llm_model": _text(script_llm.model),
                "script_llm_base_url": _text(script_llm.base_url),
            }
        )

    row["feedback"] = _feedback_cell(feedback)
    return row


def tasks_csv(rows: Iterable[dict[str, Any]]) -> str:
    """Render flat task-row dicts as CSV text (pure).

    ``rows`` entries use the flat export column names (see
    :func:`task_definition_row`). A missing key becomes an empty cell, so an
    absent optional setting does not shift the columns. ``QUOTE_MINIMAL``
    quotes only text that actually contains a delimiter, quote, or newline.
    """
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer,
        fieldnames=list(EXPORT_COLUMNS),
        extrasaction="ignore",
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="\n",
    )
    writer.writeheader()
    for row in rows:
        writer.writerow({column: "" if row.get(column) is None else str(row.get(column)) for column in EXPORT_COLUMNS})
    return buffer.getvalue()


__all__ = [
    "EXPORT_COLUMNS",
    "EXPORT_FORMAT_VERSION",
    "LIST_SEPARATOR",
    "task_definition_row",
    "tasks_csv",
]
