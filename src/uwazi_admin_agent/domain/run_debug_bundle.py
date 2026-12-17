"""The per-run diagnostic bundle used to hand a failure to an engineer or an AI.

The bundle is a JSON snapshot assembled from the run's persisted artifacts:
the manifest (prompt, script, settings, touch-set, errors), the emitted
script, the audit trail, the worker log, the prediction pass, review rows,
validation data, drift data and an inventory of the remaining files.

It is deliberately built on demand from those artifacts, not stored as a
second source of truth: copying it into a file must never overwrite or stale
the live run data. Binary backups (snapshots and captured file bytes) are
counted, never embedded — they are not copy-pasteable and would bury the
failure details.

Pure: the service collects the inputs and this module shapes and renders
them. No I/O, no network, no framework imports.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from uwazi_admin_agent.domain.audit_record import AuditRecord
from uwazi_admin_agent.domain.drift import DriftBaselineRow, DriftStateRow
from uwazi_admin_agent.domain.manifest import MigrationManifest
from uwazi_admin_agent.domain.suggestion import PredictionPass, Suggestion
from uwazi_admin_agent.domain.validation import ValidationScore, ValidationSet

DEBUG_BUNDLE_SCHEMA = "uwazi-admin-agent.run-debug-bundle"
DEBUG_BUNDLE_VERSION = 1

_OMITTED = (
    "snapshots/*.json contents (revert backups; counted under artifacts.snapshot_count)",
    "files/** contents (captured binary file bytes; counted under artifacts.captured_file_count)",
)

# Repetition budgets. Below each threshold the section is emitted verbatim;
# above it, repeated rows/patterns collapse into counts plus a few samples so
# an 80k-row run stays readable for an operator or an AI debugger.
_SUGGESTION_COLLAPSE_THRESHOLD = 50
_AUDIT_COLLAPSE_THRESHOLD = 100
_DRIFT_COLLAPSE_THRESHOLD = 50
_SAMPLE_ROWS = 5
_MAX_GROUP_SUMMARIES = 40
_WORKER_LOG_LINE_THRESHOLD = 200
_WORKER_LOG_KEEP_PER_PATTERN = 3
_WORKER_LOG_MAX_LINES = 400
_WORKER_LOG_SUMMARY_PATTERNS = 50

_SUGGESTION_SIGNATURE_FIELDS = (
    "op",
    "skip_reason",
    "template_name",
    "property_name",
    "language",
    "status",
    "match",
    "is_validation",
)
_AUDIT_SIGNATURE_FIELDS = ("step", "op_kind", "outcome")

_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_WHITESPACE_RE = re.compile(r"\s+")


def format_duration(seconds: float | None) -> str | None:
    """Render a wall-clock duration for an operator (pure).

    Short tasks read in seconds, minutes are added for minute-scale waits, and
    hours lead once the task took an hour or more. ``None`` means the duration
    was never recorded (e.g. a task created before measurement existed).
    """
    if seconds is None:
        return None
    total = max(0.0, float(seconds))
    if total < 60:
        return f"{total:.1f}s" if total < 10 else f"{total:.0f}s"
    whole = int(round(total))
    hours, remainder = divmod(whole, 3600)
    minutes, secs = divmod(remainder, 60)
    parts: list[str] = []
    if hours:
        parts.append(f"{hours}h")
        if minutes:
            parts.append(f"{minutes}m")
        if secs:
            parts.append(f"{secs}s")
        return " ".join(parts)
    parts.append(f"{minutes}m")
    if secs:
        parts.append(f"{secs}s")
    return " ".join(parts)


def _dump(model: Any | None) -> Any | None:
    """A Pydantic model as JSON-compatible data, or None when absent."""
    if model is None:
        return None
    return model.model_dump(mode="json")


def _dump_rows(models: Sequence[Any]) -> list[dict[str, Any]]:
    """Dump a sequence of models as a list of JSON-compatible row mappings."""
    rows: list[dict[str, Any]] = []
    for model in models:
        dumped = _dump(model)
        if isinstance(dumped, dict):
            rows.append(dumped)
    return rows


def _collapse_rows(
    rows: Sequence[dict[str, Any]],
    *,
    signature_fields: Sequence[str],
    threshold: int,
    keep_per_group: int = _SAMPLE_ROWS,
    max_groups: int = _MAX_GROUP_SUMMARIES,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Collapse a large repeating row list into per-signature aggregates.

    Rows whose signature fields all match form one group. Each group keeps at
    most ``keep_per_group`` representative rows (in original order) and counts
    every row, so aggregate volume is preserved without emitting the rows.
    Small lists are returned verbatim with no metadata.
    """
    if len(rows) <= threshold:
        return list(rows), None
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for index, row in enumerate(rows):
        signature = tuple(row.get(field) for field in signature_fields)
        group = groups.get(signature)
        if group is None:
            group = {
                "signature": {field: row.get(field) for field in signature_fields},
                "count": 0,
                "first_index": index,
                "sample_indices": [],
                "sample_shared_ids": [],
            }
            groups[signature] = group
        group["count"] += 1
        if len(group["sample_indices"]) < keep_per_group:
            group["sample_indices"].append(index)
        shared_id = row.get("shared_id")
        if (
            isinstance(shared_id, str)
            and shared_id not in group["sample_shared_ids"]
            and len(group["sample_shared_ids"]) < keep_per_group
        ):
            group["sample_shared_ids"].append(shared_id)

    ordered = sorted(groups.values(), key=lambda group: (-group["count"], group["first_index"]))
    selected = ordered[:max_groups]
    kept_indices = sorted(index for group in selected for index in group["sample_indices"])
    kept_rows = [rows[index] for index in kept_indices]

    summaries: list[dict[str, Any]] = []
    for group in selected:
        summary: dict[str, Any] = {"count": group["count"], "signature": group["signature"]}
        if group["sample_shared_ids"]:
            summary["sample_shared_ids"] = group["sample_shared_ids"]
        summaries.append(summary)

    collapsed: dict[str, Any] = {
        "original_rows": len(rows),
        "kept_rows": len(kept_rows),
        "group_count": len(groups),
        "groups": summaries,
    }
    if len(ordered) > max_groups:
        remainder = ordered[max_groups:]
        collapsed["remaining_groups"] = len(remainder)
        collapsed["remaining_rows"] = sum(group["count"] for group in remainder)
    return kept_rows, collapsed


