"""Score a run's script against its frozen validation set (no persistence here).

The evaluation runs the SAME script once PER held-out entity, in strict
isolation:

- the current test entity is the only processing target (``for_each_entity``
  dispatches exactly that id, bypassing the script's own scope/date filters);
- every other test entity is excluded from ALL reads (the holdout stays a
  holdout even from its peers), while non-test entities remain readable as
  reference data;
- the measured property's stored value is hidden from the reads, so a proposal
  cannot restate the value the score compares it against;
- there is no task Date-created filtering: a test entity outside the manifest's
  date window still scores;
- writes are recorded and discarded — nothing is applied, nothing is persisted
  as reviewable work;
- the labels are the values frozen with the set, never the live ones;
- one shared :class:`LlmLedger` covers the whole scoring pass under the run's
  approved budget, so a budget halt leaves the remaining entities with
  missing-prediction rows carrying the stop note.

A generated script that produces its values with ``llm_complete``/``llm_map`` is
the normal shape of a classification task, so the evaluation binds those helpers
exactly as the planning pass does — under the run's approved budget and the
shared ledger. Refusing them made every LLM-driven row record ``skipped`` and
scored a working script at 0.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from uwazi_admin_agent.configuration import (
    LLM_PRICE_INPUT_PER_MTOK,
    LLM_PRICE_OUTPUT_PER_MTOK,
    VALIDATION_CONCURRENCY,
)
from uwazi_admin_agent.domain.extraction_eval import is_blank
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmLedger, LlmPrice
from uwazi_admin_agent.domain.suggestion import SKIPPED_OP, Suggestion, skip_reason_label
from uwazi_admin_agent.domain.suggestion_scoring import (
    record_scope_ids,
    records_in_scope,
    records_to_suggestions,
)
from uwazi_admin_agent.domain.validation import (
    ValidationScore,
    ValidationSet,
    predictions_from_records,
    score_validation,
    script_hash,
    split_label_key,
    values_match,
)
from uwazi_admin_agent.ports.entity_repository_port import EntityRepositoryPort
from uwazi_admin_agent.ports.file_repository_port import FileRepositoryPort
from uwazi_admin_agent.ports.llm_runtime_port import LlmRuntimePort
from uwazi_admin_agent.ports.segmentation_repository_port import SegmentationRepositoryPort
from uwazi_admin_agent.ports.template_label_port import TemplateLabelPort
from uwazi_admin_agent.ports.text_cache_port import TextCachePort
from uwazi_admin_agent.ports.translation_port import TranslationPort
from uwazi_admin_agent.ports.url_fetcher_port import UrlFetcherPort
from uwazi_admin_agent.use_cases.generate_predictions_use_case import hydrate_current_values
from uwazi_admin_agent.use_cases.script_exec_namespace import build_dry_run_namespace, run_script_sync
from uwazi_admin_agent.use_cases.script_exec_namespace.scope import hidden_measured_property
from uwazi_admin_agent.use_cases.throttle_controller import ThrottleController
from uwazi_agent.ports.entity_api_port import EntityApiPort


class _SharedLoop:
    """A thread-safe front for the evaluation's ONE event loop.

    The script passes run on worker threads, but the LLM runtime (and its HTTP
    client) belongs to the caller's event loop. Letting every worker create its
    own loop and drive that one client from it is what breaks under concurrency;
    this proxy submits each coroutine to the caller's loop instead, so a batch
    of isolated passes overlaps while the runtime stays single-loop.
    """

    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def run_until_complete(self, coro: Any) -> Any:
        """Run ``coro`` on the shared loop and return its result to this thread."""
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result()


class ValidationEvaluationUseCase:
    """Run the frozen script over the holdout entities and score the result."""

    def __init__(
        self,
        entity_api: EntityApiPort | None,
        entity_repository: EntityRepositoryPort | None,
        file_repository: FileRepositoryPort | None,
        segmentation_repository: SegmentationRepositoryPort | None = None,
        url_fetcher: UrlFetcherPort | None = None,
        translation_port: TranslationPort | None = None,
        default_language: str = "en",
        llm_runtime: LlmRuntimePort | None = None,
        llm_cache: TextCachePort | None = None,
        llm_budget: LlmBudget | None = None,
        template_labels: TemplateLabelPort | None = None,
        max_read_entities: int | None = None,
        max_parallel: int = VALIDATION_CONCURRENCY,
    ) -> None:
        self._entity_api = entity_api
        self._entity_repository = entity_repository
        self._file_repository = file_repository
        self._segmentation_repository = segmentation_repository
        self._url_fetcher = url_fetcher
        self._translation_port = translation_port
        self._default_language = default_language
        # The script's OWN llm_complete/llm_map calls. A generated script that
        # produces its values with the LLM is the normal shape of a
        # classification/extraction task; evaluating it with the helpers unbound
        # made every such call a refusal, so the row recorded `skipped` and the
        # performance score was 0 for a working script. Bound under the SAME
        # ledger contract the planning pass uses (the run's approved budget in,
        # one shared ledger across the per-entity passes), so the measured pass
        # is the pass the operator will run.
        self._llm_runtime = llm_runtime
        self._llm_cache = llm_cache
        self._llm_budget = llm_budget
        # Resolves a raw entity's template ID to its display name. Without it
        # hydration keeps the Mongo id, which is how a validation row read
        # ``5bfbb1a0…`` in the Template column after a sync.
        self._template_labels = template_labels
        # Optional read-budget override for callers that need a tighter ceiling
        # than the production pass default (tests, or a constrained instance).
        self._max_read_entities = max_read_entities
        # Held-out passes in flight at once. Each pass is isolated from its
        # peers and reports into the shared ledger, so this is a latency bound,
        # not a second source of truth for the score.
        self._max_parallel = max(1, int(max_parallel))
        #: The reviewable rows the last evaluation produced (None until one runs).
        self.last_rows: list[Suggestion] | None = None

    async def evaluate(
        self,
        script: str,
        validation: ValidationSet,
        now: datetime | None = None,
    ) -> ValidationScore:
        """Run ``script`` over the instance and score it on the frozen entities."""
        if self._entity_api is None:
            raise RuntimeError("validation evaluation needs the entity API to run the script")
        started = time.monotonic()
        ledger = LlmLedger(self._llm_budget or _deny_all_budget())
        held_ids = list(validation.shared_ids)
        all_records, rows, evidence, fallback_by_entity = await self._evaluate_entities(
            script,
            validation,
            held_ids,
            ledger,
            _SharedLoop(asyncio.get_running_loop()),
        )
        rows.extend(_missing_rows(rows, validation, evidence, fallback_by_entity))
        # Hydration fills the display identity (title, template) from Uwazi, the
        # same way the planning pass does — without it a validation row reads as
        # a bare sharedId. It also writes the LIVE current value, which the
        # frozen label must replace: the score is measured against the value
        # captured when the set was frozen, never against the model's own output
        # (or today's edit). So the labels are applied AFTER hydration, last.
        if self._entity_repository is not None:
            await asyncio.to_thread(
                hydrate_current_values,
                self._entity_repository,
                rows,
                self._default_language,
                self._template_labels,
            )
        self.last_rows = [_with_frozen_label(row, validation) for row in rows]
        predictions = predictions_from_records(all_records, validation.property_name)
        score = score_validation(
            validation,
            predictions,
            script_hash=script_hash(script),
            now=now or datetime.now(timezone.utc),
        )
        logger.info(
            "validation score run={} version={} metric={} value={:.3f} judged={} in {:.1f}s",
            validation.run_id,
            validation.version,
            score.metric,
            score.value,
            score.judged,
            time.monotonic() - started,
        )
        return score

    async def _evaluate_entities(
        self,
        script: str,
        validation: ValidationSet,
        held_ids: list[str],
        ledger: LlmLedger,
        shared_loop: _SharedLoop,
    ) -> tuple[list[dict[str, Any]], list[Suggestion], dict[str, str], dict[str, str]]:
        """Run the held-out passes (at most ``max_parallel`` at once) in order.

        The score is a function of the records in frozen-sample order, so the
        results are always ASSEMBLED by index: completion order never reorders
        rows. A pass that halts (script error or budget) stops new dispatches;
        passes already in flight are allowed to settle (their spend is real),
        but their results are discarded after the first halted index, exactly
        as the sequential loop would never have reached them.
        """
        total = len(held_ids)
        results: list[tuple[list[dict[str, Any]], str | None] | None] = [None] * total
        errors: list[BaseException | None] = [None] * total
        if total == 0:
            return [], [], {}, {}
        # One pass keeps the old per-thread loop path; a shared loop only
        # matters once several passes can be in flight.
        pass_loop: _SharedLoop | None = shared_loop if self._max_parallel > 1 else None
        if self._max_parallel == 1:
            for index, current_id in enumerate(held_ids):
                result = await self._evaluate_one(script, validation, current_id, ledger, pass_loop)
                results[index] = result
                if result[1] is not None:
                    break
        else:
            next_index = 0
            stop = asyncio.Event()

            async def run_one(index: int) -> None:
                try:
                    result = await self._evaluate_one(script, validation, held_ids[index], ledger, pass_loop)
                    results[index] = result
                    if result[1] is not None:
                        stop.set()
                except BaseException as exc:  # noqa: BLE001 - re-raised in index order below
                    errors[index] = exc
                    stop.set()

            async def worker() -> None:
                nonlocal next_index
                while not stop.is_set() and next_index < total:
                    index = next_index
                    next_index += 1
                    await run_one(index)

            await asyncio.gather(*(worker() for _ in range(min(self._max_parallel, total))))

        for index, error in enumerate(errors):
            if error is not None:
                raise error

        # Assemble in frozen order, stopping after the first halted pass.
        first_halt = next(
            (index for index, result in enumerate(results) if result is not None and result[1] is not None),
            None,
        )
        limit = total if first_halt is None else first_halt + 1
        all_records: list[dict[str, Any]] = []
        rows: list[Suggestion] = []
        evidence: dict[str, str] = {}
        fallback_by_entity: dict[str, str] = {}
        for index in range(limit):
            outcome = results[index]
            if outcome is None:
                continue
            current_records, note = outcome
            all_records.extend(current_records)
            evidence.update(_skip_evidence(current_records))
            # A `skipped` record IS the script failing to propose a value for a
            # held-out entity, i.e. a missing prediction. It is not a review-table
            # "excluded" outcome here: the row must read as the MEASURED property
            # with the frozen label beside an empty suggestion, and the skip reason
            # becomes the row's evidence text. So the record is not rendered as a
            # row; its detail feeds the placeholder emitted below.
            measured = [record for record in current_records if str(record.get("op") or "") != SKIPPED_OP]
            rows.extend(
                row
                for row in records_to_suggestions(
                    validation.run_id,
                    measured,
                    property_types={validation.property_name: validation.property_type},
                )
                # The set scores ONE property: a held-out entity's other writes are
                # not evidence for it, and showing them under "validate" would
                # suggest the score judged them.
                if row.property_name == validation.property_name
            )
            if note is not None:
                for shared_id in held_ids[index:]:
                    fallback_by_entity[shared_id] = note
                break
        return all_records, rows, evidence, fallback_by_entity

    async def _evaluate_one(
        self,
        script: str,
        validation: ValidationSet,
        current_id: str,
        ledger: LlmLedger,
        shared_loop: _SharedLoop | None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """One held-out entity, including the harness-scoped retry."""
        pass_records, note = await asyncio.to_thread(
            self._run_script, script, validation, current_id, ledger, False, shared_loop
        )
        current_records = records_in_scope(pass_records, {current_id})
        if not ledger.exceeded and _retry_with_harness_discovery(current_records):
            # A generated script may still carry its own population gate
            # (newest-per-layout / quota / iteration cap). In production
            # the harness narrows target-template discovery to the
            # processing scope, so such a gate sees only its scoped
            # entities; keep the validation pass consistent by retrying
            # with the same harness-owned discovery scope. Only adopt the
            # retry when it actually produced a proposal.
            retry_records, retry_note = await asyncio.to_thread(
                self._run_script, script, validation, current_id, ledger, True, shared_loop
            )
            retry_current = records_in_scope(retry_records, {current_id})
            if _has_measured_record(retry_current):
                pass_records, current_records, note = retry_records, retry_current, retry_note
        return current_records, note

    def _run_script(
        self,
        script: str,
        validation: ValidationSet,
        current_id: str,
        ledger: LlmLedger,
        scope_discovery: bool = False,
        shared_loop: _SharedLoop | None = None,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Execute the script for ONE held-out entity, isolated from its peers.

        The current entity is the only processing target: ``processing_scope``
        makes ``for_each_entity`` dispatch exactly that id (bypassing the
        script's own scope/date filters), every OTHER test entity is excluded
        from all reads (``exclude_scope``), non-test entities stay readable as
        reference data, and the measured property's stored value is stripped
        from the reads (``hidden_measured_property``). There is no task
        Date-created filtering: a test entity outside the manifest's date window
        still scores.

        The LLM helpers are bound exactly as in the planning pass, under the
        evaluation's SHARED ledger over the run's approved budget. A caller that
        wires no approved budget gets a DENY-ALL ceiling.

        Returns ``(records, note)``: ``note`` explains a halted pass (script
        error or exhausted budget), so the current and every unprocessed entity
        carry it on their missing-prediction placeholder rows.

        ``scope_discovery`` retries a pass whose script skipped the entity with
        its own population gate (newest-per-layout / quota / iteration cap):
        target-template discovery is narrowed to ``current_id`` exactly as the
        production planning pass narrows it to the harness processing scope.
        """
        owned_loop: asyncio.AbstractEventLoop | None = None
        if shared_loop is None:
            owned_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(owned_loop)
            loop: Any = owned_loop
        else:
            loop = shared_loop
        records: list[dict[str, Any]] = []
        try:
            namespace = build_dry_run_namespace(
                entity_api=self._entity_api,
                loop=loop,
                file_repository=self._file_repository,
                default_language=self._default_language,
                dry_run_records=records,
                entity_repository=self._entity_repository,
                segmentation_repository=self._segmentation_repository,
                url_fetcher=self._url_fetcher,
                translation_port=self._translation_port,
                throttle=ThrottleController(),
                llm_runtime=self._llm_runtime,
                llm_ledger=ledger,
                llm_cache=self._llm_cache,
                apply_mode=self._llm_runtime is not None,
                hidden_property=hidden_measured_property(validation.property_name, validation.input_properties),
                entity_dates=None,
                exclude_scope=set(validation.shared_ids) - {current_id},
                evaluation_scope={current_id},
                evaluation_templates=set(validation.template_names),
                processing_scope={current_id},
                discovery_scope={current_id} if scope_discovery else None,
                discovery_templates=set(validation.template_names) if scope_discovery else None,
                max_read_entities=self._max_read_entities,
            )
            _result, error = run_script_sync(script, namespace)
        finally:
            if owned_loop is not None:
                owned_loop.close()
        if error is not None:
            logger.warning("validation pass script error for {}: {}", current_id, error)
            note = f"The validation pass stopped with an error: {error}"
        elif ledger.exceeded:
            logger.warning("validation pass stopped at the script's LLM budget; the rows recorded before it count")
            note = "The validation pass stopped at the run's AI budget before reaching this entity."
        else:
            note = None
        return records, note


