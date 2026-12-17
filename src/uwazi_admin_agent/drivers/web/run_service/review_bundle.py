"""Export and import review bundles (one run's review table, no backups).

A review bundle is the portable side of a task review page: manifest, script,
prompt, review rows/pass, validation, drift, audit and prompt feedback/thread.
Entity snapshots and captured file bytes are deliberately EXCLUDED: the
receiving admin agent can review and execute pending rows against the SAME
Uwazi instance, but cannot revert writes that happened before the import.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

import yaml

from uwazi_admin_agent.adapters.audit_log_adapter import JsonlAuditLog
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.adapters.sqlite_suggestion_store import SqliteSuggestionStore
from uwazi_admin_agent.adapters.validation_store import ValidationStore
from uwazi_admin_agent.domain.instance import same_instance
from uwazi_admin_agent.domain.instance_paths import InstancePaths
from uwazi_admin_agent.domain.manifest import MigrationManifest
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    PromptThread,
    PromptVersion,
    reconstruct_chat,
)
from uwazi_admin_agent.domain.review_bundle import ReviewBundle, parse_review_bundle, review_bundle_json
from uwazi_admin_agent.domain.review_pack import (
    ReviewPackMessage,
    ReviewPackThread,
    ReviewPackVersion,
)
from uwazi_admin_agent.domain.run_name import free_copy_name, validate_run_name
from uwazi_admin_agent.domain.suggestion import Suggestion
from uwazi_admin_agent.drivers.runtime import build_backup_store
from uwazi_admin_agent.drivers.web import operation_gate
from uwazi_admin_agent.ports.audit_log_port import AuditLogPort
from uwazi_admin_agent.ports.backup_store_port import BackupStorePort

from .wiring import _paths, build_suggestion_store


@dataclass(frozen=True)
class ReviewBundleExport:
    """The portable review-bundle JSON for one run."""

    run_id: str
    content: str


def _resolve(
    url: str,
    paths: InstancePaths | None,
    backup_store: BackupStorePort | None,
    suggestion_store: SqliteSuggestionStore | None,
    feedback_store: SqliteFeedbackStore | None,
) -> tuple[InstancePaths, BackupStorePort, SqliteSuggestionStore, SqliteFeedbackStore]:
    target = paths or _paths(url)
    backup = backup_store or build_backup_store(url)
    suggestions = suggestion_store or build_suggestion_store(url)
    feedback = feedback_store or SqliteFeedbackStore(target.feedback_db)
    return target, backup, suggestions, feedback


def _thread_pack(feedback: SqliteFeedbackStore, manifest: MigrationManifest, run_id: str) -> ReviewPackThread | None:
    """Build the portable prompt conversation for one run."""
    linked = feedback.get_thread(manifest.prompt_thread_id) if manifest.prompt_thread_id else None
    if linked is None:
        linked = next((thread for thread in feedback.list_threads() if thread.run_id == run_id), None)
    if linked is not None:
        messages = feedback.list_messages(linked.id)
        versions = feedback.list_versions(linked.id)
        return ReviewPackThread(
            original_prompt=linked.original_prompt,
            baseline_prompt=linked.baseline_prompt,
            created_by=linked.created_by,
            created_at=linked.created_at,
            updated_at=linked.updated_at,
            messages=[ReviewPackMessage.from_chat_message(message) for message in messages],
            versions=[
                ReviewPackVersion(
                    version_no=version.version_no,
                    validated_prompt=version.validated_prompt,
                    message_count=version.message_count,
                    created_by=version.created_by,
                    created_at=version.created_at,
                )
                for version in versions
            ],
        )
    if not manifest.prompt and not manifest.validated_prompt:
        return None
    baseline, history = reconstruct_chat(manifest.prompt or "", manifest.validated_prompt or "")
    return ReviewPackThread(
        original_prompt=manifest.prompt or "",
        baseline_prompt=baseline,
        created_by=manifest.created_by or "",
        created_at=manifest.created_at,
        updated_at=manifest.created_at,
        messages=[ReviewPackMessage.from_chat_message(message) for message in history],
        versions=[],
    )


def export_review_bundle(
    url: str,
    run_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    suggestion_store: SqliteSuggestionStore | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
    audit_log: AuditLogPort | None = None,
) -> ReviewBundleExport:
    """Serialize one run's review result (no entity snapshots/file bytes)."""
    run_id = validate_run_name(run_id)
    target, backup, suggestions, feedback = _resolve(url, paths, backup_store, suggestion_store, feedback_store)
    manifest = backup.load_manifest(run_id)
    run_path = target.runs_path / run_id
    script_path = run_path / "script.py"
    script = script_path.read_text(encoding="utf-8") if script_path.is_file() else manifest.script
    run_prompt = run_path / f"{run_id}.yaml"
    shared_prompt = target.prompts_path / f"{run_id}.yaml"
    prompt_yaml = ""
    if run_prompt.is_file():
        prompt_yaml = run_prompt.read_text(encoding="utf-8")
    elif shared_prompt.is_file():
        prompt_yaml = shared_prompt.read_text(encoding="utf-8")
    validation_store = ValidationStore(run_path)
    audit = audit_log or JsonlAuditLog(target.runs_path)
    feedback_entries = [
        entry.model_copy(
            update={
                "id": None,
                "prompt_thread_id": None,
                "prompt_turn_id": None,
                "prompt_version_id": None,
            }
        )
        for entry in feedback.list_feedback(run_id)
    ]
    bundle = ReviewBundle(
        exported_at=datetime.now(timezone.utc),
        source_instance=target.url,
        run_id=run_id,
        manifest=manifest.model_copy(update={"snapshot_dir": None}),
        script=script,
        prompt_yaml=prompt_yaml,
        validation_set=validation_store.load_set(),
        validation_score=validation_store.load_score(),
        audit=audit.load(run_id),
        prediction_pass=suggestions.get_pass(run_id),
        suggestions=suggestions.list_suggestions(run_id),
        drift_baseline=suggestions.drift_baseline(run_id),
        drift_state=suggestions.drift_state(run_id),
        prompt_thread=_thread_pack(feedback, manifest, run_id),
        feedback=feedback_entries,
    )
    return ReviewBundleExport(run_id=run_id, content=review_bundle_json(bundle))


