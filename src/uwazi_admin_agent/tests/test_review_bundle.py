"""Offline tests for portable review bundles and the prompt-fixes switch."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from uwazi_admin_agent.adapters.audit_log_adapter import JsonlAuditLog
from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_feedback_store import SqliteFeedbackStore
from uwazi_admin_agent.adapters.sqlite_suggestion_store import SqliteSuggestionStore
from uwazi_admin_agent.adapters.validation_store import ValidationStore
from uwazi_admin_agent.domain.audit_record import AuditOutcome, AuditRecord, AuditStep
from uwazi_admin_agent.domain.drift import DriftBaselineRow, DriftStatus
from uwazi_admin_agent.domain.instance_paths import instance_paths
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice, LlmUsage
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    PromptThread,
    PromptVersion,
)
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry
from uwazi_admin_agent.domain.prompt_revision import SuggestionCorrection
from uwazi_admin_agent.domain.review_bundle import parse_review_bundle
from uwazi_admin_agent.domain.suggestion import (
    PredictionAttemptStatus,
    PredictionPass,
    Suggestion,
    SuggestionStatus,
)
from uwazi_admin_agent.domain.validation import (
    ValidationScore,
    ValidationSet,
    validation_metric,
)
from uwazi_admin_agent.drivers.web.run_service.feedback import (
    append_prompt_message,
    ensure_prompt_thread,
    save_pending_feedback,
)
from uwazi_admin_agent.drivers.web.run_service.review_bundle import (
    export_review_bundle,
    import_review_bundle,
)
from uwazi_admin_agent.drivers.web.run_service.runs import (
    get_prompt_rebuild_allowed,
    set_prompt_rebuild_allowed,
)

URL = "https://same-instance.example"
OTHER_URL = "https://other-instance.example"
NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
LATER = NOW + timedelta(minutes=5)


def _stores(tmp_path: Path, bucket: str):
    paths = instance_paths(URL, tmp_path / bucket)
    backup = FilesystemBackupStore(paths.runs_path)
    suggestions = SqliteSuggestionStore(paths.suggestions_db)
    feedback = SqliteFeedbackStore(paths.feedback_db)
    audit = JsonlAuditLog(paths.runs_path)
    return paths, backup, suggestions, feedback, audit


def _seed_run(tmp_path: Path) -> str:
    paths, backup, suggestions, feedback, audit = _stores(tmp_path, "source")
    try:
        run_path = paths.runs_path / "run-1"
        run_path.mkdir(parents=True, exist_ok=True)
        manifest = MigrationManifest(
            run_id="run-1",
            created_at=NOW,
            created_by="alice",
            prompt="Extract summary",
            validated_prompt="Extract summary (validated)",
            script="result = 'script'\n",
            status=RunStatus.PLANNED,
            snapshot_dir=str(run_path),
            prompt_rebuild_allowed=False,
        )
        backup.save_manifest("run-1", manifest)
        (run_path / "script.py").write_text("result = 'script'\n", encoding="utf-8")
        (run_path / "run-1.yaml").write_text("prompt: Extract summary\n", encoding="utf-8")
        (paths.prompts_path).mkdir(parents=True, exist_ok=True)
        (paths.prompts_path / "run-1.yaml").write_text("prompt: Extract summary\n", encoding="utf-8")

        validation_set = ValidationSet(
            run_id="run-1",
            property_name="summary",
            property_type="text",
            shared_ids=["e1"],
            labels={"e1|en": "old"},
            created_at=NOW,
        )
        vstore = ValidationStore(run_path)
        vstore.save_set(validation_set)
        score = ValidationScore(
            run_id="run-1",
            set_version=validation_set.version,
            script_hash="hash",
            property_name="summary",
            metric="accuracy",
            value=1.0,
            judged=1,
            entities=1,
            matched=1,
            created_at=NOW,
        )
        assert score.metric == validation_metric("text")
        vstore.save_score(score)

        audit.append(
            "run-1",
            AuditRecord(
                timestamp=NOW,
                run_id="run-1",
                step=AuditStep.EXECUTE,
                op_kind="execute",
                outcome=AuditOutcome.SUCCESS,
                detail="done",
            ),
        )
        budget = LlmBudget(
            max_cost=1.0,
            max_requests=10,
            price=LlmPrice(model="m", input_per_mtok=0, output_per_mtok=0),
        )
        suggestions.save_pass(
            PredictionPass(
                run_id="run-1",
                status=PredictionAttemptStatus.COMPLETED,
                budget=budget,
                spent=LlmUsage(requests=2, input_tokens=10, output_tokens=5),
                entities_total=1,
                entities_done=1,
                created_at=NOW,
                finished_at=LATER,
            )
        )
        suggestions.add_suggestions(
            [
                Suggestion(
                    run_id="run-1",
                    shared_id="e1",
                    entity_title="Entity One",
                    template_name="Rec",
                    op="update",
                    language="en",
                    property_name="summary",
                    proposed_value=[{"value": "new", "language": "en"}],
                    current_value=[{"value": "old", "language": "en"}],
                    status=SuggestionStatus.PENDING,
                )
            ]
        )
        row_id = suggestions.list_suggestions("run-1")[0].id
        assert row_id is not None
        feedback.save_thread_history(
            PromptThread(
                id="old-thread",
                run_id="run-1",
                original_prompt="Extract summary",
                baseline_prompt="Extract summary",
                created_by="alice",
                created_at=NOW,
                updated_at=LATER,
            ),
            [ChatMessage(role=ChatRole.OPERATOR, text="make it shorter", author="alice", status=ChatPromptStatus.APPLIED)],
            [
                PromptVersion(
                    thread_id="old-thread",
                    run_id="run-1",
                    version_no=1,
                    validated_prompt="Extract summary (validated)",
                    created_by="alice",
                    created_at=LATER,
                )
            ],
        )
        manifest = backup.load_manifest("run-1")
        manifest.prompt_thread_id = "old-thread"
        manifest.prompt_version_id = 1
        backup.save_manifest("run-1", manifest)
        feedback.upsert_pending_feedback(
            FeedbackEntry(
                run_id="run-1",
                suggestion_id=row_id,
                shared_id="e1",
                entity_title="Entity One",
                template_name="Rec",
                language="en",
                property_name="summary",
                op="update",
                created_by="alice",
                created_at=NOW,
                updated_at=NOW,
            )
        )
        suggestions.replace_drift_baseline(
            "run-1",
            [
                DriftBaselineRow(
                    run_id="run-1",
                    shared_id="e1",
                    language="en",
                    edit_date=123,
                    title="Entity One",
                    captured_at=NOW,
                )
            ],
        )
        suggestions.set_drift_state(
            "run-1",
            status=DriftStatus.VALID,
            checked_at=NOW,
            checked_by="alice",
            live_count=1,
        )
        # A pre-import backup must never travel in a review bundle.
        (run_path / "snapshots").mkdir()
        (run_path / "snapshots" / "e1.json").write_text("{}", encoding="utf-8")
        (run_path / "files").mkdir()
        (run_path / "files" / "e1").mkdir()
        (run_path / "files" / "e1" / "f1.bin").write_bytes(b"bytes")

        exported = export_review_bundle(
            URL,
            "run-1",
            paths=paths,
            backup_store=backup,
            suggestion_store=suggestions,
            feedback_store=feedback,
            audit_log=audit,
        )
        return exported.content
    finally:
        feedback.close()
        suggestions.close()


def test_review_bundle_round_trip_restores_review_without_backups(tmp_path: Path) -> None:
    content = _seed_run(tmp_path)
    bundle = parse_review_bundle(content)
    assert bundle.run_id == "run-1"
    assert bundle.manifest.prompt_rebuild_allowed is False
    assert bundle.manifest.snapshot_dir is None
    assert len(bundle.suggestions) == 1
    assert bundle.prediction_pass is not None
    assert bundle.validation_set is not None and bundle.validation_set.shared_ids == ["e1"]
    assert bundle.prompt_thread is not None
    assert [m.text for m in bundle.prompt_thread.messages] == ["make it shorter"]

    target_paths, target_backup, target_suggestions, target_feedback, target_audit = _stores(tmp_path, "target")
    try:
        name = import_review_bundle(
            URL,
            content,
            "bob",
            paths=target_paths,
            backup_store=target_backup,
            suggestion_store=target_suggestions,
            feedback_store=target_feedback,
            audit_log=target_audit,
        )
        assert name == "run-1"
        manifest = target_backup.load_manifest("run-1")
        assert manifest.run_id == "run-1"
        assert manifest.prompt_rebuild_allowed is False
        assert manifest.snapshot_dir == str(target_paths.runs_path / "run-1")
        run_path = target_paths.runs_path / "run-1"
        assert (run_path / "script.py").read_text(encoding="utf-8") == "result = 'script'\n"
        assert (run_path / "run-1.yaml").is_file()
        assert not (run_path / "snapshots").exists()
        assert not (run_path / "files").exists()

        imported_set = ValidationStore(run_path).load_set()
        imported_score = ValidationStore(run_path).load_score()
        assert imported_set is not None and imported_set.run_id == "run-1"
        assert imported_score is not None and imported_score.run_id == "run-1"

        assert target_audit.load("run-1")[0].run_id == "run-1"
        imported_rows = target_suggestions.list_suggestions("run-1")
        assert len(imported_rows) == 1
        assert imported_rows[0].status is SuggestionStatus.PENDING
        assert imported_rows[0].run_id == "run-1"
        assert target_suggestions.get_pass("run-1") is not None
        assert target_suggestions.drift_state("run-1") is not None
        assert len(target_suggestions.drift_baseline("run-1")) == 1

        entries = target_feedback.list_feedback("run-1")
        assert len(entries) == 1
        assert entries[0].suggestion_id == imported_rows[0].id
        assert manifest.prompt_thread_id is not None
        thread = target_feedback.get_thread(manifest.prompt_thread_id)
        assert thread is not None
        assert thread.run_id == "run-1"
        assert [m.text for m in target_feedback.list_messages(thread.id)][-1] == "make it shorter"
    finally:
        target_feedback.close()
        target_suggestions.close()


def test_review_bundle_refuses_other_instance_and_renames_collision(tmp_path: Path) -> None:
    content = _seed_run(tmp_path)
    target_paths, target_backup, target_suggestions, target_feedback, target_audit = _stores(tmp_path, "target")
    try:
        with pytest.raises(ValueError, match="same Uwazi instance"):
            import_review_bundle(
                OTHER_URL,
                content,
                "bob",
                paths=target_paths,
                backup_store=target_backup,
                suggestion_store=target_suggestions,
                feedback_store=target_feedback,
                audit_log=target_audit,
            )
        target_backup.save_manifest(
            "run-1",
            MigrationManifest(
                run_id="run-1",
                created_at=NOW,
                prompt="existing",
                script="",
                status=RunStatus.PLANNED,
            ),
        )
        name = import_review_bundle(
            URL,
            content,
            "bob",
            paths=target_paths,
            backup_store=target_backup,
            suggestion_store=target_suggestions,
            feedback_store=target_feedback,
            audit_log=target_audit,
        )
        assert name == "run-1 copy"
        assert target_backup.load_manifest(name).run_id == name
        assert target_suggestions.list_suggestions(name)[0].run_id == name
    finally:
        target_feedback.close()
        target_suggestions.close()


def test_prompt_rebuild_switch_blocks_rebuild_but_allows_prompt_additions(tmp_path: Path) -> None:
    paths, backup, suggestions, feedback, _audit = _stores(tmp_path, "prompt")
    try:
        backup.save_manifest(
            "run-1",
            MigrationManifest(
                run_id="run-1",
                created_at=NOW,
                prompt="Do it",
                script="result = 1",
                status=RunStatus.PLANNED,
            ),
        )
        assert get_prompt_rebuild_allowed(URL, "run-1", backup_store=backup) is True
        detail = ensure_prompt_thread(URL, "run-1", "alice", paths=paths, backup_store=backup, feedback_store=feedback)
        assert set_prompt_rebuild_allowed(URL, "run-1", False, backup_store=backup) is False
        assert backup.load_manifest("run-1").prompt_rebuild_allowed is False
        assert get_prompt_rebuild_allowed(URL, "run-1", backup_store=backup) is False
        correction = SuggestionCorrection(
            suggestion_id=1,
            shared_id="e1",
            entity_title="Entity One",
            template_name="Rec",
            property_name="summary",
            property_label="Summary",
            current_value="old",
            proposed_value="new",
            evidence="text",
            op="update",
        )
        # Rebuild is disabled, but prompt additions/fixes are still accepted and
        # stay pending in the conversation.
        entry = save_pending_feedback(
            URL,
            "run-1",
            correction,
            "alice",
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert entry.shared_id == "e1"
        added = append_prompt_message(
            URL,
            detail.thread.id,
            ChatMessage(role=ChatRole.OPERATOR, text="exclude drafts", author="alice"),
            paths=paths,
            backup_store=backup,
            feedback_store=feedback,
        )
        assert added.id is not None
        assert added.text == "exclude drafts"
        assert set_prompt_rebuild_allowed(URL, "run-1", True, backup_store=backup) is True
    finally:
        feedback.close()
        suggestions.close()