def _deny_all_budget() -> LlmBudget:
    """The ceiling an evaluation runs under when the caller passed no budget.

    Deny-by-default (both caps 0), exactly like the wizard's unchecked AI cap:
    a caller that wires no approved budget cannot make the evaluation spend
    money by accident. ``evaluate_run`` passes the run's own approved budget, so
    the measured pass is the pass the operator will run.
    """
    return LlmBudget(
        max_cost=0.0,
        max_requests=0,
        price=LlmPrice(
            model="script-caps",
            input_per_mtok=LLM_PRICE_INPUT_PER_MTOK,
            output_per_mtok=LLM_PRICE_OUTPUT_PER_MTOK,
        ),
    )


#: Stable source-failure skip reasons (the contract's per-entity outcomes).
#: A skip with a DIFFERENT reason came from the script's own gate and may be
#: retried with a harness-scoped discovery so isolated validation still scores.
_SOURCE_SKIP_REASONS: frozenset[str] = frozenset(
    {
        "no_document",
        "no_segmentation",
        "no_page_1",
        "no_match",
        "no_code_in_page_1",
        "extraction_error",
    }
)


def _has_measured_record(records: list[dict[str, Any]]) -> bool:
    """Whether the pass recorded anything other than a skip for this entity (pure)."""
    return any(str(record.get("op") or "") != SKIPPED_OP for record in records)