def _collapse_drift_baseline(rows: Sequence[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Collapse a large drift baseline into per-language buckets with ranges."""
    if len(rows) <= _DRIFT_COLLAPSE_THRESHOLD:
        return list(rows), None
    groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for index, row in enumerate(rows):
        language = row.get("language")
        has_title = row.get("title") is not None
        signature = (language, has_title)
        group = groups.get(signature)
        if group is None:
            group = {
                "language": language,
                "has_title": has_title,
                "count": 0,
                "first_index": index,
                "sample_indices": [],
                "sample_shared_ids": [],
                "edit_date_min": None,
                "edit_date_max": None,
                "missing_edit_date": 0,
                "captured_at_min": None,
                "captured_at_max": None,
            }
            groups[signature] = group
        group["count"] += 1
        if len(group["sample_indices"]) < _SAMPLE_ROWS:
            group["sample_indices"].append(index)
        shared_id = row.get("shared_id")
        if (
            isinstance(shared_id, str)
            and shared_id not in group["sample_shared_ids"]
            and len(group["sample_shared_ids"]) < _SAMPLE_ROWS
        ):
            group["sample_shared_ids"].append(shared_id)
        edit_date = row.get("edit_date")
        if isinstance(edit_date, (int, float)):
            if group["edit_date_min"] is None or edit_date < group["edit_date_min"]:
                group["edit_date_min"] = edit_date
            if group["edit_date_max"] is None or edit_date > group["edit_date_max"]:
                group["edit_date_max"] = edit_date
        else:
            group["missing_edit_date"] += 1
        captured_at = row.get("captured_at")
        if isinstance(captured_at, str):
            if group["captured_at_min"] is None or captured_at < group["captured_at_min"]:
                group["captured_at_min"] = captured_at
            if group["captured_at_max"] is None or captured_at > group["captured_at_max"]:
                group["captured_at_max"] = captured_at

    ordered = sorted(groups.values(), key=lambda group: (-group["count"], group["first_index"]))
    selected = ordered[:_MAX_GROUP_SUMMARIES]
    kept_indices = sorted(index for group in selected for index in group["sample_indices"])
    kept_rows = [rows[index] for index in kept_indices]
    summaries = [
        {
            "count": group["count"],
            "language": group["language"],
            "has_title": group["has_title"],
            "edit_date_min": group["edit_date_min"],
            "edit_date_max": group["edit_date_max"],
            "missing_edit_date": group["missing_edit_date"],
            "captured_at_min": group["captured_at_min"],
            "captured_at_max": group["captured_at_max"],
            "sample_shared_ids": group["sample_shared_ids"],
        }
        for group in selected
    ]
    collapsed: dict[str, Any] = {
        "original_rows": len(rows),
        "kept_rows": len(kept_rows),
        "group_count": len(groups),
        "groups": summaries,
    }
    if len(ordered) > _MAX_GROUP_SUMMARIES:
        remainder = ordered[_MAX_GROUP_SUMMARIES:]
        collapsed["remaining_groups"] = len(remainder)
        collapsed["remaining_rows"] = sum(group["count"] for group in remainder)
    return kept_rows, collapsed


def _log_pattern(line: str) -> str:
    """Normalize timestamps and numbers so near-identical log lines group."""
    text = _TIMESTAMP_RE.sub("<ts>", line)
    text = _NUMBER_RE.sub("<n>", text)
    return _WHITESPACE_RE.sub(" ", text).strip()


def _cap_log_lines(lines: list[str], max_lines: int) -> list[str]:
    if len(lines) <= max_lines:
        return lines
    head = max_lines // 2
    tail = max_lines - head - 1
    marker = f"[debug-bundle truncated middle: {len(lines) - head - tail} lines omitted]"
    return lines[:head] + [marker] + lines[-tail:]


def _collapse_worker_log(
    text: str | None,
    *,
    line_threshold: int = _WORKER_LOG_LINE_THRESHOLD,
    keep_per_pattern: int = _WORKER_LOG_KEEP_PER_PATTERN,
    max_lines: int = _WORKER_LOG_MAX_LINES,
) -> str | None:
    """Collapse a repetitive worker log while preserving counts and samples.

    Lines are grouped by a normalized pattern (timestamps and numeric values
    masked). The first ``keep_per_pattern`` occurrences stay in place; later
    repeats are replaced by a trailing aggregate block. If many unique lines
    remain, the middle is truncated so the section stays bounded.
    """
    if text is None:
        return None
    lines = text.splitlines()
    if len(lines) <= line_threshold:
        return text

    patterns = [_log_pattern(line) for line in lines]

    seen: dict[str, int] = {}
    kept_lines: list[str] = []
    summaries: dict[str, dict[str, Any]] = {}
    omitted = 0
    for line, pattern in zip(lines, patterns):
        seen[pattern] = seen.get(pattern, 0) + 1
        if seen[pattern] <= keep_per_pattern:
            kept_lines.append(line)
            continue
        omitted += 1
        summary = summaries.get(pattern)
        if summary is None:
            summaries[pattern] = {"count": 1, "first": line, "last": line}
        else:
            summary["count"] += 1
            summary["last"] = line

    if omitted:
        kept_lines.append("")
        kept_lines.append(
            f"[debug-bundle collapsed worker log: kept {len(kept_lines) - 1} of {len(lines)} lines; "
            f"{omitted} repeated lines omitted across {len(summaries)} patterns]"
        )
        ranked = sorted(summaries.items(), key=lambda item: (-item[1]["count"], item[0]))
        for _pattern, summary in ranked[:_WORKER_LOG_SUMMARY_PATTERNS]:
            kept_lines.append(f"[debug-bundle collapsed x{summary['count']}] {summary['first']}")
        if len(ranked) > _WORKER_LOG_SUMMARY_PATTERNS:
            kept_lines.append(
                f"[debug-bundle collapsed: {len(ranked) - _WORKER_LOG_SUMMARY_PATTERNS} more patterns omitted]"
            )

    kept_lines = _cap_log_lines(kept_lines, max_lines)
    suffix = "\n" if text.endswith("\n") else ""
    return "\n".join(kept_lines) + suffix


def build_run_debug_bundle(
    *,
    generated_at: datetime,
    instance_url: str,
    run_id: str,
    manifest: MigrationManifest,
    script: str,
    script_exists: bool,
    audit_log: Sequence[AuditRecord] = (),
    worker_log: str | None = None,
    prompt_snapshot: str | None = None,
    prediction_pass: PredictionPass | None = None,
    suggestion_counts: Mapping[str, int] | None = None,
    suggestions: Sequence[Suggestion] = (),
    suggestions_total: int | None = None,
    drift_state: DriftStateRow | None = None,
    drift_baseline: Sequence[DriftBaselineRow] = (),
    validation_set: ValidationSet | None = None,
    validation_score: ValidationScore | None = None,
    run_files: Sequence[str] = (),
    snapshot_count: int = 0,
    captured_file_count: int = 0,
    artifact_errors: Mapping[str, str] | None = None,
    application_version: str | None = None,
    python_version: str | None = None,
) -> dict[str, Any]:
    """Assemble the complete, JSON-serializable diagnostic payload for one run."""
    script_bytes = script.encode("utf-8")
    total = len(suggestions) if suggestions_total is None else suggestions_total
    suggestion_rows, suggestions_collapsed = _collapse_rows(
        _dump_rows(suggestions),
        signature_fields=_SUGGESTION_SIGNATURE_FIELDS,
        threshold=_SUGGESTION_COLLAPSE_THRESHOLD,
    )
    audit_rows, audit_collapsed = _collapse_rows(
        _dump_rows(audit_log),
        signature_fields=_AUDIT_SIGNATURE_FIELDS,
        threshold=_AUDIT_COLLAPSE_THRESHOLD,
        keep_per_group=3,
    )
    drift_baseline_rows, drift_collapsed = _collapse_drift_baseline(_dump_rows(drift_baseline))
    suggestions_section: dict[str, Any] = {
        "total": total,
        "rows": suggestion_rows,
    }
    if suggestions_collapsed is not None:
        suggestions_section["collapsed"] = suggestions_collapsed
    drift_section: dict[str, Any] = {
        "state": _dump(drift_state),
        "baseline": drift_baseline_rows,
    }
    if drift_collapsed is not None:
        drift_section["collapsed"] = drift_collapsed
    payload: dict[str, Any] = {
        "bundle": {
            "schema": DEBUG_BUNDLE_SCHEMA,
            "schema_version": DEBUG_BUNDLE_VERSION,
            "generated_at": generated_at.astimezone(timezone.utc).isoformat(),
            "run_id": run_id,
            "instance_url": instance_url,
            "application_version": application_version or "unknown",
            "python_version": python_version or "unknown",
        },
        "manifest": manifest.model_dump(mode="json"),
        "script": {
            "path": "script.py",
            "exists_on_disk": script_exists,
            "sha256": hashlib.sha256(script_bytes).hexdigest(),
            "source": script,
        },
        "audit_log": audit_rows,
        "worker_log": _collapse_worker_log(worker_log),
        "prompt_snapshot": prompt_snapshot,
        "prediction_pass": _dump(prediction_pass),
        "suggestion_counts": dict(suggestion_counts or {}),
        "suggestions": suggestions_section,
        "drift": drift_section,
        "validation": {
            "test_set": _dump(validation_set),
            "score": _dump(validation_score),
        },
        "task_creation": {
            "duration_seconds": manifest.creation_duration_seconds,
            "duration_readable": format_duration(manifest.creation_duration_seconds),
        },
        "artifacts": {
            "run_files": list(run_files),
            "snapshot_count": snapshot_count,
            "captured_file_count": captured_file_count,
            "omitted": list(_OMITTED),
        },
        "artifact_errors": dict(artifact_errors or {}),
    }
    if audit_collapsed is not None:
        payload["audit_log_collapsed"] = audit_collapsed
    return payload


def render_run_debug_bundle(payload: Mapping[str, Any]) -> str:
    """Render a bundle payload as the pretty JSON shown in the UI/CLI."""
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


__all__ = [
    "DEBUG_BUNDLE_SCHEMA",
    "DEBUG_BUNDLE_VERSION",
    "build_run_debug_bundle",
    "format_duration",
    "render_run_debug_bundle",
]
