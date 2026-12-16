"""Real executable invariants: isolation, lifecycle, provenance, parity, worker state.

Every test seeds its own disposable world and asserts a contract against live
Uwazi + the production service layer. Deterministic scripts exercise planning,
apply, sync, revert and the debug bundle without LLM spend; the live-model
tolerance scenarios live in ``test_real_model_tolerance_e2e.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest

from uwazi_admin_agent.domain.suggestion import PredictionAttemptStatus, SuggestionFilter
from uwazi_admin_agent.domain.task_import import parse_tasks_csv
from uwazi_admin_agent.domain.task_scope import TaskScopeConfig
from uwazi_admin_agent.domain.validation import ValidationConfig
from uwazi_admin_agent.drivers.web import operation_gate
from uwazi_admin_agent.drivers.web.run_service import (
    ApplyRefusedError,
    TaskRequest,
    build_validation_set,
    current_pass,
    evaluate_run,
    export_tasks_csv,
    get_operation_rows,
    get_run_debug_bundle,
    run_task_in_worker,
    task_scope_to_dict,
)
from uwazi_admin_agent.tests.e2e_support import update_script
from uwazi_admin_agent.tests.real_support import check_suite_budget
from uwazi_admin_agent.tests.scenario_lab import LabConfig, ScenarioLab
from uwazi_admin_agent.use_cases.generate_predictions_use_case import PredictionPassError
from uwazi_admin_agent.use_cases.pass_memory import (
    configure_pass_memory_budget,
    current_rss_mb,
    pass_memory_limit_mb,
    reset_pass_memory_budget,
)
from uwazi_api.testing.e2e_guard import require_local_e2e_target

pytestmark = [pytest.mark.e2e, pytest.mark.real]


@pytest.fixture(autouse=True)
def _live_guard() -> None:
    config = LabConfig.from_env()
    require_local_e2e_target(config.url)
    check_suite_budget()


def _plain(value: object) -> object:
    """The scalar inside Uwazi's ``[{"value": ...}]`` metadata envelope (tests only)."""
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return value[0].get("value")
    if isinstance(value, dict):
        return value.get("value")
    return value


