"""Web driver module split out of the original ``run_service`` (behavior preserved)."""

from __future__ import annotations

import asyncio
import shutil
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

import yaml
from loguru import logger

from uwazi_admin_agent.adapters.script_emitter import emit_generated_script
from uwazi_admin_agent.configuration import (
    DUMMY_LANGUAGE,
    TRANSIENT_RETRY_BASE_SECONDS,
)
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.generated_script import GeneratedScript
from uwazi_admin_agent.domain.generation_outcome import plan_failure_outcome
from uwazi_admin_agent.domain.llm_budget import LlmBudget
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus, can_plan_run
from uwazi_admin_agent.domain.plan_intent import PlanOutcome
from uwazi_admin_agent.domain.prompt_chat import build_final_prompt_from_chat
from uwazi_admin_agent.domain.prompt_revision import (
    is_script_rejection,
    prompt_with_previous_script,
    repair_request,
    script_rejection_request,
)
from uwazi_admin_agent.domain.review_refresh import (
    ReconciliationSummary,
)
from uwazi_admin_agent.domain.run_name import validate_run_name
from uwazi_admin_agent.domain.script_llm import ScriptLlmConfig
from uwazi_admin_agent.domain.suggestion import (
    DISPLAY_ONLY_OPS,
    INFO_OP,
    MATCHED_OP,
    SKIPPED_OP,
    SuggestionFilter,
)
from uwazi_admin_agent.domain.task_scope import TASK_SCOPE_FILTER, TaskScopeConfig
from uwazi_admin_agent.domain.transient_errors import (
    is_script_timeout,
    is_transient_error,
    transient_failure_message,
)
from uwazi_admin_agent.drivers.runtime import build_backup_store, build_runtime
from uwazi_admin_agent.use_cases.generate_predictions_use_case import (
    GeneratePredictionsUseCase,
    PredictionPassError,
)
from uwazi_admin_agent.use_cases.generate_script_use_case import GenerateScriptUseCase
from uwazi_admin_agent.use_cases.generation_stages import (
    STAGE_PLANNING,
    STAGE_REPAIR,
    STAGE_SAVING,
)
from uwazi_admin_agent.use_cases.pass_memory import PassMemoryWatchdog, rss_report
from uwazi_admin_agent.use_cases.task_scope import (
    TaskScopeDiagnostics,
    describe_empty_task_scope,
    resolve_task_scope,
)

from .drift import refresh_baseline_after_run
from .models import GenerateError, GenerationIncomplete, TableUpdateResult
from .scope import (
    compile_task_scope,
    processing_scope_for_run,
    task_scope_from_dict,
    task_scope_to_dict,
)
from .script_llm import script_llm_runtime
from .wiring import _paths, _script_caps_budget, build_feedback_store, build_suggestion_store, read_run_script


async def _generate_repair(
    use_case: GenerateScriptUseCase,
    request: str,
    on_stage: Callable[[str], None] | None,
) -> GeneratedScript | None:
    """One authoring turn for a repair request, bounded by the memory watchdog."""
    if on_stage is not None:
        on_stage(STAGE_REPAIR)
    watchdog = PassMemoryWatchdog().start()
    try:
        return await use_case.execute(request, on_stage=on_stage)
    except Exception as exc:  # noqa: BLE001 — a failed repair keeps the original crash
        logger.warning("script repair round failed: {}", exc)
        return None
    finally:
        watchdog.stop()


def _static_rejection(code: str) -> str | None:
    """The safety gate's source rejection for ``code``, if any (pure).

    Mirrors :func:`uwazi_admin_agent.use_cases.script_exec_namespace.namespace.run_script_sync`:
    the same two gates, in the same order. Used to re-check a repaired script
    BEFORE spending a planning pass on it.
    """
    from uwazi_admin_agent.use_cases.script_safety import (
        llm_batching_problem,
        materialisation_problem,
        validate_script_source,
    )

    return validate_script_source(code) or materialisation_problem(code) or llm_batching_problem(code)


async def _repair_failed_plan(
    use_case: GenerateScriptUseCase,
    *,
    prompt: str,
    failed_script: str,
    error: str,
    plan_kind: str | None,
    on_stage: Callable[[str], None] | None,
) -> GeneratedScript | None:
    """ONE bounded repair round for a freshly generated script that failed to plan.

    The traceback is re-opened as the authoring turn's user prompt. A runtime
    CRASH (the model wrote a helper or attribute that does not exist) uses
    :func:`script_repair_request`; a safety-gate REJECTION uses
    :func:`script_rejection_request`, which says the offending shape must be
    replaced (stream the scope with ``for_each_entity``, batch LLM work with
    ``llm_map``, bound a reference lookup) instead of patching a typo that does
    not exist.

    Returns the corrected script, or ``None`` when the repair turn itself fails.
    A rejection is deterministic and checkable without running anything: a
    repaired script the gate still refuses gets ONE more rejection-specific
    turn (a partial fix otherwise spent a planning pass only to fail the same
    way). The caller re-plans the corrected source with ``script_override``; a
    repaired script that crashes again does NOT loop — the caller keeps the
    original failure as the run's failure and the operator's Retry stays the
    escape hatch.
    """
    rejected = is_script_rejection(error)
    repaired = await _generate_repair(
        use_case,
        repair_request(prompt, failed_script, error, plan_kind),
        on_stage,
    )
    if repaired is None or not rejected:
        return repaired
    still_rejected = _static_rejection(repaired.python_code)
    if still_rejected is None:
        return repaired
    logger.warning("script repair still rejected: {}", still_rejected)
    return await _generate_repair(
        use_case,
        script_rejection_request(prompt, repaired.python_code, still_rejected, plan_kind),
        on_stage,
    )


