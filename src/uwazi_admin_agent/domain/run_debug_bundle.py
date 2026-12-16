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


def _dump(model: Any | None) -> Any | None:
    """A Pydantic model as JSON-compatible data, or None when absent."""
    if model is None:
        return None
    return model.model_dump(mode="json")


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
    return {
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
        "audit_log": [_dump(record) for record in audit_log],
        "worker_log": worker_log,
        "prompt_snapshot": prompt_snapshot,
        "prediction_pass": _dump(prediction_pass),
        "suggestion_counts": dict(suggestion_counts or {}),
        "suggestions": {
            "total": total,
            "rows": [_dump(suggestion) for suggestion in suggestions],
        },
        "drift": {
            "state": _dump(drift_state),
            "baseline": [_dump(row) for row in drift_baseline],
        },
        "validation": {
            "test_set": _dump(validation_set),
            "score": _dump(validation_score),
        },
        "artifacts": {
            "run_files": list(run_files),
            "snapshot_count": snapshot_count,
            "captured_file_count": captured_file_count,
            "omitted": list(_OMITTED),
        },
        "artifact_errors": dict(artifact_errors or {}),
    }


def render_run_debug_bundle(payload: Mapping[str, Any]) -> str:
    """Render a bundle payload as the pretty JSON shown in the UI/CLI."""
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


__all__ = [
    "DEBUG_BUNDLE_SCHEMA",
    "DEBUG_BUNDLE_VERSION",
    "build_run_debug_bundle",
    "render_run_debug_bundle",
]