def _identity(row: Suggestion) -> tuple[str, str, str, str, str]:
    return (
        row.shared_id,
        str(row.op),
        row.language or "",
        row.property_name or "",
        row.detail_key or "",
    )


def _import_thread(
    feedback: SqliteFeedbackStore,
    source: ReviewPackThread | None,
    run_id: str,
    created_by: str,
    manifest: MigrationManifest,
) -> tuple[str, int] | None:
    """Create a fresh local prompt thread from the portable one; return ids."""
    if source is None:
        return None
    thread = PromptThread(
        id=uuid4().hex,
        run_id=run_id,
        original_prompt=source.original_prompt,
        baseline_prompt=source.baseline_prompt,
        created_by=source.created_by or created_by,
        created_at=source.created_at,
        updated_at=source.updated_at,
    )
    messages: list[ChatMessage] = []
    for packed in source.messages:
        message = packed.to_chat_message().model_copy(update={"id": None})
        messages.append(message)
    versions = [
        PromptVersion(
            thread_id=thread.id,
            run_id=run_id,
            version_no=version.version_no,
            validated_prompt=version.validated_prompt,
            message_count=version.message_count,
            created_by=version.created_by,
            created_at=version.created_at,
        )
        for version in source.versions
    ]
    if not versions:
        versions.append(
            PromptVersion(
                thread_id=thread.id,
                run_id=run_id,
                version_no=1,
                validated_prompt=manifest.validated_prompt or manifest.prompt,
                message_count=len(messages),
                created_by=source.created_by or created_by,
                created_at=source.created_at,
            )
        )
    _messages, persisted_versions = feedback.save_thread_history(thread, messages, versions)
    return thread.id, int(persisted_versions[-1].id or 0)


def _write_prompt_files(target: InstancePaths, new_id: str, prompt_yaml: str, manifest: MigrationManifest) -> None:
    text = prompt_yaml or yaml.safe_dump({"prompt": manifest.prompt})
    target.prompts_path.mkdir(parents=True, exist_ok=True)
    (target.prompts_path / f"{new_id}.yaml").write_text(text, encoding="utf-8")
    (target.runs_path / new_id / f"{new_id}.yaml").write_text(text, encoding="utf-8")


