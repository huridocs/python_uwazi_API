"""Assemble one run's flight-recorder bundle for debugging and bug reports.

The collector reads only persisted, local artifacts — no Uwazi request and no
LLM call. The same function backs the review UI's debug modal and the
``uwazi-admin-agent debug-bundle`` CLI command, so an operator and a coding
agent see the exact same document.
"""

from __future__ import annotations

import platform
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TypeVar

from uwazi_admin_agent.adapters.audit_log_adapter import JsonlAuditLog
from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_suggestion_store import SqliteSuggestionStore
from uwazi_admin_agent.adapters.validation_store import ValidationStore
from uwazi_admin_agent.domain.drift import DriftBaselineRow, DriftStateRow
from uwazi_admin_agent.domain.instance_paths import InstancePaths
from uwazi_admin_agent.domain.run_debug_bundle import build_run_debug_bundle, render_run_debug_bundle
from uwazi_admin_agent.domain.run_name import validate_run_name
from uwazi_admin_agent.domain.suggestion import PredictionPass, Suggestion, SuggestionFilter
from uwazi_admin_agent.domain.validation import ValidationScore, ValidationSet

from .wiring import _paths

T = TypeVar("T")


def _application_version() -> str:
    """The installed distribution version, or ``unknown`` in an unstamped checkout."""
    try:
        return version("uwazi-API")
    except PackageNotFoundError:
        return "unknown"


def _optional(errors: dict[str, str], label: str, load: Callable[[], T], default: T) -> T:
    """Load one optional artifact; keep the rest of the bundle if it is unreadable."""
    try:
        return load()
    except Exception as exc:  # noqa: BLE001 — a corrupt artifact is diagnostics, not a crash
        errors[label] = f"{type(exc).__name__}: {exc}"
        return default


def _read_optional_text(path: Path, label: str, errors: dict[str, str]) -> str | None:
    if not path.is_file():
        return None
    return _optional(errors, label, lambda: path.read_text(encoding="utf-8"), None)


def _count_files(root: Path) -> int:
    if not root.is_dir():
        return 0
    try:
        return sum(1 for path in root.rglob("*") if path.is_file())
    except OSError:
        return 0


def _direct_files(run_dir: Path) -> list[str]:
    try:
        return sorted(path.name for path in run_dir.iterdir() if path.is_file())
    except OSError:
        return []


def get_run_debug_bundle(url: str, run_id: str, *, paths: InstancePaths | None = None) -> str:
    """Return one run's complete diagnostic bundle as pretty JSON text.

    Raises :class:`FileNotFoundError` when the run has no manifest. Corrupt or
    missing optional artifacts are recorded under ``artifact_errors`` instead
    of hiding the rest of the bundle.
    """
    run_id = validate_run_name(run_id)
    target = paths or _paths(url)
    run_dir = target.runs_path / run_id
    manifest = FilesystemBackupStore(target.runs_path).load_manifest(run_id)

    errors: dict[str, str] = {}
    script_path = run_dir / "script.py"
    script_exists = script_path.is_file()
    if script_exists:
        script = _optional(errors, "script", lambda: script_path.read_text(encoding="utf-8"), manifest.script)
    else:
        script = manifest.script

    worker_log = _read_optional_text(run_dir / "worker.log", "worker_log", errors)
    prompt_snapshot = _read_optional_text(run_dir / f"{run_id}.yaml", "prompt_snapshot", errors)
    audit_log = _optional(errors, "audit_log", lambda: JsonlAuditLog(target.runs_path).load(run_id), [])

    validation_store = ValidationStore(run_dir)
    validation_set: ValidationSet | None = _optional(errors, "validation.test_set", validation_store.load_set, None)
    validation_score: ValidationScore | None = _optional(errors, "validation.score", validation_store.load_score, None)

    pass_row: PredictionPass | None = None
    suggestion_counts: Mapping[str, int] = {}
    suggestion_rows: list[Suggestion] = []
    suggestion_total = 0
    drift_state: DriftStateRow | None = None
    drift_baseline: list[DriftBaselineRow] = []
    store: SqliteSuggestionStore | None = None
    try:
        store = SqliteSuggestionStore(target.suggestions_db)
        pass_row = _optional(errors, "prediction_pass", lambda: store.get_pass(run_id), None)
        suggestion_counts = _optional(errors, "suggestion_counts", lambda: store.counts(run_id), {})
        _, suggestion_total = _optional(
            errors,
            "suggestions",
            lambda: store.query(run_id, SuggestionFilter(limit=1, offset=0)),
            ([], 0),
        )
        if suggestion_total:
            suggestion_rows, _ = _optional(
                errors,
                "suggestions",
                lambda: store.query(run_id, SuggestionFilter(limit=suggestion_total, offset=0)),
                ([], suggestion_total),
            )
        drift_state = _optional(errors, "drift.state", lambda: store.drift_state(run_id), None)
        drift_baseline = _optional(errors, "drift.baseline", lambda: store.drift_baseline(run_id), [])
    except Exception as exc:  # noqa: BLE001 — keep manifest/script/logs available when the DB is broken
        errors["suggestion_store"] = f"{type(exc).__name__}: {exc}"
    finally:
        if store is not None:
            store.close()

    payload: dict[str, Any] = build_run_debug_bundle(
        generated_at=datetime.now(timezone.utc),
        instance_url=url,
        run_id=run_id,
        manifest=manifest,
        script=script,
        script_exists=script_exists,
        audit_log=audit_log,
        worker_log=worker_log,
        prompt_snapshot=prompt_snapshot,
        prediction_pass=pass_row,
        suggestion_counts=suggestion_counts,
        suggestions=suggestion_rows,
        suggestions_total=suggestion_total,
        drift_state=drift_state,
        drift_baseline=drift_baseline,
        validation_set=validation_set,
        validation_score=validation_score,
        run_files=_direct_files(run_dir),
        snapshot_count=_count_files(run_dir / "snapshots"),
        captured_file_count=_count_files(run_dir / "files"),
        artifact_errors=errors,
        application_version=_application_version(),
        python_version=platform.python_version(),
    )
    return render_run_debug_bundle(payload)


__all__ = ["get_run_debug_bundle"]