def _config_dict(validation_config: Any | None) -> dict[str, Any] | None:
    """The wizard's test-set recipe as plain data for the manifest (pure).

    A plain dict keeps ``domain.manifest`` free of an import edge into the
    validation scoring chain (``domain.metadata_diff`` → ``manifest``).
    """
    if validation_config is None:
        return None
    dump = getattr(validation_config, "model_dump", None)
    return dump(mode="json") if callable(dump) else None


async def create_and_generate(
    url: str,
    name: str,
    prompt: str,
    user: str,
    password: str,
    validated_prompt: str | None = None,
    budget: LlmBudget | None = None,
    on_stage: Callable[[str], None] | None = None,
    validation_config: Any | None = None,
    entity_dates: EntityDateScope | None = None,
    script_llm: ScriptLlmConfig | None = None,
    task_scope: TaskScopeConfig | None = None,
    prompt_rebuild_allowed: bool = True,
) -> None:
    """Run the WHOLE task creation under one memory watchdog.

    The generation turn, the validation-set build, the planning pass and the
    scoring pass each allocate; a run reached 14+ GB in a phase that a
    per-phase wrapper did not cover. This outer watchdog covers ALL of them
    (the inner ones stay for their own tighter scopes): above the ceiling the
    worker thread is interrupted and the creation fails cleanly, with the
    abort recorded, instead of growing until the host OOM killer arrives.
    """
    name = validate_run_name(name)
    run_path = _paths(url).runs_path / name
    is_new_task = not (run_path / "manifest.json").exists()
    started = time.monotonic()
    watchdog = PassMemoryWatchdog().start()
    try:
        await _create_and_generate(
            url,
            name,
            prompt,
            user,
            password,
            validated_prompt,
            budget,
            on_stage=on_stage,
            validation_config=validation_config,
            entity_dates=entity_dates,
            script_llm=script_llm,
            task_scope=task_scope,
            prompt_rebuild_allowed=prompt_rebuild_allowed,
        )
    finally:
        watchdog.stop()
        if is_new_task:
            _stamp_creation_duration(url, name, time.monotonic() - started)
        rss_report("task creation finished")


def _stamp_creation_duration(url: str, name: str, seconds: float) -> None:
    """Persist the measured task-creation time on a newly created manifest.

    Runs in the outer ``finally`` so every terminal path (success, incomplete
    table, generation failure) records how long creation took. A task that
    failed before its manifest was written has nothing to stamp.
    """
    try:
        store = build_backup_store(url)
        manifest = store.load_manifest(name)
        manifest.creation_duration_seconds = round(max(0.0, float(seconds)), 3)
        store.save_manifest(name, manifest)
    except FileNotFoundError:
        return
    except Exception as exc:  # noqa: BLE001 — timing must never change the task outcome
        logger.warning("could not record creation time for run {}: {}", name, exc)