def import_review_bundle(
    url: str,
    raw: str,
    created_by: str = "",
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    suggestion_store: SqliteSuggestionStore | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
    audit_log: AuditLogPort | None = None,
) -> str:
    """Import a review bundle into the agent's instance tree; return the run id.

    The source and target URLs must normalize to the same Uwazi instance. No
    entity snapshots or file bytes are imported; any name collision imports
    under a fresh copy name. The restored run is immediately reviewable and its
    pending rows are executable.
    """
    bundle = parse_review_bundle(raw)
    if not bundle.source_instance or not same_instance(bundle.source_instance, url):
        raise ValueError(
            f"This review bundle belongs to {bundle.source_instance or '(unknown instance)'}, "
            f"not {url}. Import it into an admin agent pointing at the same Uwazi instance."
        )
    target, backup, suggestions, feedback = _resolve(url, paths, backup_store, suggestion_store, feedback_store)
    taken = list(backup.list_runs())
    taken.extend(claim.run_id for claim in operation_gate.run_claims(url))
    new_id = bundle.run_id if bundle.run_id not in taken else free_copy_name(bundle.run_id, taken)
    new_id = validate_run_name(new_id)
    source_manifest = bundle.manifest
    manifest = source_manifest.model_copy(
        update={
            "run_id": new_id,
            "snapshot_dir": str(target.runs_path / new_id),
            "script": bundle.script or source_manifest.script,
            "prompt_thread_id": source_manifest.prompt_thread_id if bundle.prompt_thread is not None else None,
            "prompt_version_id": source_manifest.prompt_version_id if bundle.prompt_thread is not None else None,
        }
    )
    run_path = target.runs_path / new_id
    audit = audit_log or JsonlAuditLog(target.runs_path)
    created_prompt = target.prompts_path / f"{new_id}.yaml"
    try:
        run_path.mkdir(parents=True, exist_ok=False)
        script = bundle.script or source_manifest.script
        if script:
            (run_path / "script.py").write_text(script, encoding="utf-8")
        _write_prompt_files(target, new_id, bundle.prompt_yaml, manifest)
        backup.save_manifest(new_id, manifest)

        validation_store = ValidationStore(run_path)
        if bundle.validation_set is not None:
            validation_store.save_set(bundle.validation_set.model_copy(update={"run_id": new_id}))
        if bundle.validation_score is not None:
            validation_store.save_score(bundle.validation_score.model_copy(update={"run_id": new_id}))

        if bundle.suggestions:
            suggestions.add_suggestions(
                [suggestion.model_copy(update={"id": None, "run_id": new_id}) for suggestion in bundle.suggestions]
            )
        new_rows = suggestions.list_suggestions(new_id)
        by_identity = {_identity(row): row.id for row in new_rows if row.id is not None}
        suggestion_id_map = {
            int(old.id): int(by_identity[_identity(old)])
            for old in bundle.suggestions
            if old.id is not None and _identity(old) in by_identity
        }
        if bundle.prediction_pass is not None:
            suggestions.save_pass(bundle.prediction_pass.model_copy(update={"run_id": new_id}))
        if bundle.drift_baseline:
            suggestions.replace_drift_baseline(
                new_id,
                [row.model_copy(update={"run_id": new_id}) for row in bundle.drift_baseline],
            )
        if bundle.drift_state is not None:
            state = bundle.drift_state
            suggestions.set_drift_state(
                new_id,
                status=state.status,
                checked_at=state.checked_at or datetime.now(timezone.utc),
                checked_by=state.checked_by or "",
                baseline_max_edit_date=state.baseline_max_edit_date,
                live_count=state.live_count,
                detail=state.detail,
                modified_count=state.modified_count,
                files_count=state.files_count,
                new_count=state.new_count,
                missing_count=state.missing_count,
            )
        if bundle.feedback:
            feedback.import_feedback(bundle.feedback, new_id, suggestion_id_map=suggestion_id_map)
        if bundle.prompt_thread is not None:
            thread_ids = _import_thread(feedback, bundle.prompt_thread, new_id, created_by, manifest)
            if thread_ids is not None:
                manifest.prompt_thread_id, manifest.prompt_version_id = thread_ids
                backup.save_manifest(new_id, manifest)
        for record in bundle.audit:
            audit.append(new_id, record.model_copy(update={"run_id": new_id}))
    except Exception:
        # Best-effort rollback of the local run rows/folder; feedback rows are
        # left as they were (the import is a local, advanced operation).
        suggestions.delete_run(new_id)
        backup.delete_run(new_id)
        created_prompt.unlink(missing_ok=True)
        raise
    return new_id


__all__ = ["ReviewBundleExport", "export_review_bundle", "import_review_bundle"]