def _retry_with_harness_discovery(records: list[dict[str, Any]]) -> bool:
    """Whether a skipped pass should retry with harness-scoped discovery (pure).

    The selected entity is always dispatched by ``processing_scope``, but a
    generated script can still run its own ``query_entities`` ranking/quota
    gate before ``for_each_entity`` and skip the isolated held-out entity. A
    stable source-failure skip (no document, no text, no match, extraction
    error) is a real per-entity outcome and is never retried. Any other skip
    reason is a script-side gate; the retry makes target-template discovery
    see only the current entity, mirroring production's processing scope.
    """
    skips = [record for record in records if str(record.get("op") or "") == SKIPPED_OP]
    if not skips or _has_measured_record(records):
        return False
    return all(str(record.get("reason") or "").strip().lower() not in _SOURCE_SKIP_REASONS for record in skips)


def _skip_evidence(records: list[dict[str, Any]]) -> dict[str, str]:
    """The recorded skip detail per held-out entity (pure), as the row's evidence.

    The script's own reason for proposing nothing is the one thing the operator
    needs to judge a missing prediction: "no STATE entity matched …" is
    actionable, an empty suggested value is not.
    """
    evidence: dict[str, str] = {}
    for record in records:
        if str(record.get("op") or "") != SKIPPED_OP:
            continue
        shared_id = next(iter(record_scope_ids(record)), "")
        detail = record.get("detail")
        text = "" if detail is None else str(detail).strip()
        # A `record_skipped(sid, "no_match")` carries no detail of its own; the
        # stable reason still says WHY in the row instead of leaving it blank.
        if shared_id and not text:
            text = skip_reason_label(str(record.get("reason") or "")).strip()
        if shared_id and text:
            evidence[shared_id] = text
    return evidence


