"""Service layer for durable prompt threads, feedback and review-pack reuse.

Every function accepts optional ``paths``/``backup_store``/``feedback_store``
injectables (real objects, temporary roots) so the offline tests exercise the
actual persistence seams without mocks.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    PromptThread,
    PromptThreadSummary,
    PromptVersion,
    reconstruct_chat,
)
from uwazi_admin_agent.domain.prompt_feedback import (
    FeedbackEntry,
    FeedbackStatus,
    feedback_from_correction,
)
from uwazi_admin_agent.domain.prompt_revision import SuggestionCorrection
from uwazi_admin_agent.domain.run_name import free_copy_name, validate_run_name
from uwazi_admin_agent.domain.task_import import ImportedTask
from uwazi_admin_agent.drivers.runtime import build_backup_store
from uwazi_admin_agent.drivers.web import operation_gate
from uwazi_admin_agent.ports.backup_store_port import BackupStorePort

from .imports import create_not_planned_tasks
from .wiring import _paths


@dataclass(frozen=True)
class PromptThreadDetail:
    """One prompt thread with its messages, versions and task existence flag."""

    thread: PromptThread
    messages: list[ChatMessage]
    versions: list[PromptVersion]
    task_exists: bool


def _resolve(
    url: str,
    paths: InstancePaths | None,
    backup_store: BackupStorePort | None,
    feedback_store: SqliteFeedbackStore | None,
) -> tuple[InstancePaths, BackupStorePort, SqliteFeedbackStore]:
    target = paths or _paths(url)
    backup = backup_store or build_backup_store(url)
    feedback = feedback_store or SqliteFeedbackStore(target.feedback_db)
    return target, backup, feedback


def _task_exists(backup: BackupStorePort, thread: PromptThread) -> bool:
    if not thread.run_id:
        return False
    try:
        manifest = backup.load_manifest(thread.run_id)
    except FileNotFoundError:
        return False
    return manifest.prompt_thread_id == thread.id


def ensure_prompt_thread(
    url: str,
    run_id: str,
    user: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> PromptThreadDetail:
    """Return a run's durable prompt thread, lazily backfilling legacy runs."""
    run_id = validate_run_name(run_id)
    _target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    manifest = backup.load_manifest(run_id)
    if manifest.prompt_thread_id:
        thread = feedback.get_thread(manifest.prompt_thread_id)
        if thread is not None:
            return PromptThreadDetail(
                thread=thread,
                messages=feedback.list_messages(thread.id),
                versions=feedback.list_versions(thread.id),
                task_exists=True,
            )
    baseline, history = reconstruct_chat(manifest.prompt or "", manifest.validated_prompt or "")
    now = datetime.now(timezone.utc)
    author = manifest.created_by or user
    thread = PromptThread(
        id=uuid4().hex,
        run_id=run_id,
        original_prompt=manifest.prompt or "",
        baseline_prompt=baseline,
        created_by=author,
        created_at=now,
        updated_at=now,
    )
    messages = feedback.insert_thread(thread, history)
    version = feedback.create_version(
        thread.id,
        run_id,
        manifest.validated_prompt or manifest.prompt or "",
        created_by=author,
        now=now,
    )
    manifest.prompt_thread_id = thread.id
    manifest.prompt_version_id = version.id
    backup.save_manifest(run_id, manifest)
    return PromptThreadDetail(thread=thread, messages=messages, versions=[version], task_exists=True)


