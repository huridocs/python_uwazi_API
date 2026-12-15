"""Offline tests for portable review-pack export/import and parsing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.domain.instance_paths import InstancePaths, instance_paths
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.prompt_chat import ChatMessage, ChatPromptStatus, ChatRole
from uwazi_admin_agent.domain.prompt_feedback import FeedbackStatus
from uwazi_admin_agent.domain.prompt_revision import SuggestionCorrection
from uwazi_admin_agent.domain.review_pack import parse_review_pack
from uwazi_admin_agent.domain.task_import import ImportedTask
from uwazi_admin_agent.drivers.web.run_service.feedback import (
    apply_feedback_for_run,
    attach_feedback_to_turn,
    ensure_prompt_thread,
    save_pending_feedback,
)
from uwazi_admin_agent.drivers.web.run_service.imports import create_not_planned_tasks
from uwazi_admin_agent.drivers.web.run_service.review_pack import export_review_pack, import_review_pack

URL_SOURCE = "https://pack-source.example"
URL_TARGET = "https://pack-target.example"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)


def _stores(tmp_path: Path, url: str, bucket: str) -> tuple[InstancePaths, FilesystemBackupStore, SqliteFeedbackStore]:
    paths = instance_paths(url, tmp_path / bucket)
    return paths, FilesystemBackupStore(paths.runs_path), SqliteFeedbackStore(paths.feedback_db)


def _correction(suggestion_id: int, shared_id: str) -> SuggestionCorrection:
    return SuggestionCorrection(
        suggestion_id=suggestion_id,
        shared_id=shared_id,
        entity_title=f"Entity {shared_id}",
        template_name="Rec",
        property_name="document_ref",
        current_value="old",
        proposed_value="new",
        evidence="page text",
        op="update",
    )


def _seed_export(tmp_path: Path) -> str:
    paths, backup, feedback = _stores(tmp_path, URL_SOURCE, "source")
    try:
        backup.save_manifest(
            "run-pack",
            MigrationManifest(
                run_id="run-pack",
                created_at=NOW,
                created_by="creator",
                prompt="Pack prompt",
                script="",
                status=RunStatus.PLANNED,
            ),
        )
        detail = ensure_prompt_thread(
            URL_SOURCE, "run-pack", "alice", paths=paths, backup_store=backup, feedback_store=feedback
        )
        thread_id = detail.thread.id
        feedback.append_message(
            thread_id,
            ChatMessage(role=ChatRole.OPERATOR, text="make it better", author="alice", status=ChatPromptStatus.APPLIED),
            LATER,
        )
        feedback.append_message(thread_id, ChatMessage(role=ChatRole.ASSISTANT, text="Understood"), LATER)
        pending = save_pending_feedback(
            URL_SOURCE,
            "run-pack",
            _correction(1, "e1"),
            "alice",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert pending.id is not None
        applied = save_pending_feedback(
            URL_SOURCE,
            "run-pack",
            _correction(2, "e2"),
            "bob",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert applied.id is not None
        turn = feedback.append_message(
            thread_id, ChatMessage(role=ChatRole.OPERATOR, text="applied turn", author="bob"), LATER
        )
        assert turn.id is not None
        feedback.attach_feedback_to_turn([applied.id], thread_id, turn.id, LATER)
        version = feedback.create_version(thread_id, "run-pack", "Pack prompt improved", "alice", LATER)
        assert version.id is not None
        feedback.apply_feedback_for_run("run-pack", version.id, LATER)
        manifest = backup.load_manifest("run-pack")
        manifest.validated_prompt = "Pack prompt improved"
        manifest.prompt_version_id = version.id
        backup.save_manifest("run-pack", manifest)

        exported = export_review_pack(URL_SOURCE, paths=paths, backup_store=backup, feedback_store=feedback)
        return exported.content
    finally:
        feedback.close()


def test_export_review_pack_writes_file_and_includes_threads_and_all_feedback(tmp_path: Path) -> None:
    paths, backup, feedback = _stores(tmp_path, URL_SOURCE, "source")
    try:
        backup.save_manifest(
            "run-pack",
            MigrationManifest(
                run_id="run-pack",
                created_at=NOW,
                created_by="creator",
                prompt="Pack prompt",
                script="",
                status=RunStatus.PLANNED,
            ),
        )
        detail = ensure_prompt_thread(
            URL_SOURCE, "run-pack", "alice", paths=paths, backup_store=backup, feedback_store=feedback
        )
        thread_id = detail.thread.id
        feedback.append_message(
            thread_id,
            ChatMessage(role=ChatRole.OPERATOR, text="make it better", author="alice", status=ChatPromptStatus.APPLIED),
            LATER,
        )
        feedback.append_message(thread_id, ChatMessage(role=ChatRole.ASSISTANT, text="Understood"), LATER)
        pending = save_pending_feedback(
            URL_SOURCE, "run-pack", _correction(1, "e1"), "alice", paths=paths, backup_store=backup, feedback_store=feedback
        )
        applied = save_pending_feedback(
            URL_SOURCE, "run-pack", _correction(2, "e2"), "bob", paths=paths, backup_store=backup, feedback_store=feedback
        )
        assert pending.id is not None and applied.id is not None
        turn = feedback.append_message(
            thread_id, ChatMessage(role=ChatRole.OPERATOR, text="applied turn", author="bob"), LATER
        )
        assert turn.id is not None
        attach_feedback_to_turn(
            URL_SOURCE,
            thread_id,
            turn.id,
            [applied.id],
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        version = feedback.create_version(thread_id, "run-pack", "Pack prompt improved", "alice", LATER)
        assert version.id is not None
        apply_feedback_for_run(URL_SOURCE, "run-pack", version.id, paths=paths, backup_store=backup, feedback_store=feedback)

        exported = export_review_pack(URL_SOURCE, paths=paths, backup_store=backup, feedback_store=feedback)

        assert exported.path.exists()
        assert exported.path.parent == paths.reviews_path
        assert exported.path.name.endswith("-review-pack.json")
        assert exported.path.read_text(encoding="utf-8") == exported.content

        pack = parse_review_pack(exported.content)
        assert pack.format_version == 1
        assert [task.run_id for task in pack.tasks] == ["run-pack"]
        task = pack.tasks[0]
        assert task.prompt == "Pack prompt"
        assert task.status == "planned"
        assert task.task_deleted is False
        by_entity = {entry.shared_id: entry for entry in task.feedback}
        assert set(by_entity) == {"e1", "e2"}
        assert by_entity["e1"].status is FeedbackStatus.PENDING
        assert by_entity["e1"].created_by == "alice"
        assert by_entity["e2"].status is FeedbackStatus.APPLIED
        assert by_entity["e2"].created_by == "bob"
        assert all(entry.suggestion_id is None for entry in task.feedback)
        assert task.prompt_thread is not None
        assert task.prompt_thread.original_prompt == "Pack prompt"
        assert [message.text for message in task.prompt_thread.messages] == [
            "Pack prompt",
            "make it better",
            "Understood",
            "applied turn",
        ]
        assert [version.version_no for version in task.prompt_thread.versions] == [1, 2]
        assert task.prompt_thread.versions[0].validated_prompt == "Pack prompt"
        assert task.prompt_thread.versions[0].created_by == "creator"
        assert task.prompt_thread.versions[1].validated_prompt == "Pack prompt improved"
        assert task.prompt_thread.versions[1].created_by == "alice"
    finally:
        feedback.close()


def test_import_review_pack_recreates_collision_free_tasks_threads_and_feedback(tmp_path: Path) -> None:
    content = _seed_export(tmp_path)
    target_paths, target_backup, target_feedback = _stores(tmp_path, URL_TARGET, "target")
    try:
        create_not_planned_tasks(
            URL_TARGET,
            [("run-pack", ImportedTask("run-pack", "existing"))],
            paths=target_paths,
            store=target_backup,
            feedback_store=target_feedback,
        )

        names = import_review_pack(
            URL_TARGET,
            content,
            "importer",
            paths=target_paths,
            backup_store=target_backup,
            feedback_store=target_feedback,
        )

        assert names == ("run-pack copy",)
        manifest = target_backup.load_manifest("run-pack copy")
        assert manifest.status is RunStatus.NOT_PLANNED
        assert manifest.prompt == "Pack prompt"
        assert manifest.validated_prompt == "Pack prompt improved"
        assert manifest.prompt_thread_id is not None
        assert manifest.prompt_version_id is not None
        thread = target_feedback.get_thread(manifest.prompt_thread_id)
        assert thread is not None
        assert thread.run_id == "run-pack copy"
        assert thread.original_prompt == "Pack prompt"
        messages = target_feedback.list_messages(thread.id)
        assert [message.text for message in messages] == [
            "Pack prompt",
            "make it better",
            "Understood",
            "applied turn",
        ]
        assert all(message.id is not None for message in messages)
        versions = target_feedback.list_versions(thread.id)
        assert [version.version_no for version in versions] == [1, 2]
        assert versions[-1].id == manifest.prompt_version_id
        assert versions[0].validated_prompt == "Pack prompt"
        assert versions[0].created_by == "creator"
        assert versions[1].validated_prompt == "Pack prompt improved"
        assert versions[1].created_by == "alice"
        imported_feedback = {entry.shared_id: entry for entry in target_feedback.list_feedback("run-pack copy")}
        assert set(imported_feedback) == {"e1", "e2"}
        assert imported_feedback["e1"].created_by == "alice"
        assert imported_feedback["e1"].status is FeedbackStatus.PENDING
        assert imported_feedback["e2"].created_by == "bob"
        assert imported_feedback["e2"].status is FeedbackStatus.APPLIED
        assert all(entry.suggestion_id is None for entry in imported_feedback.values())
    finally:
        target_feedback.close()


def test_parse_review_pack_rejects_wrong_version_and_invalid_json() -> None:
    with pytest.raises(ValueError, match="Unsupported review pack version"):
        parse_review_pack('{"format_version": 2, "exported_at": "2026-01-01T00:00:00+00:00", "tasks": []}')
    with pytest.raises(ValueError, match="The review pack is not valid JSON"):
        parse_review_pack("{not json")
    with pytest.raises(ValueError, match="The review pack is not valid JSON"):
        parse_review_pack('{"format_version": 1, "exported_at": "not-a-date", "tasks": []}')