def test_holdout_ids_and_measured_values_never_reach_the_production_table() -> None:
    """Holdout entities are absent from production rows and the measured value is hidden."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("holdout") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        labeled = [
            world.add_entity(
                title=f"{world.namespace}_holdout_candidate_{index}",
                metadata={notes: f"notes-{index}", summary: f"frozen-label-{index}"},
            )
            for index in range(3)
        ]
        unlabeled = [
            world.add_entity(title=f"{world.namespace}_production_{index}", metadata={notes: f"notes-{index}"})
            for index in range(2)
        ]
        all_ids = [*labeled, *unlabeled]
        run_id = world.next_run_id("holdout")
        world.register_run(run_id)

        validation_config = ValidationConfig(
            mode="automatic",
            property_name=summary,
            property_type="text",
            template_names=[info.template_name],
            sample_size=2,
            language=world.default_language,
        )
        validation_box: dict[str, object] = {}

        def freeze() -> None:
            frozen = asyncio.run(build_validation_set(world.url, run_id, validation_config, world.user, world.password))
            assert frozen is not None, "the validation set sampled no entity"
            validation_box["set"] = frozen

        # The script reads the measured property from the row and proposes what it
        # found. If the read guard leaks, production rows contain the stored value;
        # if the holdout leaks, holdout entities appear as production work.
        script = (
            "rows = query_entities_full(\n"
            f"    mode='by_template', template_name={info.template_name!r},\n"
            f"    language={world.default_language!r}, limit=500)\n"
            "updates = []\n"
            "for row in rows:\n"
            "    metadata = row.get('metadata') or {}\n"
            f"    value = metadata.get({summary!r}) or 'hidden-missing'\n"
            "    updates.append({\n"
            "        'shared_id': row['shared_id'],\n"
            "        'template_name': row.get('template_name') or " + repr(info.template_name) + ",\n"
            f"        'language': {world.default_language!r},\n"
            f"        'metadata': {{{summary!r}: value}},\n"
            "    })\n"
            f"update_entities(updates, language={world.default_language!r})\n"
            "result = f'proposed {{len(updates)}} measured values'\n"
        )
        world.late_seed_run(run_id, script, plan_kind="changes", before_scan=freeze)

        frozen = validation_box["set"]
        holdout = set(getattr(frozen, "shared_ids"))
        assert len(holdout) == 2
        production = world.suggestions(run_id)
        production_ids = {row.shared_id for row in production}
        assert production_ids == set(all_ids) - holdout
        assert not (production_ids & holdout)
        for row in production:
            assert row.proposed_value == "hidden-missing", (
                f"the measured property value reached a production proposal for {row.shared_id}: {row.proposed_value!r}"
            )

        production_before_eval = {(row.shared_id, row.language, row.property_name, row.proposed_value) for row in production}
        score = asyncio.run(evaluate_run(world.url, run_id, world.user, world.password))
        assert score is not None
        validation_rows = [row for row in world.suggestions(run_id) if row.is_validation]
        assert validation_rows, "the scoring pass recorded no validation rows"
        assert {row.shared_id for row in validation_rows}.issubset(holdout)
        assert {
            (row.shared_id, row.language, row.property_name, row.proposed_value)
            for row in world.suggestions(run_id)
            if not row.is_validation
        } == production_before_eval
        score_again = asyncio.run(evaluate_run(world.url, run_id, world.user, world.password))
        assert score_again is not None and score_again.value == score.value


def test_write_lifecycle_apply_sync_revert_reapply_is_exact_and_idempotent() -> None:
    """A concurrent edit blocks preflight; sync, apply, revert and reapply stay exact."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("lifecycle") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        shared_id = world.add_entity(
            title=f"{world.namespace}_lifecycle",
            metadata={notes: "original", summary: "untouched"},
        )
        run_id = world.new_run(
            update_script(info.template_name, [shared_id], world.default_language, "planned-value", property_name=notes),
            label="lifecycle",
        )
        rows = world.suggestions(run_id)
        assert len(rows) == 1
        assert _plain(rows[0].current_value) == "original"
        assert rows[0].proposed_value == "planned-value"

        world.external_update(shared_id, notes, "human-edit")
        blocked = world.preflight(run_id, rows)
        assert not blocked.ok, "preflight ignored a concurrent external edit"
        assert [(issue.shared_id, issue.kind) for issue in blocked.issues] == [(shared_id, "changed")]

        result = world.update_table(run_id)
        assert result is not None
        refreshed = world.suggestions(run_id)
        assert len(refreshed) == 1
        assert _plain(refreshed[0].current_value) == "human-edit"
        assert world.preflight(run_id, refreshed).ok

        world.apply(run_id)
        raw = world.raw(shared_id) or {}
        assert raw["metadata"][notes][0]["value"] == "planned-value"
        assert raw["metadata"][summary][0]["value"] == "untouched"

        before_second_apply = world.raw(shared_id)
        with pytest.raises(ApplyRefusedError):
            world.apply(run_id)
        assert world.raw(shared_id) == before_second_apply

        world.revert(run_id)
        raw = world.raw(shared_id) or {}
        assert raw["metadata"][notes][0]["value"] == "human-edit", "revert must restore the value present at apply time"
        assert raw["metadata"][summary][0]["value"] == "untouched"

        world.apply(run_id)
        raw = world.raw(shared_id) or {}
        assert raw["metadata"][notes][0]["value"] == "planned-value"
        world.revert(run_id)
        raw = world.raw(shared_id) or {}
        assert raw["metadata"][notes][0]["value"] == "human-edit"


