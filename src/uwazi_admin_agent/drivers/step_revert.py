"""``uwazi-admin-agent revert`` — the revert step (§2.3, §2.6, Phase 5 driver; Phase 6 verification).

Loads the persisted manifest (populated by ``execute``), builds the live
:class:`Runtime`, and runs :class:`RevertRunUseCase` — the pure
:func:`build_revert_actions` ordering (relationships → modified → deleted →
delete-created-last) is executed via ``save_raw``/``delete_by_shared_id``. The
use case sets ``REVERTED`` on the manifest and audits every restore action.

Phase 6 runs :class:`VerifyRevertUseCase` after the revert and folds the
verification result into the exit code (0 only if reverted AND verified ok).
Run ``uwazi-admin-agent verify`` to re-check on demand.

Not unit-tested (needs a real Uwazi instance); the revert *builder* is covered
by ``test_revert.py`` and the use case by ``test_revert_run_use_case.py``.
"""

from __future__ import annotations

import asyncio

from loguru import logger

from uwazi_admin_agent.domain.revert_gate import RevertRefusedError
from uwazi_admin_agent.drivers.runtime import build_runtime
from uwazi_admin_agent.drivers.web.run_service.drift import _template_id_resolver as _drift_template_resolver
from uwazi_admin_agent.drivers.web.run_service.wiring import build_suggestion_store
from uwazi_admin_agent.use_cases import drift_service


def run_revert(run_name: str) -> int:
    """Revert ``run_name`` and verify the restore; return an exit code."""
    return asyncio.run(_run_revert_async(run_name))


async def _run_revert_async(run_name: str) -> int:
    runtime = build_runtime()
    use_case = runtime.revert_use_case  # already wired with the audit log

    logger.info("revert: run={}", run_name)
    try:
        await use_case.revert(run_name)
    except RevertRefusedError as exc:
        print(f"revert: run={run_name} refused: {exc}", flush=True)
        return 1
    # Re-capture the drift baseline: the restore wrote Uwazi (and re-created the
    # deleted entities under fresh ids), so the review page's next drift check
    # must compare against the state this revert left, not the pre-revert one.
    manifest = runtime.backup_store.load_manifest(run_name)
    restored = set(manifest.reverted_shared_ids)
    restored.update(entry.restored_shared_id for entry in manifest.deleted if entry.restored_shared_id)
    try:
        await asyncio.to_thread(
            drift_service.refresh_baseline_after_run,
            build_suggestion_store(runtime.url),
            runtime.drift_probe,
            _drift_template_resolver(runtime),
            run_name,
            restored,
        )
    except Exception as exc:  # noqa: BLE001 — the restore landed; bookkeeping must not fail it
        logger.warning("post-revert drift baseline sync failed for {}: {}", run_name, exc)

    manifest = runtime.backup_store.load_manifest(run_name)
    print(f"revert: run={run_name} status={manifest.status.value}")
    print(
        f"  modified={len(manifest.modified)} deleted={len(manifest.deleted)} "
        f"created={len(manifest.created)} rewired={len(manifest.rewired)} "
        f"deleted_files={len(manifest.deleted_files)}"
    )
    if manifest.deleted_files:
        deduped = sum(1 for r in manifest.deleted_files if r.source == "dedupe")
        note = (
            "re-created its duplicate copies (correct undo of a dedupe cleanup; fresh file ids)"
            if deduped
            else "(fresh file ids; old storage URLs stay dead)"
        )
        print(f"  restored {len(manifest.deleted_files)} deleted file(s) by re-upload {note}")

    reverted = manifest.status.value == "reverted"
    if not reverted:
        return 1

    verification = await runtime.verify_use_case.verify(run_name)
    print(
        f"  verify: ok={verification.ok} checked={verification.checked} "
        f"mismatches={len(verification.mismatches)} file_gaps={len(verification.file_gaps)} "
        f"relationship_gaps={len(verification.relationship_gaps)}"
    )
    for m in verification.mismatches:
        print(f"    - {m.shared_id} ({m.kind}): expected={m.expected!r} actual={m.actual!r}")
    for g in verification.file_gaps:
        print(f"    - {g.shared_id} (file {g.gap}): {g.kind} {g.originalname!r}")
    for g in verification.relationship_gaps:
        print(f"    - {g.shared_id} (relationship {g.gap}): {g.from_shared_id} -> {g.to_shared_id} type={g.relation_type}")
    return 0 if verification.ok else 1