async def _create_and_generate(
    url: str,
    name: str,
    prompt: str,
    user: str,
    password: str,
    validated_prompt: str | None = None,
    budget: LlmBudget | None = None,
    on_stage: Callable[[str], None] | None = None,
    validation_config: Any | None = None,
    entity_dates: EntityDateScope | None = None,
    script_llm: ScriptLlmConfig | None = None,
    task_scope: TaskScopeConfig | None = None,
    prompt_rebuild_allowed: bool = True,
) -> None:
    """Write the prompt + active-run pointer, then generate the script + the table.

    ``prompt`` is the operator's original request; ``validated_prompt`` (when
    given) is the final, validated prompt actually sent to the generation LLM.
    ``budget`` is the operator-approved cap on the generated script's own
    llm_complete/llm_map calls (the wizard's caps step); it governs the
    automatic planning pass that fills the review table. On generation failure
    the manifest is persisted with ``status=GENERATION_FAILED`` (the prompt
    yaml stays on disk for retry) and :class:`GenerateError` is raised so the
    caller shows a short toast; the full detail lives on the manifest. A
    planning pass that fails AFTER recording rows instead raises
    :class:`GenerationIncomplete` and leaves the run ``planned``: the kept rows
    are a reviewable table, so it must not be reported as a failed generation.
    A temporary upstream failure (Uwazi/model 5xx, a timeout) is retried instead
    of being attributed to the generated script.

    ``name`` is validated BEFORE anything is written: it becomes the run's
    folder name, so a separator in it would write into another run's tree — or
    another instance's tree, whose slug is derivable from its URL.

    ``on_stage`` (optional) receives a short operator-facing sentence as the
    work moves (reading the schema, authoring the extractor, running the
    benchmark, writing the script, planning the table). The web driver turns it
    into the run row's live status caption.
    """
    name = validate_run_name(name)
    # A run folder that already holds a manifest IS a task the operator can see.
    # Generating into it would overwrite that run's script and manifest without
    # adding anything to the table — which made a repeated generation look like
    # "the second task was never created". The retry path deletes the failed run
    # before calling here, so it is unaffected. The ONE exception is a prompt-only
    # imported task: planning it replaces ``NOT_PLANNED`` in place, and the
    # stored prompt is the source of truth (never a caller's copy).
    created_by: str | None = user
    prompt_thread_id: str | None = None
    prompt_version_id: int | None = None
    existing = _paths(url).runs_path / name / "manifest.json"
    if existing.exists():
        try:
            pending = build_backup_store(url).load_manifest(name)
        except Exception as exc:  # noqa: BLE001 — a broken manifest is not planable
            raise GenerateError(f"A run named {name!r} already exists and its manifest could not be read.") from exc
        if not can_plan_run(pending.status):
            raise GenerateError(f"A run named {name!r} already exists — pick another name.")
        prompt = pending.prompt
        validated_prompt = pending.validated_prompt
        # Planning an existing (e.g. imported) task does not make the planner its
        # creator: carry the recorded author forward (None for legacy runs).
        created_by = pending.created_by
        prompt_thread_id = pending.prompt_thread_id
        prompt_version_id = pending.prompt_version_id
        prompt_rebuild_allowed = pending.prompt_rebuild_allowed
        if entity_dates is None:
            # Re-planning an existing task keeps its scope (retry/sync/import).
            entity_dates = pending.entity_dates
        if script_llm is None:
            # A retry/import keeps the provider the task was created with.
            script_llm = pending.script_llm
        if task_scope is None and pending.task_scope is not None:
            # Re-planning an existing task keeps its harness-owned change scope.
            task_scope = task_scope_from_dict(pending.task_scope)
    if task_scope is not None:
        try:
            task_scope = await compile_task_scope(task_scope, user=user, password=password, url=url)
            scope_runtime = build_runtime(user=user, password=password, url=url)
            all_template_names = [
                str(name).strip() for name in await scope_runtime.deps.template_api.get_template_names() if str(name).strip()
            ]
            diagnostics = TaskScopeDiagnostics()
            resolved_scope = await resolve_task_scope(
                scope_runtime.entity_api,
                task_scope,
                all_template_names=all_template_names,
                entity_dates=entity_dates,
                entity_repository=scope_runtime.entity_repository,
                segmentation_repository=scope_runtime.segmentation_repository,
                diagnostics=diagnostics,
            )
        except Exception as exc:  # noqa: BLE001 — surface a clean creation error
            raise GenerateError(f"Could not build the task's entity scope: {exc}") from exc
        if not resolved_scope:
            raise GenerateError(describe_empty_task_scope(task_scope, diagnostics))
    # The holdout is resolved and frozen BEFORE the generation turn: sampling
    # reads the instance once, and from the moment the set exists every
    # authoring read through build_runtime excludes those entities. AFTER the
    # existence check: a refused generation must not overwrite another run's set.
    #
    # A set that could NOT be built is a normal outcome of a test-set recipe with
    # no matching entities (the operator may even WANT a small scope): it is
    # logged for support and otherwise silent. The run is usable and simply runs
    # without a performance score — the empty validation card says that on its
    # own. Warning about it above the table told the operator something is broken
    # when nothing is.
    resolved_validation_config = validation_config
    if validation_config is not None:
        try:
            from .validation import build_validation_set, validation_config_from_set

            frozen = await build_validation_set(url, name, validation_config, user, password)
            if frozen is None:
                logger.info(
                    "no validation set built for run {} (property {!r}): running without a score",
                    name,
                    validation_config.property_name,
                )
            else:
                resolved_validation_config = validation_config_from_set(frozen) or validation_config
        except Exception as exc:  # noqa: BLE001 — never lose the run over an optional set
            logger.warning("validation sampling failed for run {}: {}", name, exc)
    _paths(url).prompts_path.mkdir(parents=True, exist_ok=True)
    (_paths(url).prompts_path / f"{name}.yaml").write_text(yaml.dump({"prompt": prompt}), encoding="utf-8")
    _paths(url).runs_file.parent.mkdir(parents=True, exist_ok=True)
    _paths(url).runs_file.write_text(yaml.dump({"active_run": name}), encoding="utf-8")

    # Resolve the run folder directly from the name: resolving through the
    # the active-run pointer (load_active_path) is a TOCTOU race — two concurrent
    # generations would both read whatever pointer was written last and emit
    # into the WRONG run folder. The pointer stays written for CLI compatibility.
    run_path = _paths(url).runs_path / name
    run_path.mkdir(parents=True, exist_ok=True)
    prompt_snapshot = _paths(url).prompts_path / f"{name}.yaml"
    if prompt_snapshot.is_file():
        shutil.copy2(prompt_snapshot, run_path / prompt_snapshot.name)

    # Building the runtime LOGS IN: it logs into the controlled Uwazi instance, so
    # an unreachable instance, a bad UWAZI_URL or bad credentials fail here —
    # before the try below exists and before any manifest is written. Without the
    # log the operator saw only the toast and the terminal stayed silent.
    try:
        from .validation import holdout_ids

        runtime = build_runtime(user=user, password=password, url=url, holdout_ids=holdout_ids(url, name) or None)
    except Exception as exc:
        logger.exception("run {}: could not build the Uwazi runtime", name)
        raise GenerateError(
            f"could not connect to the Uwazi instance ({exc}). Check UWAZI_URL and the Uwazi credentials."
        ) from exc
    use_case = GenerateScriptUseCase(
        llm=runtime.llm,
        deps=runtime.deps,
        # The generated script's own LLM allowance. The generation conversation
        # is not charged against it, but the generator must plan within it (and
        # knows whether it may use llm_complete/llm_map at all). With no explicit
        # budget the planning pass falls back to the configured script caps, so
        # the prompt is told the same effective allowance.
        budget=budget or _script_caps_budget(),
    )

    final_prompt = validated_prompt or prompt
    rss_report("LLM generation starting")
    # The generation turn can allocate too (tool results, long scripts). The
    # watchdog turns a runaway turn into a clean "Generation failed" instead of
    # a host OOM; the scan's own guard covers the rest.
    watchdog = PassMemoryWatchdog().start()
    try:
        script = await use_case.execute(final_prompt, on_stage=on_stage)
        run_path.mkdir(parents=True, exist_ok=True)
        emit_generated_script(script, run_path)
    except Exception as exc:
        # A transient upstream failure (Uwazi 5xx after its retry budget, a
        # model-service 5xx, a timeout) keeps its raw text for support but gets
        # an operator-facing sentence: "ResponseError('too many 500 error
        # responses')" read like a bug in the task.
        message = transient_failure_message(exc) if is_transient_error(exc) else str(exc)
        manifest = MigrationManifest(
            run_id=name,
            created_at=datetime.now(timezone.utc),
            created_by=created_by,
            prompt=prompt,
            validated_prompt=validated_prompt,
            script="",
            status=RunStatus.GENERATION_FAILED,
            snapshot_dir=str(run_path),
            error=message,
            error_step="generate",
            llm_budget=budget,
            script_llm=script_llm,
            validation_config=_config_dict(resolved_validation_config),
            task_scope=task_scope_to_dict(task_scope),
            entity_dates=entity_dates,
            prompt_thread_id=prompt_thread_id,
            prompt_version_id=prompt_version_id,
            prompt_rebuild_allowed=prompt_rebuild_allowed,
        )
        runtime.backup_store.save_manifest(name, manifest)
        raise GenerateError(message) from exc
    finally:
        watchdog.stop()
        rss_report("LLM generation finished")

    manifest = MigrationManifest(
        run_id=name,
        created_at=datetime.now(timezone.utc),
        created_by=created_by,
        prompt=prompt,
        validated_prompt=validated_prompt,
        script=script.python_code,
        plan_kind=script.plan_kind,
        plan_description=script.description,
        status=RunStatus.PLANNED,
        snapshot_dir=str(run_path),
        llm_budget=budget,
        script_llm=script_llm,
        validation_config=_config_dict(resolved_validation_config),
        task_scope=task_scope_to_dict(task_scope),
        entity_dates=entity_dates,
        prompt_thread_id=prompt_thread_id,
        prompt_version_id=prompt_version_id,
        prompt_rebuild_allowed=prompt_rebuild_allowed,
    )
    runtime.backup_store.save_manifest(name, manifest)

    # The planning scan runs AUTOMATICALLY, unasked: the script cannot call the
    # LLM in this pass (it is bound no-LLM dry-run namespace), so nothing here
    # costs money — the review table's rows are simply built the moment the
    # script exists.
    if on_stage is not None:
        on_stage(STAGE_PLANNING)
    rss_report("script committed, planning pass starting")
    try:
        await run_auto_scan(url, name, user, password, budget)
    except PredictionPassError as exc:
        # A static-gate REJECTION is deterministic: re-running the same source
        # cannot change the verdict, so it must never take the transient-retry
        # path or skip the repair turn. (A rejection whose text quoted "500"
        # used to be classified as transient and failed this way.)
        rejection = is_script_rejection(str(exc))
        # 1. A TRANSIENT upstream failure (Uwazi/model 5xx, timeout, an exhausted
        #    HTTP retry) is NOT a script bug: retry the PASS once, without
        #    spending an authoring turn on a script that may be correct.
        if exc.transient and not rejection:
            logger.warning(
                "run {}: the first plan pass hit a transient upstream failure ({}); retrying the pass",
                name,
                str(exc).splitlines()[0][:160],
            )
            if on_stage is not None:
                on_stage(STAGE_PLANNING)
            await asyncio.sleep(TRANSIENT_RETRY_BASE_SECONDS)
            try:
                await run_auto_scan(url, name, user, password, budget)
                await _evaluate_quietly(url, name, user, password)
                return
            except PredictionPassError as retry_error:
                exc = retry_error
                rejection = is_script_rejection(str(exc))
        # 2. SELF-REPAIR: a script CRASH during the FIRST plan pass is a model
        #    typo (the wrong helper name, an attribute the result object does
        #    not have); a safety-gate REJECTION is a source SHAPE the gate
        #    refuses before running. Both are re-opened in the same generation
        #    turn with the failed source and the exact error; a rejection has its
        #    own instruction (restructure the refused shape) and gets ONE
        #    recheck, because the gate can be evaluated without a plan pass. An
        #    intent-gate REFUSAL is not repaired: that is the design answering
        #    the prompt, and re-authoring it would not know what to change.
        repaired = (
            None
            if exc.refused or is_script_timeout(str(exc)) or (exc.transient and not rejection)
            else await _repair_failed_plan(
                use_case,
                prompt=final_prompt,
                failed_script=script.python_code,
                error=str(exc),
                plan_kind=manifest.plan_kind,
                on_stage=on_stage,
            )
        )
        # 3. Re-plan with the corrected source BEFORE it replaces anything: the
        #    SAME declared plan kind, and a pass that crashes again (the repair
        #    could not fix the typo) keeps the original crash as this run's
        #    failure — no repair loop, Retry stays the escape hatch.
        replanned: ReconciliationSummary | None = None
        if repaired is not None:
            if on_stage is not None:
                on_stage(STAGE_PLANNING)
            try:
                replanned = await run_auto_scan(
                    url,
                    name,
                    user,
                    password,
                    budget,
                    script_override=repaired.python_code,
                    plan_kind_override=manifest.plan_kind,
                )
            except PredictionPassError as repair_error:
                exc = repair_error
                logger.warning("run {}: the repaired script also failed to plan: {}", name, repair_error)
        if replanned is None:
            # A pass that recorded rows before failing leaves a USABLE table:
            # reporting "generation failed" while the review page showed
            # processed entities was the contradiction the operator reported.
            # The run then stays planned with a warning; only a pass with NO
            # rows is a real generation failure.
            kept = _run_row_count(url, name)
            if kept > 0 and repaired is not None and _static_rejection(repaired.python_code) is None:
                # The kept rows came from the REPAIRED script, not the original
                # source: commit the source that actually produced the table (a
                # static check keeps a rejected repair from becoming the run's
                # committed script).
                emit_generated_script(repaired, run_path)
                manifest.script = repaired.python_code
                manifest.plan_description = repaired.description
            outcome = plan_failure_outcome(kept, str(exc))
            manifest.status = outcome.status
            manifest.error = outcome.message
            manifest.error_step = "plan"
            runtime.backup_store.save_manifest(name, manifest)
            if outcome.status is RunStatus.GENERATION_FAILED:
                raise GenerateError(str(exc)) from exc
            logger.warning("run {}: plan pass failed after {} kept row(s): {}", name, kept, exc)
            raise GenerationIncomplete(outcome.message) from exc
        # 4. The repaired script planned cleanly under the same declared kind:
        #    persist it — it is now the run's committed script, the one that
        #    produced the review table the operator is about to see.
        logger.info(
            "run {}: the first plan pass crashed ({}); the repaired script planned cleanly",
            name,
            str(exc).splitlines()[0][:120],
        )
        emit_generated_script(repaired, run_path)
        manifest.script = repaired.python_code
        manifest.plan_description = repaired.description
        runtime.backup_store.save_manifest(name, manifest)

    await _evaluate_quietly(url, name, user, password)


