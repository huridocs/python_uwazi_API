"""Task export: portable task definitions as CSV (pure).

The file carries only what is needed to recreate a task from the wizard:
identity, prompts, entity scope, test-set recipe, entity-date window, AI
allowance, and review feedback. Runtime state (status, counters, execution
dates, errors) is deliberately excluded, and the custom script-LLM provider
(``script_llm``) is excluded too — its key never leaves the instance.

Pure: no I/O, no NiceGUI. The run service reads the manifests and passes the
rows in; the web driver only offers the bytes to the browser.
"""

from __future__ import annotations

import csv
import io
import json
from typing import Any, Iterable

# Identity and prompts first, then the wizard-owned task definition, then the
# review feedback collected for the task.
EXPORT_COLUMNS: tuple[str, ...] = (
    "run_id",
    "prompt",
    "validated_prompt",
    "task_scope",
    "validation_config",
    "entity_dates",
    "llm_budget",
    "feedback",
)


def _cell(value: Any) -> str:
    """One CSV cell as text (``None`` -> empty, models/lists -> JSON)."""
    if value is None:
        return ""
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        value = dump(mode="json")
    if hasattr(value, "isoformat"):
        return str(value.isoformat())
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return str(value)


def tasks_csv(rows: Iterable[dict[str, Any]]) -> str:
    """Render task-definition rows as CSV text (pure).

    ``rows`` entries use the export column names. A missing key becomes an
    empty cell, so an absent optional setting does not shift the columns.
    ``QUOTE_ALL`` keeps a multi-line prompt or JSON document inside one cell
    for every spreadsheet importer.
    """
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(EXPORT_COLUMNS), extrasaction="ignore", quoting=csv.QUOTE_ALL)
    writer.writeheader()
    for row in rows:
        writer.writerow({column: _cell(row.get(column)) for column in EXPORT_COLUMNS})
    return buffer.getvalue()


__all__ = ["EXPORT_COLUMNS", "tasks_csv"]
