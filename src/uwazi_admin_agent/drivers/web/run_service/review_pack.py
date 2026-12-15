"""Export and import portable review packs (tasks + prompt threads + feedback)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    PromptThread,
    PromptVersion,
    reconstruct_chat,
)
from uwazi_admin_agent.domain.prompt_feedback import portable_feedback
from uwazi_admin_agent.domain.review_pack import (
    ReviewPack,
    ReviewPackMessage,
    ReviewPackTask,
    ReviewPackThread,
    ReviewPackVersion,
    parse_review_pack,
    review_pack_json,
)
from uwazi_admin_agent.domain.task_import import ImportedTask, assign_names
from uwazi_admin_agent.drivers.web import operation_gate
from uwazi_admin_agent.ports.backup_store_port import BackupStorePort

from .feedback import _resolve
from .imports import create_not_planned_tasks


@dataclass(frozen=True)
class ReviewPackExport:
    """The written review-pack file and its JSON content."""

    path: Path
    content: str


def _latest_thread_for_run(threads: list[PromptThread], run_id: str) -> PromptThread | None:
    return next((thread for thread in threads if thread.run_id == run_id), None)


def export_review_pack(
    url: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> ReviewPackExport:
    """Write a review pack JSON under the instance's ``reviews/`` directory."""
    target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    threads = feedback.list_threads()
    all_feedback = feedback.list_all_feedback()
    run_ids: list[str] = []
    for thread in threads:
        if thread.run_id and thread.run_id not in run_ids:
            run_ids.append(thread.run_id)
    for entry in all_feedback:
        if entry.run_id not in run_ids:
            run_ids.append(entry.run_id)
    run_ids.sort()

    tasks: list[ReviewPackTask] = []
    for run_id in run_ids:
        entries_for_run = [entry for entry in all_feedback if entry.run_id == run_id]
        try:
            manifest = backup.load_manifest(run_id)
        except FileNotFoundError:
            manifest = None
        if manifest is not None:
            status = manifest.status.value
            created_at = manifest.created_at
            created_by = manifest.created_by
            prompt = manifest.prompt
            validated_prompt = manifest.validated_prompt
            task_deleted = False
            linked_thread = next((thread for thread in threads if thread.id == manifest.prompt_thread_id), None)
            if linked_thread is None:
                linked_thread = _latest_thread_for_run(threads, run_id)
        else:
            status = "deleted"
            created_at = None
            created_by = None
            task_deleted = True
            linked_thread = _latest_thread_for_run(threads, run_id)
            prompt = (linked_thread.original_prompt if linked_thread is not None else "") or (
                entries_for_run[0].task_prompt if entries_for_run else ""
            )
            linked_versions = feedback.list_versions(linked_thread.id) if linked_thread is not None else []
            validated_prompt = (
                linked_versions[-1].validated_prompt
                if linked_versions
                else (entries_for_run[0].task_validated_prompt if entries_for_run else None)
            )

        review_thread: ReviewPackThread | None = None
        if linked_thread is not None:
            messages = feedback.list_messages(linked_thread.id)
            versions = feedback.list_versions(linked_thread.id)
            review_thread = ReviewPackThread(
                original_prompt=linked_thread.original_prompt,
                baseline_prompt=linked_thread.baseline_prompt,
                created_by=linked_thread.created_by,
                created_at=linked_thread.created_at,
                updated_at=linked_thread.updated_at,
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
        elif manifest is not None and (manifest.prompt or manifest.validated_prompt):
            baseline, history = reconstruct_chat(manifest.prompt or "", manifest.validated_prompt or "")
            review_thread = ReviewPackThread(
                original_prompt=manifest.prompt or "",
                baseline_prompt=baseline,
                created_by=manifest.created_by or "",
                created_at=manifest.created_at,
                updated_at=manifest.created_at,
                messages=[ReviewPackMessage.from_chat_message(message) for message in history],
                versions=[],
            )

        tasks.append(
            ReviewPackTask(
                run_id=run_id,
                status=status,
                created_at=created_at,
                created_by=created_by,
                prompt=prompt,
                validated_prompt=validated_prompt,
                prompt_thread=review_thread,
                feedback=[portable_feedback(entry) for entry in entries_for_run],
                task_deleted=task_deleted,
            )
        )

    exported_at = datetime.now(timezone.utc)
    pack = ReviewPack(exported_at=exported_at, tasks=tasks)
    content = review_pack_json(pack)
    target.reviews_path.mkdir(parents=True, exist_ok=True)
    path = target.reviews_path / f"{exported_at.strftime('%Y%m%dT%H%M%S%fZ')}-review-pack.json"
    path.write_text(content, encoding="utf-8")
    return ReviewPackExport(path=path, content=content)


def import_review_pack(
    url: str,
    raw: str,
    created_by: str,
    *,
    paths: InstancePaths | None = None,
    backup_store: BackupStorePort | None = None,
    feedback_store: SqliteFeedbackStore | None = None,
) -> tuple[str, ...]:
    """Recreate the pack's tasks, prompt threads and feedback entries."""
    target, backup, feedback = _resolve(url, paths, backup_store, feedback_store)
    pack = parse_review_pack(raw)
    imported = [
        ImportedTask(
            run_id=task.run_id,
            prompt=task.prompt,
            validated_prompt=task.validated_prompt,
            feedback=tuple(task.feedback),
        )
        for task in pack.tasks
    ]
    taken = list(backup.list_runs())
    taken.extend(claim.run_id for claim in operation_gate.run_claims(url))
    planned = assign_names(imported, taken)
    created = create_not_planned_tasks(
        url,
        planned,
        created_by=created_by,
        paths=target,
        store=backup,
        feedback_store=feedback,
    )
    for (new_name, _task), pack_task in zip(planned, pack.tasks, strict=True):
        thread_src = pack_task.prompt_thread
        if thread_src is None:
            continue
        now_thread = PromptThread(
            id=uuid4().hex,
            run_id=new_name,
            original_prompt=thread_src.original_prompt,
            baseline_prompt=thread_src.baseline_prompt,
            created_by=thread_src.created_by or created_by,
            created_at=thread_src.created_at,
            updated_at=thread_src.updated_at,
        )
        messages: list[ChatMessage] = []
        for packed_message in thread_src.messages:
            message = packed_message.to_chat_message().model_copy(
                update={
                    "id": None,
                    "status": (
                        ChatPromptStatus.APPLIED if packed_message.role is ChatRole.OPERATOR else packed_message.status
                    ),
                }
            )
            messages.append(message)
        versions: list[PromptVersion] = [
            PromptVersion(
                thread_id=now_thread.id,
                run_id=new_name,
                version_no=version.version_no,
                validated_prompt=version.validated_prompt,
                message_count=version.message_count,
                created_by=version.created_by,
                created_at=version.created_at,
            )
            for version in thread_src.versions
        ]
        if not versions:
            versions.append(
                PromptVersion(
                    thread_id=now_thread.id,
                    run_id=new_name,
                    version_no=1,
                    validated_prompt=pack_task.validated_prompt or pack_task.prompt,
                    message_count=len(messages),
                    created_by=thread_src.created_by or created_by,
                    created_at=thread_src.created_at,
                )
            )
        _messages, persisted_versions = feedback.save_thread_history(now_thread, messages, versions)
        manifest = backup.load_manifest(new_name)
        manifest.prompt_thread_id = now_thread.id
        manifest.prompt_version_id = persisted_versions[-1].id
        backup.save_manifest(new_name, manifest)
    return created


__all__ = ["ReviewPackExport", "export_review_pack", "import_review_pack"]