def get_prompt_thread(
    url: str,
    thread_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> PromptThreadDetail:
    """Read one prompt thread without writing anything."""
    _target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    thread = feedback.get_thread(thread_id)
    if thread is None:
        raise ValueError("Prompt thread not found")
    return PromptThreadDetail(
        thread=thread,
        messages=feedback.list_messages(thread.id),
        versions=feedback.list_versions(thread.id),
        task_exists=_task_exists(backup, thread),
    )


def list_prompt_threads(
    url: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> list[PromptThreadSummary]:
    """List every stored prompt thread with its task-deleted marker and counts."""
    _target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    summaries: list[PromptThreadSummary] = []
    for thread in feedback.list_threads():
        messages = feedback.list_messages(thread.id)
        versions = feedback.list_versions(thread.id)
        summaries.append(
            PromptThreadSummary(
                id=thread.id,
                original_prompt=thread.original_prompt,
                run_id=thread.run_id,
                task_deleted=not _task_exists(backup, thread),
                created_by=thread.created_by,
                created_at=thread.created_at,
                updated_at=thread.updated_at,
                message_count=len(messages),
                version_count=len(versions),
                latest_version_no=versions[-1].version_no if versions else 0,
            )
        )
    return summaries


def fork_prompt_thread(
    url: str,
    thread_id: str,
    version_id: int,
    user: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> PromptThreadDetail:
    """Create an independent thread from one prompt version's message prefix."""
    source = get_prompt_thread(url, thread_id, paths=paths, backup_store=backup_store, feedback_store=feedback_store)
    version = next((item for item in source.versions if item.id == version_id), None)
    if version is None:
        raise ValueError("Prompt version not found")
    messages = source.messages[: version.message_count] if version.message_count > 0 else list(source.messages)
    cloned = [
        message.model_copy(
            update={
                "id": None,
                "status": ChatPromptStatus.APPLIED if message.role is ChatRole.OPERATOR else message.status,
            }
        )
        for message in messages
    ]
    now = datetime.now(timezone.utc)
    thread = PromptThread(
        id=uuid4().hex,
        run_id=None,
        original_prompt=source.thread.original_prompt,
        baseline_prompt=source.thread.baseline_prompt,
        created_by=user,
        created_at=now,
        updated_at=now,
    )
    new_version = PromptVersion(
        thread_id=thread.id,
        version_no=1,
        run_id=None,
        validated_prompt=version.validated_prompt,
        message_count=len(cloned),
        created_by=user,
        created_at=now,
    )
    target = paths or _paths(url)
    feedback = feedback_store or SqliteFeedbackStore(target.feedback_db)
    persisted_messages, persisted_versions = feedback.save_thread_history(thread, cloned, [new_version])
    return PromptThreadDetail(
        thread=thread,
        messages=persisted_messages,
        versions=persisted_versions,
        task_exists=False,
    )


def copy_prompt_thread_to_new_task(
    url: str,
    thread_id: str,
    user: str,
    *,
    name: str | None = None,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> str:
    """Create a drafted task from a prompt thread's latest applied version."""
    target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    detail = get_prompt_thread(url, thread_id, paths=target, backup_store=backup, feedback_store=feedback)
    if not detail.versions:
        raise ValueError("Prompt thread has no applied version")
    latest = detail.versions[-1]
    taken = list(backup.list_runs())
    taken.extend(claim.run_id for claim in operation_gate.run_claims(url))
    new_name = validate_run_name(name) if name else free_copy_name(detail.thread.run_id or "task", taken)
    create_not_planned_tasks(
        url,
        [(new_name, ImportedTask(new_name, detail.thread.original_prompt, latest.validated_prompt))],
        created_by=user,
        paths=target,
        store=backup,
        feedback_store=feedback,
    )
    messages = detail.messages[: latest.message_count] if latest.message_count > 0 else []
    cloned = [
        message.model_copy(
            update={
                "id": None,
                "status": ChatPromptStatus.APPLIED if message.role is ChatRole.OPERATOR else message.status,
            }
        )
        for message in messages
    ]
    now = datetime.now(timezone.utc)
    thread = PromptThread(
        id=uuid4().hex,
        run_id=new_name,
        original_prompt=detail.thread.original_prompt,
        baseline_prompt=detail.thread.baseline_prompt,
        created_by=user,
        created_at=now,
        updated_at=now,
    )
    new_version = PromptVersion(
        thread_id=thread.id,
        version_no=1,
        run_id=new_name,
        validated_prompt=latest.validated_prompt,
        message_count=len(cloned),
        created_by=user,
        created_at=now,
    )
    _messages, versions = feedback.save_thread_history(thread, cloned, [new_version])
    manifest = backup.load_manifest(new_name)
    manifest.prompt_thread_id = thread.id
    manifest.prompt_version_id = versions[-1].id
    backup.save_manifest(new_name, manifest)
    return new_name


# --- feedback operations -------------------------------------------------------


def save_pending_feedback(
    url: str,
    run_id: str,
    correction: SuggestionCorrection,
    user: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> FeedbackEntry:
    """Persist (or refresh) a pending feedback entry for the flagged row."""
    run_id = validate_run_name(run_id)
    target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    manifest = backup.load_manifest(run_id)
    detail = ensure_prompt_thread(url, run_id, user, paths=target, backup_store=backup, feedback_store=feedback)
    now = datetime.now(timezone.utc)
    entry = feedback_from_correction(
        correction,
        run_id=run_id,
        user=user,
        task_prompt=manifest.prompt or "",
        task_validated_prompt=manifest.validated_prompt,
        now=now,
    ).model_copy(update={"prompt_thread_id": detail.thread.id})
    return feedback.upsert_pending_feedback(entry)


def list_pending_feedback(
    url: str,
    run_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> list[FeedbackEntry]:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.list_feedback(run_id, (FeedbackStatus.PENDING,))


def attach_feedback_to_turn(
    url: str,
    thread_id: str,
    turn_id: int,
    entry_ids: Sequence[int],
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.attach_feedback_to_turn(entry_ids, thread_id, turn_id, datetime.now(timezone.utc))


def set_feedback_reasons(
    url: str,
    entry_ids: Sequence[int],
    reason: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.set_feedback_reason(entry_ids, reason, datetime.now(timezone.utc))


def discard_pending_feedback(
    url: str,
    run_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.dismiss_pending_feedback(run_id, datetime.now(timezone.utc))


def detach_feedback_for_turn(
    url: str,
    turn_id: int,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.detach_feedback_for_turn(turn_id, datetime.now(timezone.utc))


def apply_feedback_for_run(
    url: str,
    run_id: str,
    version_id: int,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.apply_feedback_for_run(run_id, version_id, datetime.now(timezone.utc))


def feedback_marks_for_run(
    url: str,
    run_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> dict[int, FeedbackEntry]:
    """Active feedback entries of a run keyed by suggestion id (newest wins)."""
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    marks: dict[int, FeedbackEntry] = {}
    for entry in feedback.list_feedback(run_id, (FeedbackStatus.PENDING, FeedbackStatus.IN_PROMPT)):
        if entry.suggestion_id is None:
            continue
        existing = marks.get(entry.suggestion_id)
        if existing is None or entry.updated_at >= existing.updated_at:
            marks[entry.suggestion_id] = entry
    return marks


def list_all_feedback(
    url: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> list[FeedbackEntry]:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.list_all_feedback()


def list_feedback_for_run(
    url: str,
    run_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> list[FeedbackEntry]:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.list_feedback(run_id)


def clone_feedback_as_pending(
    url: str,
    entry_ids: Sequence[int],
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> list[FeedbackEntry]:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.clone_feedback_as_pending(entry_ids, datetime.now(timezone.utc))


# --- prompt message persistence wrappers --------------------------------------


def append_prompt_message(
    url: str,
    thread_id: str,
    message: ChatMessage,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> ChatMessage:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.append_message(thread_id, message, datetime.now(timezone.utc))


def update_prompt_message_text(
    url: str,
    message_id: int,
    text: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> ChatMessage:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    updated = feedback.update_message_text(message_id, text, datetime.now(timezone.utc))
    if updated is None:
        raise ValueError("Prompt message not found")
    return updated


def delete_prompt_messages(
    url: str,
    thread_id: str,
    message_ids: Sequence[int],
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.delete_messages(thread_id, message_ids, datetime.now(timezone.utc))


def mark_prompt_thread_applied(
    url: str,
    thread_id: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> int:
    _target, _backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    return feedback.mark_thread_messages_applied(thread_id, datetime.now(timezone.utc))


__all__ = [
    "PromptThreadDetail",
    "append_prompt_message",
    "apply_feedback_for_run",
    "attach_feedback_to_turn",
    "clone_feedback_as_pending",
    "copy_prompt_thread_to_new_task",
    "delete_prompt_messages",
    "detach_feedback_for_turn",
    "discard_pending_feedback",
    "ensure_prompt_thread",
    "feedback_marks_for_run",
    "fork_prompt_thread",
    "get_prompt_thread",
    "list_all_feedback",
    "list_feedback_for_run",
    "list_pending_feedback",
    "list_prompt_threads",
    "mark_prompt_thread_applied",
    "save_pending_feedback",
    "set_feedback_reasons",
    "update_prompt_message_text",
]