def _run_row_count(url: str, run_id: str) -> int:
    """How many review rows a run currently holds (0 = no usable table)."""
    try:
        _rows, total = build_suggestion_store(url).query(run_id, SuggestionFilter(limit=1))
        return int(total)
    except Exception as exc:  # noqa: BLE001 — a count failure must not hide the error
        logger.warning("could not count the review rows of {}: {}", run_id, exc)
        return 0


async def _evaluate_quietly(url: str, name: str, user: str, password: str) -> None:
    """Run the holdout scoring, logging (never raising) a failure."""
    try:
        from .validation import evaluate_run

        await evaluate_run(url, name, user, password)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validation scoring failed for run {}: {}", name, exc)


async def run_auto_scan(
    url: str,
    run_id: str,
    user: str,
    password: str,
    budget: LlmBudget | None = None,
    script_override: str | None = None,
    plan_kind_override: str | None = None,
    entity_dates_override: EntityDateScope | None = None,
) -> ReconciliationSummary:
    """Run the PLANNING pass over ``run_id``'s script and fill the review table.

    The ONE generated script runs in the recorded-write namespace with the LLM
    helpers bound under ``budget`` — the caps the operator approved at task
    creation (the wizard's caps step); ``None`` falls back to the configured
    script-caps defaults. A breach aborts the pass cleanly, keeping earlier
    rows. There is ONE live table per run: the pass MERGES its rows into it
    (rows the script still produces keep their identity and status, changed
    rows go back to pending, rows it no longer produces are deleted — except an
    APPLIED write, kept as history).
    Errors propagate: the same path the wizard shows a toast for. Returns the
    reconciliation summary of the merge into the live table.
    """
    summary = await generate_predictions(
        url,
        run_id,
        user,
        password,
        budget or _script_caps_budget(),
        None,
        script_override=script_override,
        plan_kind_override=plan_kind_override,
        entity_dates_override=entity_dates_override,
    )
    # The rows just recorded are Uwazi's CURRENT state: capture their editDates
    # as the drift baseline now, so a later manual edit is detectable. Failure
    # is non-fatal (the table is still built). Threaded: it is a paged
    # ``/api/v2/search`` per language, and on the event loop it froze the page.
    await asyncio.to_thread(refresh_baseline_after_run, url, run_id, user, password)
    return summary


