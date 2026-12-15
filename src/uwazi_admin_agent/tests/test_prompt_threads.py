"""Offline tests for the prompt-thread/feedback service layer.

Real temporary instance paths, ``FilesystemBackupStore``,
``SqliteSuggestionStore`` and ``SqliteFeedbackStore`` objects; no mocks, no
network, no Uwazi credentials.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.adapters.sqlite_suggestion_store import SqliteSuggestionStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths, instance_paths
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
)
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry, FeedbackStatus
from uwazi_admin_agent.domain.prompt_revision import SuggestionCorrection
from uwazi_admin_agent.drivers.web.run_service.feedback import (
    attach_feedback_to_turn,
    copy_prompt_thread_to_new_task,
    discard_pending_feedback,
    ensure_prompt_thread,
    feedback_marks_for_run,
    fork_prompt_thread,
    get_prompt_thread,
    list_all_feedback,
    list_feedback_for_run,
    list_prompt_threads,
    save_pending_feedback,
)

URL = "https://threads.example"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)


def _stores(tmp_path: Path) -> tuple[InstancePaths, FilesystemBackupStore, SqliteSuggestionStore, SqliteFeedbackStore]:
    paths = instance_paths(URL, tmp_path / "instances")
    backup = FilesystemBackupStore(paths.runs_path)
    suggestions = SqliteSuggestionStore(paths.suggestions_db)
    feedback = SqliteFeedbackStore(paths.feedback_db)
    return paths, backup, suggestions, feedback


def _manifest(run_id: str, prompt: str, validated: str | None = None, *, run_path: Path | None = None) -> MigrationManifest:
    return MigrationManifest(
        run_id=run_id,
        created_at=NOW,
        created_by="creator",
        prompt=prompt,
        validated_prompt=validated,
        script="",
        status=RunStatus.PLANNED,
        snapshot_dir=str(run_path) if run_path is not None else None,
    )


def _correction(suggestion_id: int = 7) -> SuggestionCorrection:
    return SuggestionCorrection(
        suggestion_id=suggestion_id,
        shared_id="entity-1",
        entity_title="Entity One",
        template_name="Rec",
        property_name="document_ref",
        property_label="Document Ref",
        current_value="old",
        proposed_value="new",
        evidence="page text",
        op="update",
        detail_key="detail",
    )


def test_ensure_prompt_thread_backfills_legacy_manifest_and_survives_run_deletion(tmp_path: Path) -> None:
    paths, backup, suggestions, feedback = _stores(tmp_path)
    try:
        validated = (
            "Do X\n\nConversation:\n## Operator\nfirst change\n\n"
            "## Assistant\nUnderstood.\n\n### Revised prompt\nDo X with change"
        )
        backup.save_manifest("legacy", _manifest("legacy", "Do X", validated))

        detail = ensure_prompt_thread(
            URL,
            "legacy",
            "alice",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )

        assert detail.task_exists is True
        assert detail.thread.run_id == "legacy"
        assert detail.thread.baseline_prompt == "Do X"
        assert detail.thread.created_by == "creator"
        assert all(message.id is not None for message in detail.messages)
        operator = [message for message in detail.messages if message.role is ChatRole.OPERATOR]
        assert [message.text for message in operator] == ["first change"]
        assert operator[0].status is ChatPromptStatus.APPLIED
        assert len(detail.versions) == 1
        assert detail.versions[0].version_no == 1
        assert detail.versions[0].validated_prompt == validated
        assert detail.versions[0].message_count == len(detail.messages)

        manifest = backup.load_manifest("legacy")
        assert manifest.prompt_thread_id == detail.thread.id
        assert manifest.prompt_version_id == detail.versions[0].id

        again = ensure_prompt_thread(
            URL,
            "legacy",
            "alice",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert again.thread.id == detail.thread.id
        assert len(again.messages) == len(detail.messages)

        entry = save_pending_feedback(
            URL,
            "legacy",
            _correction(),
            "alice",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert entry.prompt_thread_id == detail.thread.id

        backup.delete_run("legacy")
        summaries = list_prompt_threads(URL, paths=paths, backup_store=backup, feedback_store=feedback)
        summary = next(item for item in summaries if item.id == detail.thread.id)
        assert summary.task_deleted is True
        assert summary.run_id == "legacy"
        assert summary.message_count == len(detail.messages)
        assert summary.version_count == 1
        assert summary.latest_version_no == 1
        assert feedback.list_feedback("legacy")
    finally:
        feedback.close()
        suggestions.close()


def test_fork_prompt_thread_truncates_messages_to_version_prefix(tmp_path: Path) -> None:
    paths, backup, suggestions, feedback = _stores(tmp_path)
    try:
        backup.save_manifest("run-fork", _manifest("run-fork", "Base prompt"))
        detail = ensure_prompt_thread(URL, "run-fork", "alice", paths=paths, backup_store=backup, feedback_store=feedback)
        thread_id = detail.thread.id
        feedback.append_message(thread_id, ChatMessage(role=ChatRole.OPERATOR, text="first"), LATER)
        feedback.append_message(thread_id, ChatMessage(role=ChatRole.ASSISTANT, text="understood"), LATER)
        v1 = feedback.create_version(thread_id, "run-fork", "v1", "alice", LATER)
        feedback.append_message(thread_id, ChatMessage(role=ChatRole.OPERATOR, text="later"), LATER)
        feedback.create_version(thread_id, "run-fork", "v2", "alice", LATER)

        forked = fork_prompt_thread(
            URL,
            thread_id,
            v1.id or 0,
            "bob",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )

        assert forked.thread.id != thread_id
        assert forked.thread.run_id is None
        assert forked.thread.created_by == "bob"
        assert forked.task_exists is False
        assert [message.text for message in forked.messages] == ["Base prompt", "first", "understood"]
        assert all(message.id is not None for message in forked.messages)
        operators = [message for message in forked.messages if message.role is ChatRole.OPERATOR]
        assert operators and operators[0].status is ChatPromptStatus.APPLIED
        assert len(forked.versions) == 1
        assert forked.versions[0].version_no == 1
        assert forked.versions[0].validated_prompt == "v1"
        assert forked.versions[0].message_count == 3
        # The source thread is untouched.
        assert len(feedback.list_messages(thread_id)) == 4
        source = get_prompt_thread(URL, thread_id, paths=paths, backup_store=backup, feedback_store=feedback)
        assert len(source.messages) == 4
    finally:
        feedback.close()
        suggestions.close()


def test_copy_prompt_thread_to_new_task_creates_drafted_task_with_copied_thread(tmp_path: Path) -> None:
    paths, backup, suggestions, feedback = _stores(tmp_path)
    try:
        backup.save_manifest("source-task", _manifest("source-task", "Original task"))
        detail = ensure_prompt_thread(URL, "source-task", "alice", paths=paths, backup_store=backup, feedback_store=feedback)
        thread_id = detail.thread.id
        feedback.append_message(thread_id, ChatMessage(role=ChatRole.OPERATOR, text="change it"), LATER)
        version = feedback.create_version(thread_id, "source-task", "Original task, improved", "alice", LATER)

        new_name = copy_prompt_thread_to_new_task(
            URL,
            thread_id,
            "bob",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )

        assert new_name == "source-task copy"
        manifest = backup.load_manifest(new_name)
        assert manifest.status is RunStatus.NOT_PLANNED
        assert manifest.created_by == "bob"
        assert manifest.prompt == "Original task"
        assert manifest.validated_prompt == "Original task, improved"
        assert manifest.prompt_thread_id is not None
        assert manifest.prompt_thread_id != thread_id
        assert manifest.prompt_version_id is not None

        copied = get_prompt_thread(
            URL,
            manifest.prompt_thread_id,
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert copied.thread.run_id == new_name
        assert copied.task_exists is True
        assert copied.thread.original_prompt == "Original task"
        assert [message.text for message in copied.messages] == ["Original task", "change it"]
        assert len(copied.messages) == version.message_count
        assert len(copied.versions) == 1
        assert copied.versions[0].version_no == 1
        assert copied.versions[0].validated_prompt == "Original task, improved"
        assert copied.versions[0].id == manifest.prompt_version_id
    finally:
        feedback.close()
        suggestions.close()


def test_feedback_lifecycle_discard_clone_import_and_marks(tmp_path: Path) -> None:
    paths, backup, suggestions, feedback = _stores(tmp_path)
    try:
        backup.save_manifest("feedback-task", _manifest("feedback-task", "Task prompt", "Validated prompt"))
        entry = save_pending_feedback(
            URL,
            "feedback-task",
            _correction(42),
            "alice",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert entry.created_by == "alice"
        assert entry.task_prompt == "Task prompt"
        assert entry.task_validated_prompt == "Validated prompt"
        assert feedback_marks_for_run(URL, "feedback-task", paths=paths, backup_store=backup, feedback_store=feedback) == {
            42: entry
        }

        assert discard_pending_feedback(URL, "feedback-task", paths=paths, backup_store=backup, feedback_store=feedback) == 1
        assert feedback_marks_for_run(URL, "feedback-task", paths=paths, backup_store=backup, feedback_store=feedback) == {}
        ledger = list_feedback_for_run(URL, "feedback-task", paths=paths, backup_store=backup, feedback_store=feedback)
        assert len(ledger) == 1
        assert ledger[0].status is FeedbackStatus.DISMISSED

        clones = feedback.clone_feedback_as_pending([entry.id or 0], LATER)
        assert len(clones) == 1
        clone = clones[0]
        assert clone.id is not None and clone.id != entry.id
        assert clone.status is FeedbackStatus.PENDING
        assert clone.suggestion_id == 42
        assert clone.created_by == "alice"
        marks = feedback_marks_for_run(URL, "feedback-task", paths=paths, backup_store=backup, feedback_store=feedback)
        assert marks[42].id == clone.id

        assert (
            attach_feedback_to_turn(
                URL, entry.prompt_thread_id or "", 77, [clone.id], paths=paths, backup_store=backup, feedback_store=feedback
            )
            == 1
        )
        assert feedback.get_feedback(clone.id).status is FeedbackStatus.IN_PROMPT

        imported_entry = FeedbackEntry(
            run_id="old-run",
            suggestion_id=99,
            shared_id="entity-9",
            entity_title="Imported entity",
            current_value="old",
            proposed_value="new",
            reason="imported reason",
            created_by="carol",
            task_prompt="imported task",
            created_at=NOW,
            updated_at=NOW,
            status=FeedbackStatus.APPLIED,
            prompt_thread_id="thread-x",
            prompt_turn_id=3,
            prompt_version_id=4,
        )
        imported = feedback.import_feedback([imported_entry], "imported-run")
        assert len(imported) == 1
        assert imported[0].run_id == "imported-run"
        assert imported[0].suggestion_id is None
        assert imported[0].created_by == "carol"
        assert imported[0].reason == "imported reason"
        assert imported[0].status is FeedbackStatus.APPLIED
        assert imported[0].created_at == NOW
        assert imported[0].prompt_thread_id is None
        assert imported[0].prompt_turn_id is None
        assert imported[0].prompt_version_id is None
        assert feedback_marks_for_run(URL, "imported-run", paths=paths, backup_store=backup, feedback_store=feedback) == {}
        assert len(list_all_feedback(URL, paths=paths, backup_store=backup, feedback_store=feedback)) == 3
    finally:
        feedback.close()
        suggestions.close()