def test_write_lifecycle_create_delete_files_and_publish_state_revert_exactly() -> None:
    """Create, delete-with-file and publish-state writes revert to the exact pre-run world."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("lifecycle_files") as world:
        info = world.create_text_template(("notes",))
        notes = info.name_of("notes")
        victim = world.add_entity(
            title=f"{world.namespace}_victim",
            metadata={notes: "victim-original"},
            files=[world.pdf_upload(filename=f"{world.namespace}_victim.pdf")],
        )
        keeper = world.add_entity(title=f"{world.namespace}_keeper", metadata={notes: "keeper-original"})
        world.client.entities.publish_entities([keeper])
        keeper_before = world.snapshot([keeper])
        victim_raw_before = world.raw(victim) or {}
        victim_bytes = world.wait_for_document_bytes(victim)
        assert victim_bytes, "the seeded victim has no downloadable document"
        created_title = f"{world.namespace}_created"
        script = (
            f"delete_entities({[victim]!r})\n"
            f"create_entities([{{'title': {created_title!r}, 'template_name': {info.template_name!r}, "
            f"'language': {world.default_language!r}, 'metadata': {{{notes!r}: 'created-value'}}}}], "
            f"language={world.default_language!r})\n"
            f"update_entities([{{'shared_id': {keeper!r}, 'template_name': {info.template_name!r}, "
            f"'language': {world.default_language!r}, 'metadata': {{{notes!r}: 'keeper-changed'}}}}], "
            f"language={world.default_language!r})\n"
            f"unpublish_entities([{keeper!r}])\n"
            "result = 'deleted victim, created one, updated and unpublished keeper'\n"
        )
        run_id = world.new_run(script, label="lifecycle-files")
        world.apply(run_id)

        manifest_after = world.manifest(run_id)
        assert world.raw(victim) is None
        assert manifest_after.deleted and manifest_after.created
        created_id = manifest_after.created[0].shared_id
        assert world.raw(created_id) is not None
        assert (world.raw(keeper) or {})["metadata"][notes][0]["value"] == "keeper-changed"

        world.revert(run_id)
        manifest_after = world.manifest(run_id)
        restored_id = manifest_after.deleted[0].restored_shared_id
        assert restored_id is not None and restored_id != victim
        restored_raw = world.raw(restored_id) or {}
        assert restored_raw.get("title") == victim_raw_before.get("title")
        assert restored_raw.get("metadata") == victim_raw_before.get("metadata")
        restored_bytes = world.wait_for_document_bytes(restored_id)
        assert restored_bytes == victim_bytes, "revert did not restore the deleted entity's file bytes"
        assert world.raw(created_id) is None, "revert did not delete the entity the run created"
        world.assert_matches(keeper_before)


def test_cross_layer_parity_provenance_debug_bundle_and_task_export_round_trip() -> None:
    """Dry-run proposal, apply, revert, export/import and the bundle agree on one task."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("parity") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        shared_id = world.add_entity(title=f"{world.namespace}_parity", metadata={notes: "before"})
        before = world.snapshot()

        script = (
            f"update_entities([\n"
            f"    {{\n"
            f"        'shared_id': {shared_id!r},\n"
            f"        'template_name': {info.template_name!r},\n"
            f"        'language': {world.default_language!r},\n"
            f"        'metadata': {{{notes!r}: 'after'}},\n"
            f"        'context': 'paragraph 14: the exact source span',\n"
            f"        'basis': [{notes!r}],\n"
            f"    }}\n"
            f"], language={world.default_language!r})\n"
            "result = 'provenance parity check'\n"
        )
        run_id = world.new_run(script, label="parity", prompt="set notes to after with source provenance")
        rows = world.suggestions(run_id)
        assert len(rows) == 1
        row = rows[0]
        assert row.proposed_value == "after"
        assert _plain(row.current_value) == "before"
        assert row.context == "paragraph 14: the exact source span"
        assert notes in row.basis

        world.apply(run_id)
        assert (world.raw(shared_id) or {})["metadata"][notes][0]["value"] == row.proposed_value

        bundle = json.loads(get_run_debug_bundle(world.url, run_id))
        assert bundle["script"]["source"] == script
        assert bundle["script"]["sha256"] == hashlib.sha256(script.encode("utf-8")).hexdigest()
        assert bundle["manifest"]["prompt"] == "set notes to after with source provenance"
        assert bundle["manifest"]["applied_writes"], "the applied write is missing from the manifest"
        assert bundle["audit_log"], "the apply audit trail is missing from the bundle"
        assert any(
            item["shared_id"] == shared_id and item["context"] == "paragraph 14: the exact source span"
            for item in bundle["suggestions"]["rows"]
        )

        exported = export_tasks_csv(world.url, [run_id])
        imported = parse_tasks_csv(exported)
        assert imported.ok, imported.error
        assert [task.run_id for task in imported.tasks] == [run_id]
        restored_task = imported.tasks[0]
        assert restored_task.prompt == "set notes to after with source provenance"

        world.revert(run_id)
        world.assert_matches(before)


def _child_task_worker_pids() -> list[int]:
    """PIDs of task_worker child processes started by this pytest process."""
    own = os.getpid()
    found: list[int] = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            after = stat.rsplit(")", 1)[1].split()
            if int(after[1]) != own:
                continue
            cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="ignore")
            if "task_worker" in cmdline:
                found.append(int(entry.name))
        except (OSError, IndexError, ValueError):
            continue
    return found