async def generate_predictions(
    url: str,
    run_id: str,
    user: str,
    password: str,
    budget: LlmBudget,
    shared_ids: list[str] | None = None,
    script_override: str | None = None,
    plan_kind_override: str | None = None,
    entity_dates_override: EntityDateScope | None = None,
) -> ReconciliationSummary:
    """Run the planning pass over a run's script and persist its rows.

    A subset pass passes ``shared_ids``; None means the script discovers its own
    scope. The pass cannot mutate Uwazi (every write is a recorded no-op). The
    script's OWN llm_complete/llm_map calls ride the LLM runtime under the
    ledger built from ``budget`` — the caps the operator approved at task
    creation; a breach aborts the pass keeping earlier rows.

    ``script_override`` / ``plan_kind_override`` plan a REGENERATED script that is
    not committed yet: the caller (the chat's Run) passes the freshly generated
    text, and only persists it when this pass accepted it. Without them the run's
    committed ``script.py`` and manifest are used.

    Returns the reconciliation summary of the merge into the ONE live table.

    The run's declared ``plan_kind`` is enforced (see
    :func:`uwazi_admin_agent.domain.plan_intent.plan_intent_problem`): a
    ``changes`` plan that records no change operation fails the pass instead of
    replacing the table with display-only info rows.
    """
    runtime = build_runtime(user=user, password=password, url=url)
    script = script_override if script_override is not None else read_run_script(url, run_id)
    manifest = runtime.backup_store.load_manifest(run_id)
    plan_kind = plan_kind_override if plan_kind_override is not None else manifest.plan_kind
    from .validation import hidden_property as hidden_measured_property
    from .validation import holdout_ids

    holdout = holdout_ids(url, run_id)
    use_case = GeneratePredictionsUseCase(
        entity_api=runtime.entity_api,
        entity_repository=runtime.entity_repository,
        file_repository=runtime.file_repository,
        segmentation_repository=runtime.segmentation_repository,
        url_fetcher=runtime.url_fetcher,
        suggestion_store=build_suggestion_store(url),
        llm_runtime=script_llm_runtime(url, manifest, fallback_llm=runtime.llm),
        default_language=DUMMY_LANGUAGE,
        template_labels=runtime.template_labels,
        translation_port=runtime.translation_port,
        # The template property TYPES: the recording path needs them to tell a
        # per-language change from a shared one (a multiselect change is ONE
        # row, a translated paragraph is one row per language).
        property_types=runtime.property_types,
        llm_cache=runtime.file_cache,
    )
    if shared_ids is None:
        # A chat regeneration can change the Date-created window; the pass must
        # resolve the harness scope against the SAME window as the script, or a
        # newly widened window keeps only the old manifest's entities.
        scope_ids = await processing_scope_for_run(
            url,
            run_id,
            user,
            password,
            runtime=runtime,
            entity_dates=entity_dates_override,
        )
        processing_scope = sorted(scope_ids) if scope_ids is not None else None
    else:
        processing_scope = None
    await use_case.run(
        script,
        run_id=run_id,
        budget=budget,
        entity_scope=shared_ids,
        plan_kind=plan_kind,
        # The production pass never reads the run's holdout entities: the review
        # table must not propose writes for them. A subset pass narrows further;
        # the store protects the validation rows from being retired meanwhile.
        exclude_scope=holdout or None,
        # The property the run's score measures is not readable either: its
        # stored value must never become the proposal it is compared against.
        hidden_property=hidden_measured_property(url, run_id),
        entity_dates=entity_dates_override if entity_dates_override is not None else manifest.entity_dates,
        processing_scope=processing_scope,
        discovery_templates=(list(manifest.task_scope.get("template_names") or []) if manifest.task_scope else None),
    )
    return use_case.last_reconciliation or ReconciliationSummary()