def _missing_rows(
    rows: list[Suggestion],
    validation: ValidationSet,
    evidence: dict[str, str] | None = None,
    fallback_by_entity: dict[str, str] | None = None,
) -> list[Suggestion]:
    """One row per frozen label the script produced NO measured value for (pure).

    Without it a held-out entity the script silently skipped would vanish from
    the table while still counting as a wrong/missing prediction in the score —
    the operator would read a number they cannot trace to a row. The row carries
    the measured property and the frozen label, so the table shows the exact
    comparison the score made.

    The check is per MEASURED label, not per entity: a script that proposed
    another property for a held-out entity still proposed nothing for the one
    being scored, and that missing prediction needs its own row.

    ``fallback_by_entity`` is the per-entity pass-level reason (the script
    crashed or stopped at its LLM budget on that entity): a row whose entity has
    no recorded skip of its own still says why nothing was proposed instead of
    showing a blank evidence cell.
    """
    evidence = evidence or {}
    fallback_by_entity = fallback_by_entity or {}
    per_language = validation.is_per_language()
    measured = {
        (row.shared_id, row.language if per_language else None)
        for row in rows
        if row.property_name == validation.property_name
    }
    placeholder: list[Suggestion] = []
    for key, expected in validation.labels.items():
        if is_blank(expected):
            continue
        shared_id, language = split_label_key(key)
        if shared_id not in validation.shared_ids or (shared_id, language if per_language else None) in measured:
            continue
        row = Suggestion(
            run_id=validation.run_id,
            shared_id=shared_id,
            op="update",
            property_name=validation.property_name,
            language=language if per_language else None,
            proposed_value=None,
            context=evidence.get(shared_id) or fallback_by_entity.get(shared_id),
        )
        placeholder.append(_with_frozen_label(row, validation))
    return placeholder


