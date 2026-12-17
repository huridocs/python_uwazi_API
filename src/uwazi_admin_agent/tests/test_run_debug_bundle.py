"""Isolated tests for the per-run flight-recorder debug bundle (per AGENTS.md).

Pure builder assertions plus the real filesystem/SQLite service collector on a
``tmp_path`` instance. No mocks, no network, no LLM: literal manifests and real
adapters only.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import pytest

from uwazi_admin_agent.adapters.audit_log_adapter import JsonlAuditLog
from uwazi_admin_agent.adapters.backup_store_adapter import FilesystemBackupStore
from uwazi_admin_agent.adapters.sqlite_suggestion_store import SqliteSuggestionStore
from uwazi_admin_agent.adapters.validation_store import ValidationStore
from uwazi_admin_agent.domain.audit_record import AuditOutcome, AuditRecord, AuditStep
from uwazi_admin_agent.domain.drift import DriftStateRow
from uwazi_admin_agent.domain.instance_paths import instance_paths
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmPrice
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus
from uwazi_admin_agent.domain.run_debug_bundle import (
    DEBUG_BUNDLE_SCHEMA,
    build_run_debug_bundle,
    render_run_debug_bundle,
)
from uwazi_admin_agent.domain.suggestion import (
    PredictionAttemptStatus,
    PredictionPass,
    Suggestion,
    SuggestionStatus,
)
from uwazi_admin_agent.domain.validation import ValidationScore, ValidationSet
from uwazi_admin_agent.drivers.web.run_service import get_run_debug_bundle

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
URL = "http://localhost:3000"


def _manifest(run_id: str = "run-1", *, script: str = "print('hello')\n") -> MigrationManifest:
    return MigrationManifest(
        run_id=run_id,
        created_at=NOW,
        prompt="Set the notes property",
        validated_prompt="Set the notes property for the selected entities",
        script=script,
        status=RunStatus.FAILED,
        error="boom",
        error_step="execute",
    )


def _suggestion(run_id: str = "run-1") -> Suggestion:
    return Suggestion(
        run_id=run_id,
        shared_id="entity-1",
        entity_title="Entity One",
        op="update",
        property_name="notes",
        proposed_value=[{"value": "hello"}],
        current_value=[{"value": "old"}],
        match=False,
        status=SuggestionStatus.PENDING,
        created_at=NOW,
    )


def _budget() -> LlmBudget:
    return LlmBudget(
        max_cost=1.0,
        max_requests=10,
        price=LlmPrice(model="test-model", input_per_mtok=0.1, output_per_mtok=0.2),
    )


# --- pure builder ---------------------------------------------------------------


def test_bundle_contains_the_task_and_logs_and_counts_omitted_binaries() -> None:
    audit = AuditRecord(
        timestamp=NOW,
        run_id="run-1",
        step=AuditStep.EXECUTE,
        op_kind="update",
        shared_ids=["entity-1"],
        outcome=AuditOutcome.FAILURE,
        detail="write failed",
    )
    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="print('hello')\n",
        script_exists=True,
        audit_log=[audit],
        worker_log="worker traceback\n",
        prompt_snapshot="prompt: Set the notes property\n",
        suggestion_counts={"subs_total": 1},
        suggestions=[_suggestion()],
        suggestions_total=3,
        drift_state=DriftStateRow(run_id="run-1", status="valid"),
        run_files=["manifest.json", "script.py"],
        snapshot_count=2,
        captured_file_count=1,
        application_version="1.2.3",
        python_version="3.12.0",
    )

    assert payload["bundle"]["schema"] == DEBUG_BUNDLE_SCHEMA
    assert payload["bundle"]["application_version"] == "1.2.3"
    assert payload["manifest"]["error"] == "boom"
    assert payload["script"]["source"] == "print('hello')\n"
    assert payload["script"]["sha256"] == hashlib.sha256(b"print('hello')\n").hexdigest()
    assert payload["audit_log"][0]["op_kind"] == "update"
    assert payload["worker_log"] == "worker traceback\n"
    assert payload["suggestions"]["total"] == 3
    assert [row["shared_id"] for row in payload["suggestions"]["rows"]] == ["entity-1"]
    assert payload["drift"]["state"]["status"] == "valid"
    assert payload["artifacts"]["snapshot_count"] == 2
    assert payload["artifacts"]["captured_file_count"] == 1
    assert payload["artifacts"]["run_files"] == ["manifest.json", "script.py"]
    assert any("snapshots" in note for note in payload["artifacts"]["omitted"])
    assert payload["artifact_errors"] == {}


def test_render_is_valid_utf8_json_with_a_trailing_newline() -> None:
    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="print('héllo')\n",
        script_exists=False,
    )

    rendered = render_run_debug_bundle(payload)

    assert rendered.endswith("\n")
    parsed = json.loads(rendered)
    assert parsed["script"]["source"] == "print('héllo')\n"
    assert parsed["bundle"]["generated_at"] == "2026-01-01T12:00:00+00:00"


# --- service collector (real adapters on tmp_path) -------------------------------


def test_service_bundle_collects_every_persisted_artifact(tmp_path) -> None:
    run_id = "diag-run"
    paths = instance_paths(URL, tmp_path)
    run_dir = paths.runs_path / run_id
    run_dir.mkdir(parents=True)

    backup = FilesystemBackupStore(paths.runs_path)
    backup.save_manifest(run_id, _manifest(run_id, script="print('manifest copy')\n"))
    (run_dir / "script.py").write_text("print('emitted script')\n", encoding="utf-8")
    (run_dir / "worker.log").write_text("worker failed\n", encoding="utf-8")
    (run_dir / f"{run_id}.yaml").write_text("prompt: Set the notes property\n", encoding="utf-8")
    snapshot_dir = run_dir / "snapshots"
    snapshot_dir.mkdir()
    (snapshot_dir / "entity-1.json").write_text("{}", encoding="utf-8")

    JsonlAuditLog(paths.runs_path).append(
        run_id,
        AuditRecord(
            timestamp=NOW,
            run_id=run_id,
            step=AuditStep.EXECUTE,
            op_kind="execute",
            shared_ids=[],
            outcome=AuditOutcome.FAILURE,
            detail="boom",
        ),
    )

    validation = ValidationStore(run_dir)
    validation.save_set(
        ValidationSet(
            run_id=run_id,
            property_name="notes",
            property_type="text",
            shared_ids=["entity-1"],
            labels={"entity-1|en": "hello"},
            created_at=NOW,
        )
    )
    validation.save_score(
        ValidationScore(
            run_id=run_id,
            set_version=1,
            script_hash="abc",
            property_name="notes",
            metric="accuracy",
            value=1.0,
            matched=1,
            judged=1,
            entities=1,
            created_at=NOW,
        )
    )

    store = SqliteSuggestionStore(paths.suggestions_db)
    try:
        store.save_pass(
            PredictionPass(
                run_id=run_id,
                status=PredictionAttemptStatus.COMPLETED,
                budget=_budget(),
                entities_total=1,
                entities_done=1,
            )
        )
        store.add_suggestions([_suggestion(run_id)])
    finally:
        store.close()

    text = get_run_debug_bundle(URL, run_id, paths=paths)
    payload = json.loads(text)

    assert payload["bundle"]["run_id"] == run_id
    assert payload["manifest"]["error"] == "boom"
    assert payload["script"]["source"] == "print('emitted script')\n"
    assert payload["script"]["exists_on_disk"] is True
    assert payload["worker_log"] == "worker failed\n"
    assert payload["prompt_snapshot"] == "prompt: Set the notes property\n"
    assert [record["op_kind"] for record in payload["audit_log"]] == ["execute"]
    assert payload["prediction_pass"]["status"] == "completed"
    assert payload["suggestions"]["total"] == 1
    assert payload["suggestions"]["rows"][0]["shared_id"] == "entity-1"
    assert payload["validation"]["test_set"]["property_name"] == "notes"
    assert payload["validation"]["score"]["value"] == 1.0
    assert payload["artifacts"]["snapshot_count"] == 1
    assert "manifest.json" in payload["artifacts"]["run_files"]
    assert payload["artifact_errors"] == {}


def test_service_bundle_falls_back_to_manifest_script_and_records_corrupt_optional_artifacts(tmp_path) -> None:
    run_id = "partial-run"
    paths = instance_paths(URL, tmp_path)
    run_dir = paths.runs_path / run_id
    run_dir.mkdir(parents=True)
    FilesystemBackupStore(paths.runs_path).save_manifest(run_id, _manifest(run_id, script="print('manifest only')\n"))
    (run_dir / "audit.jsonl").write_text("{not valid json\n", encoding="utf-8")

    payload = json.loads(get_run_debug_bundle(URL, run_id, paths=paths))

    assert payload["script"]["source"] == "print('manifest only')\n"
    assert payload["script"]["exists_on_disk"] is False
    assert payload["worker_log"] is None
    assert payload["audit_log"] == []
    assert "audit_log" in payload["artifact_errors"]
    assert payload["suggestions"]["total"] == 0
    assert payload["suggestions"]["rows"] == []
    assert payload["validation"] == {"test_set": None, "score": None}


def test_service_bundle_raises_when_the_run_has_no_manifest(tmp_path) -> None:
    paths = instance_paths(URL, tmp_path)

    with pytest.raises(FileNotFoundError):
        get_run_debug_bundle(URL, "missing-run", paths=paths)


# --- repetition collapsing ------------------------------------------------------


def test_large_repeating_suggestions_collapse_into_aggregate_groups() -> None:
    base = _suggestion()
    skipped = [
        base.model_copy(
            update={
                "shared_id": f"skip-{index}",
                "op": "skipped",
                "skip_reason": "no_match",
                "property_name": None,
                "proposed_value": "no match",
            }
        )
        for index in range(80)
    ]
    updated = [
        base.model_copy(update={"shared_id": f"upd-{index}", "entity_title": f"Entity {index}"}) for index in range(40)
    ]

    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="",
        script_exists=True,
        suggestions=[*skipped, *updated],
    )

    section = payload["suggestions"]
    assert section["total"] == 120
    collapsed = section["collapsed"]
    assert collapsed["original_rows"] == 120
    assert collapsed["kept_rows"] == 10
    assert collapsed["group_count"] == 2
    assert len(section["rows"]) == 10
    by_count = {group["count"]: group for group in collapsed["groups"]}
    assert by_count[80]["signature"]["op"] == "skipped"
    assert by_count[80]["signature"]["skip_reason"] == "no_match"
    assert len(by_count[80]["sample_shared_ids"]) == 5
    assert by_count[80]["sample_shared_ids"][0] == "skip-0"
    assert by_count[40]["signature"]["op"] == "update"
    assert by_count[40]["sample_shared_ids"][0] == "upd-0"


def test_large_drift_baseline_collapses_to_language_bucket_with_ranges() -> None:
    from uwazi_admin_agent.domain.drift import DriftBaselineRow

    rows = [
        DriftBaselineRow(
            run_id="run-1",
            shared_id=f"entity-{index}",
            language="en",
            edit_date=1000 + index,
            captured_at=NOW,
        )
        for index in range(120)
    ]

    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="",
        script_exists=True,
        drift_baseline=rows,
    )

    drift = payload["drift"]
    assert len(drift["baseline"]) == 5
    collapsed = drift["collapsed"]
    assert collapsed["original_rows"] == 120
    assert collapsed["kept_rows"] == 5
    group = collapsed["groups"][0]
    assert group["count"] == 120
    assert group["language"] == "en"
    assert group["edit_date_min"] == 1000
    assert group["edit_date_max"] == 1119
    assert group["missing_edit_date"] == 0
    assert len(group["sample_shared_ids"]) == 5


def test_repeated_worker_log_lines_collapse_with_counts() -> None:
    lines = []
    for index in range(500):
        if index % 2 == 0:
            lines.append(f"2026-01-01 00:00:{index % 60:02d}.000 | INFO | script query limit={index}")
        else:
            lines.append(f"2026-01-01 00:00:{index % 60:02d}.000 | INFO | script read page={index}")
    log = "\n".join(lines) + "\n"

    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="",
        script_exists=True,
        worker_log=log,
    )

    collapsed = payload["worker_log"]
    assert collapsed is not None
    assert collapsed != log
    assert collapsed.endswith("\n")
    prepared = collapsed.splitlines()
    assert len(prepared) < 20
    assert any("collapsed worker log: kept 6 of 500 lines" in line for line in prepared)
    assert any("collapsed x247" in line and "script query" in line for line in prepared)


def test_unique_worker_log_is_capped_with_a_middle_truncation_marker() -> None:
    def _letters(value: int) -> str:
        return "".join(chr(97 + (value // (26**power)) % 26) for power in (2, 1, 0))

    log = "\n".join(f"distinct worker event token {_letters(index)}" for index in range(1000))

    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="",
        script_exists=True,
        worker_log=log,
    )

    rendered_lines = payload["worker_log"].splitlines()
    assert len(rendered_lines) <= 400
    assert any("truncated middle" in line for line in rendered_lines)
    assert rendered_lines[0] == "distinct worker event token aaa"
    assert rendered_lines[-1] == "distinct worker event token bml"


def test_large_repeating_audit_rows_collapse_into_summary() -> None:
    audit = [
        AuditRecord(
            timestamp=NOW,
            run_id="run-1",
            step=AuditStep.EXECUTE,
            op_kind="update",
            shared_ids=[f"entity-{index}"],
            outcome=AuditOutcome.SUCCESS,
            detail="written",
        )
        for index in range(150)
    ]

    payload = build_run_debug_bundle(
        generated_at=NOW,
        instance_url=URL,
        run_id="run-1",
        manifest=_manifest(),
        script="",
        script_exists=True,
        audit_log=audit,
    )

    assert len(payload["audit_log"]) == 3
    collapsed = payload["audit_log_collapsed"]
    assert collapsed["original_rows"] == 150
    assert collapsed["groups"][0]["count"] == 150
    assert collapsed["groups"][0]["signature"] == {
        "step": "execute",
        "op_kind": "update",
        "outcome": "success",
    }