async def regenerate_from_chat(
    url: str,
    run_id: str,
    thread_id: str,
    user: str,
    password: str,
    budget: LlmBudget | None = None,
    on_stage: Callable[[str], None] | None = None,
) -> TableUpdateResult:
    """Regenerate the run's script from the whole chat history and reconcile the table.

    The chat's Run button. The steps, in order:

    1. fold the WHOLE chat into ONE prompt — the original prompt, the
       validation step's resolved clarifications, and every operator request
       with its own resolved clarifications, each under an explicit heading, so
       the generation LLM sees the complete context and can produce a NEW plan
       from it (``build_final_prompt_from_chat``);
    2. generate a FRESH script from that prompt with the CURRENT system prompt
       (no persisted-conversation replay: pydantic-ai only injects
       ``system_prompt=`` on an empty history, so replaying an old conversation
       silently ran the contract of the day it was captured);
    3. overwrite the run's ONE script file (``script.py``);
    4. update the manifest — including ``validated_prompt`` (the full context the
       script was generated from), ``plan_kind`` and ``plan_description``;
    5. re-scan: the planning pass runs the NEW script and MERGES its rows into
       the ONE live table (rows the script still produces keep their identity
       and status, changed rows go back to pending, rows it no longer produces
       are deleted). A plan whose kind contradicts its records fails the
       pass and leaves the previous table untouched.

    The run's CURRENT ``script.py`` is ALWAYS sent alongside the folded prompt
    when one exists. A chat Run adds information to a script whose review table
    the operator has already seen; re-deriving it from the prompt alone made the
    result worse (the original extraction logic was lost) even though the new
    prompt carried MORE information. The generation turn therefore revises the
    known script with the SAME authoring tools the first turn had (schema
    reads, source sampling, ``author_html_extractor``, ``benchmark_extractor``).
    That attachment is generation-only: ``validated_prompt`` still records the
    operator's context, and the manifest's ``script`` field records the source.

    ``on_stage`` (optional) is called with a human-readable stage description
    before each long step, so the caller can show progress instead of a silent
    modal. It must not block: the driver only forwards text to the UI.

    Returns the reconciliation summary. Errors propagate: the caller shows them.
    """
    from .validation import (
        build_validation_set,
        validation_config_from_dict,
        validation_config_from_set,
        validation_config_to_dict,
        validation_recipe_needs_rebuild,
        validation_store,
    )
    from .validation import holdout_ids as run_holdout_ids

    backup_store = build_backup_store(url)
    manifest = backup_store.load_manifest(run_id)
    if not manifest.prompt_rebuild_allowed:
        raise GenerateError("Rebuilding the review table from the prompt is disabled for this task.")
    feedback_store = build_feedback_store(url)
    if feedback_store.get_thread(thread_id) is None:
        raise GenerateError("The prompt conversation could not be found.")
    history = feedback_store.list_messages(thread_id)
    run_path = _paths(url).runs_path / run_id
    manifest_dirty = False
    task_scope = task_scope_from_dict(manifest.task_scope)
    if task_scope is not None and task_scope.mode == TASK_SCOPE_FILTER and not task_scope.selector_code.strip():
        # The operator edited the entities-set text after creation: author the
        # selector from the new text before the planning pass resolves the scope.
        task_scope = await compile_task_scope(task_scope, user=user, password=password, url=url)
        manifest.task_scope = task_scope_to_dict(task_scope)
        manifest_dirty = True
    # The operator may also have edited the test-set recipe (its custom
    # description) after creation. The frozen set keeps its old members until
    # a regeneration builds the new one; rebuild it BEFORE the authoring turn
    # so the NEW holdout is hidden from the generation tools and the planning
    # pass.
    recipe = validation_config_from_dict(manifest.validation_config)
    if validation_recipe_needs_rebuild(recipe, validation_store(url, run_id).load_set()):
        assert recipe is not None  # the pure check only asks to rebuild a present recipe
        try:
            rebuilt = await build_validation_set(url, run_id, recipe, user, password)
        except Exception as exc:  # noqa: BLE001 — surface an operator-actionable error
            raise GenerateError(f"Could not rebuild the test set: {exc}") from exc
        if rebuilt is not None:
            manifest.validation_config = validation_config_to_dict(validation_config_from_set(rebuilt) or recipe)
            logger.info("rebuilt validation set run={} entities={}", run_id, len(rebuilt.shared_ids))
        else:
            # The edited recipe selects nothing scoreable: keeping the OLD
            # frozen members would silently score a population nobody asked for.
            set_store = validation_store(url, run_id)
            set_store.set_path.unlink(missing_ok=True)
            set_store.clear_score()
            build_suggestion_store(url).replace_validation_rows(run_id, [])
            manifest.validation_config = validation_config_to_dict(recipe)
            logger.warning(
                "test-set recipe change for run={} selected no entities; dropped the previous set",
                run_id,
            )
        manifest_dirty = True
    if manifest_dirty:
        backup_store.save_manifest(run_id, manifest)
    runtime = build_runtime(
        user=user,
        password=password,
        url=url,
        holdout_ids=run_holdout_ids(url, run_id) or None,
    )
    final_prompt = build_final_prompt_from_chat(history)
    # A chat request can change the Date created window in prose. Recover the
    # LAST stated window and use it for this pass (and persist it below), or
    # the re-plan keeps filtering by the old one.
    prompt_scope = EntityDateScope.from_prompt(final_prompt)
    effective_scope = prompt_scope or manifest.entity_dates
    try:
        previous_script = read_run_script(url, run_id)
    except OSError:
        # A run with no committed source has nothing to revise: the folded
        # prompt is enough, and the generation continues normally.
        logger.info("chat regeneration for run={} has no committed script", run_id)
        previous_script = ""
    prompt_for_generation = prompt_with_previous_script(final_prompt, previous_script)
    use_case = GenerateScriptUseCase(
        llm=runtime.llm,
        deps=runtime.deps,
        # The budget that will govern this regenerated script's planning pass;
        # the generator plans LLM usage against it (see the script-budget
        # section of the system prompt). No explicit budget falls back to the
        # configured script caps, exactly like the planning pass.
        budget=budget or _script_caps_budget(),
    )
    if on_stage is not None:
        on_stage("LLM is regenerating the script from the whole prompt context…")
    try:
        script = await use_case.execute(prompt_for_generation, on_stage=on_stage)
    except Exception as exc:  # noqa: BLE001 — surface as a generation error
        message = transient_failure_message(exc) if is_transient_error(exc) else str(exc)
        raise GenerateError(message) from exc

    if on_stage is not None:
        on_stage(STAGE_PLANNING)
    # PLAN FIRST, COMMIT SECOND. The regenerated script is planned straight from
    # its own source, BEFORE it replaces the run's committed script/manifest: a
    # plan that contradicts its declared kind (or crashes) must leave the
    # previous table AND the previous script exactly as the operator last
    # reviewed them. Only an accepted plan is persisted.
    try:
        summary = await run_auto_scan(
            url,
            run_id,
            user,
            password,
            budget,
            script_override=script.python_code,
            plan_kind_override=script.plan_kind,
            entity_dates_override=effective_scope,
        )
    except PredictionPassError as exc:
        # The regenerated plan has NOTHING runnable (or its kind is contradicted):
        # the run keeps the script and table the operator last reviewed, and the
        # status says this attempt produced nothing — the chat shows the message.
        message = transient_failure_message(exc) if is_transient_error(str(exc)) else str(exc)
        manifest.status = RunStatus.GENERATION_FAILED
        manifest.error = message
        manifest.error_step = "plan"
        runtime.backup_store.save_manifest(run_id, manifest)
        raise GenerateError(message) from exc

    if on_stage is not None:
        on_stage(STAGE_SAVING)
    now = datetime.now(timezone.utc)
    version = feedback_store.create_version(thread_id, run_id, final_prompt, created_by=user, now=now)
    emit_generated_script(script, run_path)
    manifest.script = script.python_code
    manifest.plan_kind = script.plan_kind
    manifest.plan_description = script.description
    manifest.status = RunStatus.PLANNED
    manifest.error = None
    manifest.error_step = None
    manifest.entity_dates = effective_scope
    manifest.validated_prompt = final_prompt
    manifest.prompt_thread_id = thread_id
    manifest.prompt_version_id = version.id
    runtime.backup_store.save_manifest(run_id, manifest)
    feedback_store.mark_thread_messages_applied(thread_id, now)
    feedback_store.apply_feedback_for_run(run_id, version.id, now)
    logger.info(
        "regenerated from chat run={} prompt_chars={} plan_kind={}",
        run_id,
        len(final_prompt),
        script.plan_kind,
    )
    # The committed script changed: the stored score describes the OLD one. The
    # new script is scored against the same frozen holdout; a scoring failure
    # never loses a usable table.
    try:
        from .validation import evaluate_run

        await evaluate_run(url, run_id, user, password)
    except Exception as exc:  # noqa: BLE001
        logger.warning("validation scoring after regeneration failed for run {}: {}", run_id, exc)
    return TableUpdateResult(
        run_id=run_id,
        changed_in_uwazi=None,
        reconciliation=summary,
        outcome=_plan_outcome_of(url, run_id),
    )


