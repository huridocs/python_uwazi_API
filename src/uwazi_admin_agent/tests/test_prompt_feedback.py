"""Isolated tests for the durable prompt-feedback store and pure helpers (offline).

Real ``SqliteFeedbackStore`` / SQLite files under ``tmp_path``, real domain
models, plain assertions. No mocks, no network, no Uwazi credentials.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.adapters.sqlite_suggestion_store import SqliteSuggestionStore
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    PromptThread,
    PromptVersion,
)
from uwazi_admin_agent.domain.prompt_feedback import (
    FeedbackEntry,
    FeedbackStatus,
    feedback_display_summary,
    feedback_from_correction,
    feedback_mark_tooltip,
    feedback_new_task_prompt,
    portable_feedback,
)
from uwazi_admin_agent.domain.prompt_revision import SuggestionCorrection

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)
LATER2 = NOW + timedelta(minutes=10)


def _correction(**overrides: object) -> SuggestionCorrection:
    base: dict[str, object] = {
        "suggestion_id": 7,
        "shared_id": "entity-1",
        "entity_title": "Entity One",
        "template_name": "Rec",
        "language": "en",
        "property_name": "document_ref",
        "property_label": "Document Ref",
        "current_value": "old",
        "proposed_value": "new",
        "evidence": "page text",
        "op": "update",
        "detail_key": "detail",
    }
    base.update(overrides)
    return SuggestionCorrection(**base)  # type: ignore[arg-type]


def _entry(**overrides: object) -> FeedbackEntry:
    base: dict[str, object] = {
        "run_id": "r1",
        "suggestion_id": 7,
        "shared_id": "entity-1",
        "entity_title": "Entity One",
        "template_name": "Rec",
        "language": "en",
        "property_name": "document_ref",
        "property_label": "Document Ref",
        "op": "update",
        "detail_key": "detail",
        "current_value": "old",
        "proposed_value": "new",
        "evidence": "page text",
        "reason": "",
        "created_by": "alice",
        "task_prompt": "task prompt",
        "task_validated_prompt": "validated",
        "created_at": NOW,
        "updated_at": NOW,
    }
    base.update(overrides)
    return FeedbackEntry(**base)  # type: ignore[arg-type]


def test_upsert_pending_sets_author_task_snapshot_and_preserves_reason(tmp_path: Path) -> None:
    store = SqliteFeedbackStore(tmp_path / "feedback.db")
    try:
        incoming = feedback_from_correction(
            _correction(),
            run_id="r1",
            user="alice",
            task_prompt="task prompt",
            task_validated_prompt="validated",
            now=NOW,
        )
        saved = store.upsert_pending_feedback(incoming)

        assert saved.id is not None
        assert saved.created_by == "alice"
        assert saved.task_prompt == "task prompt"
        assert saved.task_validated_prompt == "validated"
        assert saved.suggestion_id == 7
        assert saved.op == "update"
        assert saved.detail_key == "detail"
        assert saved.status is FeedbackStatus.PENDING

        with_reason = store.upsert_pending_feedback(
            incoming.model_copy(update={"reason": "the filing date", "proposed_value": "newer", "updated_at": LATER})
        )
        assert with_reason.id == saved.id
        assert with_reason.proposed_value == "newer"
        assert with_reason.reason == "the filing date"

        again = store.upsert_pending_feedback(incoming.model_copy(update={"reason": "", "updated_at": LATER2}))
        assert again.id == saved.id
        assert again.reason == "the filing date"
    finally:
        store.close()


def test_status_transitions_and_active_marks(tmp_path: Path) -> None:
    store = SqliteFeedbackStore(tmp_path / "feedback.db")
    try:
        saved = store.upsert_pending_feedback(_entry())
        assert saved.id is not None
        assert [entry.id for entry in store.list_feedback("r1", [FeedbackStatus.PENDING, FeedbackStatus.IN_PROMPT])] == [
            saved.id
        ]

        assert store.attach_feedback_to_turn([saved.id], "thread-1", 99, LATER) == 1
        attached = store.get_feedback(saved.id)
        assert attached is not None
        assert attached.status is FeedbackStatus.IN_PROMPT
        assert attached.prompt_thread_id == "thread-1"
        assert attached.prompt_turn_id == 99

        assert store.detach_feedback_for_turn(99, LATER2) == 1
        detached = store.get_feedback(saved.id)
        assert detached is not None
        assert detached.status is FeedbackStatus.PENDING
        assert detached.prompt_thread_id is None and detached.prompt_turn_id is None

        assert store.attach_feedback_to_turn([saved.id], "thread-1", 99, LATER2) == 1
        assert store.apply_feedback_for_run("r1", 5, LATER2) == 1
        applied = store.get_feedback(saved.id)
        assert applied is not None
        assert applied.status is FeedbackStatus.APPLIED
        assert applied.prompt_version_id == 5
        assert applied.applied_at == LATER2

        assert store.list_feedback("r1", [FeedbackStatus.PENDING, FeedbackStatus.IN_PROMPT]) == []
        all_rows = store.list_all_feedback()
        assert [row.id for row in all_rows] == [saved.id]
        assert all_rows[0].status is FeedbackStatus.APPLIED

        second = store.upsert_pending_feedback(_entry(suggestion_id=8, shared_id="entity-2"))
        assert second.id is not None
        assert store.dismiss_pending_feedback("r1", LATER) == 1
        dismissed = store.get_feedback(second.id)
        assert dismissed is not None
        assert dismissed.status is FeedbackStatus.DISMISSED
        assert dismissed.dismissed_at == LATER
        assert store.list_feedback("r1", [FeedbackStatus.PENDING]) == []
    finally:
        store.close()


def test_rename_run_rekeys_feedback_threads_and_versions(tmp_path: Path) -> None:
    store = SqliteFeedbackStore(tmp_path / "feedback.db")
    try:
        store.upsert_pending_feedback(_entry(run_id="old"))
        thread = PromptThread(
            id="t1",
            run_id="old",
            original_prompt="orig",
            baseline_prompt="base",
            created_by="alice",
            created_at=NOW,
            updated_at=NOW,
        )
        store.insert_thread(thread, [])
        store.create_version("t1", "old", "validated", "alice", NOW)

        store.rename_run("old", "new")

        assert [entry.run_id for entry in store.list_feedback("new")] == ["new"]
        assert store.list_feedback("old") == []
        renamed_thread = store.get_thread("t1")
        assert renamed_thread is not None and renamed_thread.run_id == "new"
        versions = store.list_versions("t1")
        assert versions and versions[0].run_id == "new"
    finally:
        store.close()


def test_deleting_a_run_folder_and_suggestions_keeps_feedback(tmp_path: Path) -> None:
    backup = FilesystemBackupStore(tmp_path / "runs")
    backup.save_manifest(
        "r1",
        MigrationManifest(run_id="r1", created_at=NOW, prompt="do it", script="", status=RunStatus.PLANNED),
    )
    suggestions = SqliteSuggestionStore(tmp_path / "suggestions.db")
    feedback = SqliteFeedbackStore(tmp_path / "feedback.db")
    try:
        feedback.upsert_pending_feedback(_entry())
        backup.delete_run("r1")
        suggestions.delete_run("r1")

        rows = feedback.list_feedback("r1")
        assert len(rows) == 1
        assert rows[0].created_by == "alice"
    finally:
        feedback.close()
        suggestions.close()


def test_feedback_summary_and_tooltip_helpers() -> None:
    entry = _entry(reason="because")
    summary = feedback_display_summary(entry)

    assert "Entity One — entity-1" in summary
    assert "By: alice" in summary

    assert feedback_mark_tooltip(["alice"]) == "Used to give prompt feedback by alice"
    assert (
        feedback_mark_tooltip(["alice", "bob", "alice", "", "carol"]) == "Used to give prompt feedback by alice, bob, carol"
    )
    assert feedback_mark_tooltip([]) == "Used to give prompt feedback"


def test_feedback_new_task_prompt_and_portable_copy() -> None:
    entry = _entry(reason="wrong extraction")
    prompt = feedback_new_task_prompt("Base task", [entry])

    assert prompt.startswith("Base task")
    assert "## Feedback from previous review" in prompt
    assert "### Feedback 1 of 1" in prompt
    assert "Feedback by: alice" in prompt
    assert "Why this suggestion is wrong: wrong extraction" in prompt
    assert prompt.endswith("Apply the general rule implied by each correction; do not special-case any entity's sharedId.")

    blank = feedback_new_task_prompt("   ", [entry])
    assert blank.startswith("Create a task that follows these reviewed corrections.")

    portable = portable_feedback(
        entry.model_copy(
            update={
                "id": 3,
                "prompt_thread_id": "t",
                "prompt_turn_id": 4,
                "prompt_version_id": 5,
            }
        )
    )
    assert portable.id is None
    assert portable.suggestion_id is None
    assert portable.prompt_thread_id is None
    assert portable.prompt_turn_id is None
    assert portable.prompt_version_id is None


def test_thread_messages_and_versions_preserve_order_and_ids(tmp_path: Path) -> None:
    store = SqliteFeedbackStore(tmp_path / "feedback.db")
    try:
        thread = PromptThread(
            id="t1",
            run_id="r1",
            original_prompt="orig",
            baseline_prompt="base",
            created_by="alice",
            created_at=NOW,
            updated_at=NOW,
        )
        persisted = store.insert_thread(
            thread,
            [
                ChatMessage(role=ChatRole.SYSTEM, text="orig"),
                ChatMessage(role=ChatRole.OPERATOR, text="first", author="alice"),
            ],
        )
        assert len(persisted) == 2
        assert persisted[0].id is not None and persisted[1].id is not None
        assert persisted[0].id < persisted[1].id

        appended = store.append_message("t1", ChatMessage(role=ChatRole.OPERATOR, text="second"), LATER)
        assert appended.id is not None
        texts = [message.text for message in store.list_messages("t1")]
        assert texts == ["orig", "first", "second"]

        v1 = store.create_version("t1", "r1", "validated-1", "alice", NOW)
        v2 = store.create_version("t1", "r1", "validated-2", "alice", LATER)
        assert (v1.version_no, v1.message_count) == (1, 3)
        assert (v2.version_no, v2.message_count) == (2, 3)

        updated = store.update_message_text(persisted[1].id, "first edited", LATER)
        assert updated is not None
        assert updated.id == persisted[1].id
        assert updated.text == "first edited"
        assert updated.author == "alice"

        assert store.delete_messages("t1", [persisted[0].id], LATER2) == 1
        assert [message.text for message in store.list_messages("t1")] == ["first edited", "second"]

        new_thread = PromptThread(
            id="t2",
            run_id="r2",
            original_prompt="other",
            baseline_prompt="other base",
            created_by="bob",
            created_at=NOW,
            updated_at=NOW,
        )
        versions = [
            PromptVersion(
                thread_id="t2",
                version_no=3,
                run_id="r2",
                validated_prompt="v3",
                message_count=1,
                created_by="bob",
                created_at=NOW,
            )
        ]
        saved_messages, saved_versions = store.save_thread_history(
            new_thread,
            [
                ChatMessage(
                    role=ChatRole.OPERATOR,
                    text="o",
                    status=ChatPromptStatus.APPLIED,
                ),
                ChatMessage(role=ChatRole.ASSISTANT, text="a"),
            ],
            versions,
        )
        assert all(message.id is not None for message in saved_messages)
        assert len(saved_versions) == 1
        assert saved_versions[0].id is not None
        assert saved_versions[0].version_no == 3
        assert saved_versions[0].message_count == 1
        assert [message.text for message in store.list_messages("t2")] == ["o", "a"]
    finally:
        store.close()