def test_script_error_marks_every_remaining_scoped_entity_as_not_processed() -> None:
    """A script crash after a partial write still lists every scoped entity in review."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("script_crash") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        entities = [
            world.add_entity(
                title=f"{world.namespace}_crash_{index}",
                metadata={notes: f"original-{index}"},
            )
            for index in range(4)
        ]
        task_scope = TaskScopeConfig(
            mode="all",
            template_names=[info.template_name],
            target_property=summary,
            property_type="text",
            language=world.default_language,
        )
        first = entities[0]
        script = (
            "update_entities([\n"
            f"    {{'shared_id': {first!r}, 'template_name': {info.template_name!r}, "
            f"'language': {world.default_language!r}, 'metadata': {{{notes!r}: 'partial-value'}}}}\n"
            f"], language={world.default_language!r})\n"
            "raise RuntimeError('simulated script crash midway through the task')\n"
        )
        run_id = world.next_run_id("crash")
        with pytest.raises(PredictionPassError) as excinfo:
            world.seed_run(run_id, script, task_scope=task_scope_to_dict(task_scope))
        assert "simulated script crash" in str(excinfo.value)

        rows = world.suggestions(run_id)
        by_id: dict[str, list] = {}
        for row in rows:
            by_id.setdefault(row.shared_id, []).append(row)
        assert set(by_id) == set(entities), (
            f"the crashed pass hid scoped entities from the review table: "
            f"missing={sorted(set(entities) - set(by_id))}, rows={rows}"
        )
        assert any(row.op == "update" and row.proposed_value == "partial-value" for row in by_id[first])
        for shared_id in entities[1:]:
            unprocessed = [row for row in by_id[shared_id] if row.skip_reason == "pass_error"]
            assert unprocessed, f"scoped entity {shared_id} has no not-processed row: {by_id[shared_id]}"
            assert all(row.op == "skipped" and "simulated script crash" in str(row.proposed_value) for row in unprocessed)

        operation_rows, total = get_operation_rows(world.url, run_id, SuggestionFilter(limit=100))
        assert total == len(entities)
        assert {row.shared_id for row in operation_rows} == set(entities)
        pass_row = current_pass(world.url, run_id)
        assert pass_row is not None and pass_row.status is PredictionAttemptStatus.FAILED


def test_runaway_memory_script_aborts_at_the_pass_ceiling_without_oom() -> None:
    """A script that grows its own memory without guarded helpers is aborted cleanly."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("memory_ceiling") as world:
        info = world.create_text_template(("notes", "summary"))
        notes = info.name_of("notes")
        summary = info.name_of("summary")
        entities = [
            world.add_entity(
                title=f"{world.namespace}_memory_{index}",
                metadata={notes: f"original-{index}"},
            )
            for index in range(4)
        ]
        first = entities[0]
        task_scope = TaskScopeConfig(
            mode="all",
            template_names=[info.template_name],
            target_property=summary,
            property_type="text",
            language=world.default_language,
        )
        baseline = current_rss_mb()
        growth_mb = 32
        configure_pass_memory_budget(baseline_mb=baseline, growth_mb=growth_mb)
        limit = pass_memory_limit_mb()
        peak = {"rss": baseline}
        stop = threading.Event()

        def sample_rss() -> None:
            while not stop.wait(0.05):
                rss = current_rss_mb()
                if rss > peak["rss"]:
                    peak["rss"] = rss

        sampler = threading.Thread(target=sample_rss, name="real-memory-sample", daemon=True)
        sampler.start()
        try:
            script = (
                "update_entities([\n"
                f"    {{'shared_id': {first!r}, 'template_name': {info.template_name!r}, "
                f"'language': {world.default_language!r}, 'metadata': {{{notes!r}: 'partial-before-oom'}}}}\n"
                f"], language={world.default_language!r})\n"
                "chunks = []\n"
                "for index in range(128):\n"
                "    block = bytearray(1024 * 1024)\n"
                "    for offset in range(0, 1024 * 1024, 4096):\n"
                "        block[offset] = 1\n"
                "    chunks.append(block)\n"
                "    for spin in range(500000):\n"
                "        pass\n"
                "result = 'unreachable'\n"
            )
            run_id = world.new_run(
                script,
                label="memory-ceiling",
                prompt="grow memory like a runaway script",
                task_scope=task_scope_to_dict(task_scope),
            )
        finally:
            stop.set()
            sampler.join(timeout=2)
            reset_pass_memory_budget()

        pass_row = current_pass(world.url, run_id)
        assert pass_row is not None
        assert pass_row.status is PredictionAttemptStatus.ABORTED, (
            f"expected a clean memory abort, got {pass_row.status} error={pass_row.error!r}"
        )
        assert pass_row.error and "memory ceiling" in pass_row.error.lower(), pass_row.error
        assert peak["rss"] - baseline < 112, (
            f"the runaway script was allowed to allocate too far past the {limit} MB ceiling: "
            f"baseline={baseline:.0f} MB peak={peak['rss']:.0f} MB"
        )

        rows = world.suggestions(run_id)
        by_id: dict[str, list] = {}
        for row in rows:
            by_id.setdefault(row.shared_id, []).append(row)
        assert set(by_id) == set(entities), (
            f"memory-aborted pass hid scoped entities: missing={sorted(set(entities) - set(by_id))}"
        )
        assert any(row.op == "update" and row.proposed_value == "partial-before-oom" for row in by_id[first])
        for shared_id in entities[1:]:
            unprocessed = [row for row in by_id[shared_id] if row.skip_reason == "memory_limit_exceeded"]
            assert unprocessed, f"scoped entity {shared_id} has no memory-exclusion row: {by_id[shared_id]}"
            assert all(row.op == "skipped" and "memory ceiling" in str(row.proposed_value).lower() for row in unprocessed)

        operation_rows, total = get_operation_rows(world.url, run_id, SuggestionFilter(limit=100))
        assert total == len(entities)
        assert {row.shared_id for row in operation_rows} == set(entities)
        for index, shared_id in enumerate(entities[1:], start=1):
            metadata = (world.raw(shared_id) or {}).get("metadata") or {}
            assert metadata.get(notes, [{}])[0].get("value") == f"original-{index}"