def _with_frozen_label(row: Suggestion, validation: ValidationSet) -> Suggestion:
    """A validation row whose ``current_value`` is Uwazi's FROZEN label (pure).

    The pass records only what the script proposed, so its ``current_value`` is
    empty. The review surfaces must show the label the score is measured
    against right beside the suggestion — otherwise the operator cannot tell
    whether the extraction is right, and the row would read as a proposal with
    no counterpart. The label is never re-read here: the set froze it.

    A LANGUAGE-INDEPENDENT property has one label per entity (the set froze it
    under the language it was sampled in, while the row carries no language),
    which is why the lookup goes through :meth:`ValidationSet.label_for` instead
    of the raw key. The verdict uses the score's own comparison rule
    (:func:`values_match`) so the Match column cannot disagree with the number.
    """
    label = validation.label_for(row.shared_id, row.language)
    update: dict[str, Any] = {"is_validation": True, "current_value": label}
    # A row with NO proposal is a missing prediction, not a wrong one, and an
    # entity the set holds no label for is not judged at all: both keep the
    # verdict None ("nothing to compare") so the table never paints a script
    # that proposed nothing as having proposed the wrong value.
    update["match"] = (
        None
        if is_blank(label) or is_blank(row.proposed_value)
        else values_match(label, row.proposed_value, validation.property_type)
    )
    return row.model_copy(update=update)


__all__ = ["ValidationEvaluationUseCase"]