def _plan_outcome_of(url: str, run_id: str) -> PlanOutcome | None:
    """The last pass's plan outcome as the table presents it (None = unknown).

    Read back from the persisted rows rather than remembered in memory: the
    regeneration path plans a script it has not committed yet, and the caller
    reports what the store actually holds. ``None`` when the run has no rows at
    all (nothing was ever planned).
    """
    store = build_suggestion_store(url)
    rows, total = store.query(run_id, SuggestionFilter(limit=1))
    if total == 0 and not rows:
        return None
    pass_row = store.get_pass(run_id)
    if pass_row is None:
        return None
    rows_all, _ = store.query(run_id, SuggestionFilter(limit=100000))
    info_parents = sum(1 for row in rows_all if row.op == INFO_OP and row.detail_key is None)
    change_rows = sum(1 for row in rows_all if row.op not in DISPLAY_ONLY_OPS)
    has_up_to_date_note = any(
        row.op == INFO_OP
        and (
            str(row.proposed_value or "").startswith("Nothing to run:")
            or str(row.entity_title or "").startswith("Nothing to run:")
        )
        for row in rows_all
    )
    matched_rows = sum(1 for row in rows_all if row.op == MATCHED_OP)
    return PlanOutcome(
        change_rows=change_rows,
        unchanged_rows=matched_rows if matched_rows else (1 if has_up_to_date_note else 0),
        info_rows=info_parents,
        file_rows=0,
        matched_rows=matched_rows,
        skipped_rows=sum(1 for row in rows_all if row.op == SKIPPED_OP),
    )