def test_worker_claim_state_and_cancellation_leave_no_orphan_worker() -> None:
    """Claims are exclusive and releasing/cancelling a real worker leaves no child behind."""
    lab = ScenarioLab(LabConfig.from_env())
    with lab.world("worker_state") as world:
        run_id = world.next_run_id("claim")
        assert operation_gate.try_claim_run(world.url, run_id, "creating", user="tester") is True
        assert operation_gate.try_claim_run(world.url, run_id, "creating", user="tester") is False
        operation_gate.set_claim_note(world.url, run_id, "LLM is writing the script…")
        claim = operation_gate.run_claim(world.url, run_id)
        assert claim is not None and claim.kind == "creating" and claim.note == "LLM is writing the script…"
        operation_gate.release_run(world.url, run_id, "creating")
        assert operation_gate.run_claim(world.url, run_id) is None

        cancelled_id = world.next_run_id("cancel")
        world.register_run(cancelled_id)
        request = TaskRequest(
            url=world.url,
            name=cancelled_id,
            prompt="Fill notes for every entity in the scenario template, then verify the result.",
            user=world.user,
            password=world.password,
        )

        async def cancel_the_worker() -> tuple[list[int], list[int]]:
            task = asyncio.create_task(run_task_in_worker(request, on_stage=lambda _stage: None))
            deadline = time.monotonic() + 15.0
            spawned: list[int] = []
            while time.monotonic() < deadline:
                spawned = _child_task_worker_pids()
                if spawned:
                    break
                if task.done():
                    raise AssertionError("worker finished before the cancellation scenario could observe it")
                await asyncio.sleep(0.05)
            assert spawned, "the task worker process never started"
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            # The parent terminates and reaps the child before cancelling back.
            cleanup_deadline = time.monotonic() + 15.0
            while time.monotonic() < cleanup_deadline:
                remaining = _child_task_worker_pids()
                if not remaining:
                    return spawned, []
                await asyncio.sleep(0.1)
            return spawned, _child_task_worker_pids()

        spawned, remaining = asyncio.run(cancel_the_worker())
        assert spawned and not remaining, f"cancelled worker left orphan process(es): {remaining}"
        assert current_pass(world.url, cancelled_id) is None
