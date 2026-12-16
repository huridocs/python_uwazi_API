"""Run the PLANNING pass: real reads, recorded writes → the review table.

A planning pass is exactly a dry run (``build_dry_run_namespace``: real reads
against Uwazi, every write recorded and never sent) whose recorded would-be
writes are persisted as reviewable :class:`Suggestion` rows. Nothing here can
mutate Uwazi — the operator's Run action performs the writes later,
deterministically, under the backup intercept:

- **LLM helpers ARE bound**, under the budget the operator approved at task
  creation (the wizard's request cap + dollar cap). The generated script may
  call ``llm_complete``/``llm_map`` to compute values pure Python cannot; a
  breach halts the pass cleanly, keeping every row recorded before the halt
  (``ABORTED`` pass status). When no budget is wired the helpers refuse
  loudly instead (scripts that avoid the LLM tool run identically).
- **Subset scoping.** A chosen ``entity_scope`` post-filters the discovery
  helpers, so the identical script plans over only those entities.
- **Current-value hydration.** Records carry no before-state, so the pass
  fetches the touched entities' raws afterwards and compares each proposed
  value against the live one — that comparison IS the accuracy score the
  review UI shows.

Progress is written to the pass row as the pass runs, so the UI can poll
done/total while a 10 000-entity pass is in flight.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from typing import Any

from loguru import logger

from uwazi_admin_agent.configuration import BATCHED_READ_CHUNK_SIZE
from uwazi_admin_agent.domain.entity_dates import EntityDateScope, epoch_ms
from uwazi_admin_agent.domain.llm_budget import LlmBudget, LlmLedger, LlmUsage
from uwazi_admin_agent.domain.plan_intent import TABLE_CHANGE_OPS, PlanOutcome, plan_outcome, plan_refusal
from uwazi_admin_agent.domain.property_evidence import basis_context_text
from uwazi_admin_agent.domain.review_refresh import ReconciliationSummary
from uwazi_admin_agent.domain.suggestion import (
    INFO_OP,
    PROPERTY_OPS,
    SKIPPED_OP,
    TITLE_PROPERTY,
    PredictionAttemptStatus,
    PredictionPass,
    Suggestion,
    SuggestionFilter,
    SuggestionStatus,
)
from uwazi_admin_agent.domain.suggestion_scoring import (
    compare_values,
    drop_unchanged_property_rows,
    records_in_scope,
    records_to_suggestions,
    value_in_language,
)
from uwazi_admin_agent.domain.transient_errors import is_transient_error
from uwazi_admin_agent.ports.entity_repository_port import EntityRepositoryPort
from uwazi_admin_agent.ports.file_repository_port import FileRepositoryPort
from uwazi_admin_agent.ports.llm_runtime_port import LlmRuntimePort
from uwazi_admin_agent.ports.property_type_port import PropertyTypeLookupPort
from uwazi_admin_agent.ports.segmentation_repository_port import SegmentationRepositoryPort
from uwazi_admin_agent.ports.suggestion_store_port import SuggestionStorePort
from uwazi_admin_agent.ports.template_label_port import TemplateLabelPort
from uwazi_admin_agent.ports.text_cache_port import TextCachePort
from uwazi_admin_agent.ports.translation_port import TranslationPort
from uwazi_admin_agent.ports.url_fetcher_port import UrlFetcherPort
from uwazi_admin_agent.use_cases.pass_memory import PassMemoryWatchdog, check_pass_memory, rss_report
from uwazi_admin_agent.use_cases.script_exec_namespace import build_dry_run_namespace, run_script_sync
from uwazi_admin_agent.use_cases.throttle_controller import ThrottleController
from uwazi_agent.ports.entity_api_port import EntityApiPort


def _extract_property(raw: dict[str, Any], property_name: str, language: str | None = None) -> Any:
    """Pull a property's current value for ONE LANGUAGE out of a raw entity (pure).

    ``_title`` reads the raw's ``title``; any other name reads
    ``raw["metadata"][name]``, narrowed to ``language`` when the row is a
    per-language one (so a translated row compares against its own language's
    text, not the whole list). Both return None when absent — the "new value"
    case the accuracy score reports as neither match nor mismatch.
    """
    if property_name == TITLE_PROPERTY:
        return raw.get("title")
    metadata = raw.get("metadata")
    if not isinstance(metadata, dict):
        return None
    return value_in_language(metadata.get(property_name), language)


def _fetch_raws(
    entity_repository: EntityRepositoryPort,
    pairs: set[tuple[str, str]],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Fetch each ``(sharedId, language)`` raw once, concurrently, through the cached repository.

    A row must read ITS OWN language: Uwazi picks the entity-language row with
    the ``locale`` cookie, so fetching every entity with the default language
    made a Spanish suggestion compare against — and display — the English
    value. The pair is the cache key for the same reason.

    A failed entity/language is skipped (logged), never fatal: hydration is
    display and comparison context, and a row without it still records and
    still runs.

    This read runs on EVERY Run (preflight) and once per planning pass
    (hydration), so it is fanned out through the same bounded, 429-aware pool
    the script helpers use — one worker per task, each with its own loop, since
    the raw repositories are async by signature but block inside.
    """
    raws: dict[tuple[str, str], dict[str, Any]] = {}
    ordered = sorted(pairs)
    if not ordered:
        return raws

    # SEQUENTIAL on the caller's thread: a real post-scan hydration reached
    # 8 GB doing these same reads through a ThreadPoolExecutor (the stacks
    # showed the pool workers stuck in urllib3 while every result accumulated),
    # while the identical blocking fetch on the pass's own thread — the one that
    # read 6 000+ pages flat during the scan — did not grow. The pass calls this
    # in chunks, so only one chunk's raws exist at a time.
    loop = asyncio.new_event_loop()
    try:
        for shared_id, language in ordered:
            try:
                raws[(shared_id, language)] = loop.run_until_complete(
                    entity_repository.get_raw_by_shared_id(shared_id, language)
                )
            except Exception as exc:  # noqa: BLE001 — hydration is context, never fatal
                logger.warning("raw fetch failed for shared_id={} language={}: {}", shared_id, language, exc)
    finally:
        loop.close()
    return raws


def _raw_language(suggestion: Suggestion, default_language: str) -> str:
    """The entity-language row a suggestion's current value lives on (pure)."""
    return suggestion.language or default_language


def _unprocessed_skip_reason(ledger: LlmLedger, error: str | None, aborted: bool) -> str:
    """Stable skip reason for a scoped entity a stopped pass never processed (pure)."""
    if not aborted:
        return "pass_error"
    if error and error.startswith("PassMemoryExceeded"):
        return "memory_limit_exceeded"
    if ledger.exceeded:
        return "budget_exceeded"
    return "pass_error"


def _unprocessed_detail(error: str | None, reason: str) -> str | None:
    """A short operator-facing detail for the synthetic excluded row (pure)."""
    text = (error or "").strip()
    if text:
        first_line = text.splitlines()[0].strip()
        if first_line:
            return first_line[:300]
    return {
        "budget_exceeded": "The task stopped after reaching its AI budget limit.",
        "memory_limit_exceeded": "The task stopped after reaching its memory limit.",
    }.get(reason)


def _template_label(
    template_labels: TemplateLabelPort | None,
    raw: dict[str, Any],
) -> str | None:
    """The entity's template LABEL — never the raw's template id (pure).

    A raw entity's ``template`` is the template's Mongo id ("5bfbb1a0…"), which
    is meaningless to an operator reading the review table. Resolving it through
    the templates list yields the name Uwazi displays ("MATTER"), which is also
    what the write payload expects (``get_by_name`` first). No lookup wired, or
    an unresolvable value ⇒ the raw value is kept rather than blanking the column.
    """
    value = str(raw.get("template") or raw.get("template_name") or "").strip()
    if not value:
        return None
    if template_labels is None:
        return value
    return template_labels.label_for(value) or value


def _apply_hydration(
    suggestions: list[Suggestion],
    raws: dict[tuple[str, str], dict[str, Any]],
    default_language: str,
    template_labels: TemplateLabelPort | None = None,
    property_types: dict[str, str] | None = None,
    type_lookup: Callable[[str], dict[str, str]] | None = None,
    indexes: list[int] | None = None,
) -> None:
    """Fill each row from the raw of ITS OWN entity-language pair (pure).

    Split out from :func:`hydrate_current_values` so the language pairing is
    testable without I/O: ``raws`` is keyed ``(sharedId, language)`` and a
    Spanish row reads the ``es`` raw. When Uwazi answers a missing language
    with its default row (the raw says ``language="en"``), that value belongs
    to another language and must not be shown as this row's current value — the
    row is a new translation, so ``current_value`` stays ``None``.

    ``property_types`` (property name → Uwazi type) is what lets the match
    comparison read a multiselect as a SET of labels and a relationship as a set
    of sharedIds. Without it a relationship proposal (bare ids) never equals the
    stored ``{"value": id, "label": title}`` entry, and the table showed every
    correct link as a pending change instead of a match.

    ``type_lookup`` is the fallback for a record that does not name its
    template: it resolves the property types of the entity's OWN template, so a
    script that omitted ``template_name`` still gets an honest match verdict
    rather than a permanently "new" row.
    """
    types = dict(property_types or {})
    resolved_by_template: dict[str, dict[str, str]] = {}
    positions = list(range(len(suggestions))) if indexes is None else list(indexes)
    for index in positions:
        suggestion = suggestions[index]
        if suggestion.op == INFO_OP:
            # Display-only rows name no entity, so there is nothing to hydrate.
            continue
        if not suggestion.shared_id or suggestion.shared_id.startswith("dry-created-"):
            continue
        raw = raws.get((suggestion.shared_id, _raw_language(suggestion, default_language)))
        if raw is None:
            continue
        updates: dict[str, Any] = {}
        # The entity's own dates feed the "Date added" / "Date modified" filters;
        # a raw carries them as Uwazi epochs, a for_each_entity snapshot as ISO.
        created_ms = epoch_ms(raw.get("creationDate"))
        modified_ms = epoch_ms(raw.get("editDate"))
        if created_ms is not None:
            updates["entity_created_ms"] = created_ms
        if modified_ms is not None:
            updates["entity_modified_ms"] = modified_ms
        if suggestion.basis and not suggestion.context:
            # The value was inferred from the entity's OWN data, so there is no
            # document passage to show. The evidence IS those properties' live
            # values — capture them as the row's context, so the review table
            # can show the input text the operator must check without opening
            # the entity window for every row.
            labels = (
                template_labels.property_labels(suggestion.template_name)
                if template_labels is not None and suggestion.template_name
                else {}
            )
            evidence = basis_context_text(raw, suggestion.basis, labels)
            if evidence:
                updates["context"] = evidence
        if suggestion.property_name is not None and suggestion.op in PROPERTY_OPS:
            raw_language = raw.get("language")
            answered_other_row = bool(
                suggestion.language and isinstance(raw_language, str) and raw_language != suggestion.language
            )
            current = None if answered_other_row else _extract_property(raw, suggestion.property_name, suggestion.language)
            updates["current_value"] = current
            updates["match"] = compare_values(
                suggestion.proposed_value,
                current,
                _type_of(suggestion.property_name, types, raw, type_lookup, resolved_by_template),
            )
        if not suggestion.entity_title:
            updates["entity_title"] = str(raw.get("title") or "")
        if not suggestion.template_name:
            updates["template_name"] = _template_label(template_labels, raw)
        if updates:
            suggestions[index] = suggestion.model_copy(update=updates)


def _type_of(
    property_name: str,
    types: dict[str, str],
    raw: dict[str, Any],
    lookup: Callable[[str], dict[str, str]] | None,
    cache: dict[str, dict[str, str]],
) -> str | None:
    """One property's Uwazi type, from the record's templates or the entity's own (pure-ish).

    The records name their template, so ``types`` normally answers. A record
    that omitted it falls back to the raw entity's ``template`` id — resolved
    once per template per pass — so the match comparison still knows a
    relationship from a paragraph.
    """
    known = types.get(property_name)
    if known:
        return known
    template = raw.get("template") if isinstance(raw, dict) else None
    if not lookup or not isinstance(template, str) or not template:
        return None
    if template not in cache:
        try:
            cache[template] = dict(lookup(template))
        except Exception as exc:  # noqa: BLE001 — a lookup failure degrades to "unknown"
            logger.warning("could not resolve the property types of template {}: {}", template, exc)
            cache[template] = {}
    return cache[template].get(property_name)


def hydrate_current_values(
    entity_repository: EntityRepositoryPort | None,
    suggestions: list[Suggestion],
    default_language: str,
    template_labels: TemplateLabelPort | None = None,
    property_types: dict[str, str] | None = None,
    type_lookup: Callable[[str], dict[str, str]] | None = None,
    snapshots: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Fill each row's before-state and its display identity from the live raws.

    Records carry no before-state, so the pass fetches the touched entities
    (batched, through the cached repository) — one fetch per entity-language
    pair — and reads the same key the row proposes IN THE ROW'S language.
    EVERY row that names a real entity is hydrated, not only the property ones:
    whole-entity records (``delete``/``publish``/``set_publish_status``/
    ``create_relationships``) carry no title and no template at all, so
    skipping them is what left the review table showing a bare sharedId and an
    empty Template column. Titles and template labels come from the raw (the
    template id resolved through ``template_labels``); a title/template the
    record already carried always wins — hydration only fills the gaps.
    Mutates the rows in place — they are about to be persisted. Module-level so
    other dry-run passes reuse the exact same hydration.
    """
    if entity_repository is None:
        return
    indexes = [
        index
        for index, s in enumerate(suggestions)
        if s.op != INFO_OP and s.shared_id and not s.shared_id.startswith("dry-created-")
    ]
    if not indexes:
        return
    # CHUNKED: fetch one batch of raws, apply it, and drop it before the next.
    # Holding every raw (and every in-flight future) of a 6 000-row pass at once
    # is what turned the post-scan phase into an 8 GB spike.
    known = snapshots or {}
    chunk = max(1, BATCHED_READ_CHUNK_SIZE)
    for start in range(0, len(indexes), chunk):
        batch = indexes[start : start + chunk]
        pairs: set[tuple[str, str]] = set()
        raws: dict[tuple[str, str], dict[str, Any]] = {}
        for index in batch:
            suggestion = suggestions[index]
            language = _raw_language(suggestion, default_language)
            snapshot = known.get(suggestion.shared_id)
            if snapshot is not None:
                # The scan already read this entity: rebuild the raw SHAPE the
                # hydration expects from it (no HTTP at all).
                raws[(suggestion.shared_id, language)] = {
                    "sharedId": suggestion.shared_id,
                    "title": snapshot.get("title") or "",
                    "metadata": snapshot.get("metadata") or {},
                    "language": language,
                    "template": snapshot.get("template_name"),
                    "creationDate": snapshot.get("creation_date"),
                    "editDate": snapshot.get("edit_date"),
                }
            else:
                pairs.add((suggestion.shared_id, language))
        if pairs:
            raws.update(_fetch_raws(entity_repository, pairs))
        _apply_hydration(
            suggestions,
            raws,
            default_language,
            template_labels,
            property_types,
            type_lookup,
            indexes=batch,
        )
        logger.debug("hydration: {}/{} rows", min(start + chunk, len(indexes)), len(indexes))


class GeneratePredictionsUseCase:
    """Produce reviewable suggestions from a script's recorded writes."""

    def __init__(
        self,
        entity_api: EntityApiPort | None,
        entity_repository: EntityRepositoryPort | None,
        file_repository: FileRepositoryPort | None,
        segmentation_repository: SegmentationRepositoryPort | None,
        url_fetcher: UrlFetcherPort | None,
        suggestion_store: SuggestionStorePort,
        llm_runtime: LlmRuntimePort | None = None,
        default_language: str = "en",
        template_labels: TemplateLabelPort | None = None,
        translation_port: TranslationPort | None = None,
        property_types: PropertyTypeLookupPort | None = None,
        llm_cache: TextCachePort | None = None,
    ) -> None:
        # The LLM runtime the script's llm_complete/llm_map helpers ride, under
        # the budgeted ledger built per pass below. None → loud refusal stubs.
        self._llm_runtime = llm_runtime
        self._entity_api = entity_api
        self._entity_repository = entity_repository
        self._file_repository = file_repository
        self._segmentation_repository = segmentation_repository
        self._url_fetcher = url_fetcher
        self._store: SuggestionStorePort = suggestion_store
        self._default_language = default_language
        self._template_labels = template_labels
        # The script helpers' translate_text rides this; None → loud unwired stub.
        self._translation_port = translation_port
        # The template property TYPES: what tells the recording path whether a
        # change is per-language (the free-text types) or one shared value.
        # None → the value's own shape decides, which agrees with the rule for
        # every type the write contract writes as a bare value.
        self._property_types = property_types
        # Content-addressed cache for the script's LLM calls: a refresh reuses
        # answers for unchanged inputs and pays nothing for the hits.
        self._llm_cache = llm_cache
        # Set by a reconcile refresh so the caller can report what changed.
        self.last_reconciliation: ReconciliationSummary | None = None
        # What the LAST pass's plan amounted to after hydration: how many rows
        # are runnable, how many were dropped as already-applied, and whether the
        # plan was refused. The caller reports it instead of a row count that
        # hides "everything was already up to date".
        self.last_plan_outcome: PlanOutcome | None = None

    def _property_types_for(self, records: list[dict[str, Any]]) -> dict[str, str]:
        """``{property_name: property_type}`` for the templates these records touch.

        The recording path needs the types to tell a per-language property from
        a shared one, and the templates come from the records themselves (the
        script names the template it writes to). One lookup per template, on
        the CACHED templates read the label lookup already performs — so this
        costs no extra request. No lookup wired, or a template that cannot be
        resolved, contributes nothing: the value's own shape decides then.
        """
        if self._property_types is None:
            return {}
        templates: list[str] = []
        for record in records:
            name = str(record.get("template_name") or "").strip()
            if name and name not in templates:
                templates.append(name)
        types: dict[str, str] = {}
        for template in templates:
            types.update(self._property_types.property_types(template))
        return types

    async def run(
        self,
        script: str,
        run_id: str,
        budget: LlmBudget,
        entity_scope: list[str] | None = None,
        plan_kind: str | None = None,
        is_validation_pass: bool = False,
        exclude_scope: set[str] | None = None,
        hidden_property: str | None = None,
        entity_dates: EntityDateScope | None = None,
        missing_shared_ids: Iterable[str] | None = None,
        processing_scope: list[str] | None = None,
        discovery_templates: list[str] | None = None,
    ) -> PredictionPass:
        """Run one prediction pass and persist its suggestions.

        Returns the terminal pass row (``COMPLETED``/``ABORTED``/``FAILED``).
        A budget abort does NOT raise: the aborted pass row plus the kept
        suggestions ARE the user-facing result. Any other script error — and
        any INTENT violation (``plan_intent_problem``: a ``changes`` plan that
        records only display-only info rows, or a ``query`` plan that records
        writes) — is recorded as ``FAILED`` and re-raised, BEFORE anything is
        merged into the table. The previous table therefore survives, instead
        of being replaced by rows the operator cannot run.

        The result is ALWAYS merged into the run's ONE live table by
        :meth:`SuggestionStorePort.reconcile_suggestions` (the pure rules live
        in :mod:`uwazi_admin_agent.domain.review_refresh`): a first pass finds
        an empty table, so every recorded row is a new identity and lands
        PENDING, and a later pass over the same scope refreshes the rows it
        still produces and retires the ones it no longer does.

        ``missing_shared_ids`` names entities a caller's live check found gone
        from Uwazi (the review table's sync). When they are EVERY entity the
        run has a row for, a pass that records nothing is the correct
        reconciliation — the rows are deleted — not a failed generation, so the
        intent gate accepts it instead of refusing the sync.
        """
        started = time.monotonic()
        # The generation turn before this pass is not memory-guarded while it
        # runs; if it already carried the process over the ceiling, abort HERE
        # (cleanly, with the reason) instead of letting the scan inherit the
        # growth and be killed by the kernel.
        check_pass_memory()
        scope = list(entity_scope) if entity_scope is not None else None
        excluded = set(exclude_scope or ())
        if not is_validation_pass:
            # A production pass never reads the run's holdout entities: the
            # review table must not propose writes for them, and the rows the
            # validation pass owns must stay untouched (the store protects them
            # too, this keeps them out of the plan in the first place).
            excluded -= set(scope or ())
        processing = set(processing_scope) if processing_scope is not None else None
        if not is_validation_pass and processing is not None:
            processing -= excluded
            if scope is not None:
                processing &= set(scope)
        now = datetime.now(timezone.utc)
        entities_total = len(processing) if processing is not None else (len(scope) if scope is not None else 0)
        existing_pass = self._store.get_pass(run_id)
        pass_row = (
            existing_pass.model_copy(
                update={
                    "status": PredictionAttemptStatus.RUNNING,
                    "budget": budget,
                    "spent": LlmUsage(),
                    "entities_total": entities_total,
                    "entities_done": 0,
                    "entity_scope": scope,
                    "error": None,
                    "finished_at": None,
                }
            )
            if existing_pass is not None
            else PredictionPass(
                run_id=run_id,
                status=PredictionAttemptStatus.RUNNING,
                budget=budget,
                entities_total=entities_total,
                entity_scope=scope,
                created_at=now,
            )
        )
        self._store.save_pass(pass_row)

        ledger = LlmLedger(budget)
        records: list[dict[str, Any]] = []
        result, error, aborted = await asyncio.to_thread(
            self._run_script,
            script,
            records,
            ledger,
            run_id,
            scope,
            excluded,
            hidden_property,
            entity_dates,
            processing,
            discovery_templates,
        )
        raw_change_ops = sum(1 for record in records if str(record.get("op") or "") in TABLE_CHANGE_OPS)
        scope_all_held_out = False
        if processing is not None:
            records = records_in_scope(records, processing)
            if error is None and not aborted:
                if not processing:
                    # Every entity of the change population is in the validation
                    # holdout (or no longer in the task scope): the production
                    # table is empty by design, not a script failure. This must
                    # not depend on ``raw_change_ops`` — a script using
                    # ``for_each_entity`` sees the empty processing scope and
                    # records only its summary info row, which the intent gate
                    # would otherwise refuse as a failed generation.
                    scope_all_held_out = True
                    logger.info(
                        "prediction pass run={}: change population is empty; accepting an empty production table",
                        run_id,
                    )
                else:
                    kept_change_ops = sum(1 for record in records if str(record.get("op") or "") in TABLE_CHANGE_OPS)
                    kept_skipped = any(str(record.get("op") or "") == SKIPPED_OP for record in records)
                    if raw_change_ops and not kept_change_ops and not kept_skipped:
                        sample = ", ".join(sorted(processing)[:5])
                        message = (
                            f"The script recorded {raw_change_ops} change operation(s), but none for the "
                            f"task's change population ({len(processing)} "
                            f"{'entity' if len(processing) == 1 else 'entities'}: {sample}). "
                            "Operations for entities outside that population were discarded, so there is "
                            "nothing to run for this task. The script must cover the scoped entities: use "
                            "`for_each_entity(handler)` (the harness dispatches exactly the scoped entities) "
                            "or `query_entities(mode='by_ids', shared_ids=[...])`."
                        )
                        logger.warning("prediction pass REFUSED run={}: {}", run_id, message)
                        final = pass_row.model_copy(
                            update={
                                "status": PredictionAttemptStatus.FAILED,
                                "spent": ledger.snapshot(),
                                "error": message,
                                "refused_commit": True,
                                "finished_at": datetime.now(timezone.utc),
                            }
                        )
                        self._store.save_pass(final)
                        raise PredictionPassError(message, refused=False)
        # 1. RENDER the plan into the rows the table would show. Hydration is what
        #    reveals that a proposed value equals the stored one; the outcome
        #    filter turns such rows into display-only ``matched`` evidence. Both
        #    must run BEFORE the gate can judge.
        rss_report("scan finished, building review rows")
        types = await asyncio.to_thread(self._property_types_for, records)
        suggestions = records_to_suggestions(run_id, records, property_types=types)
        if is_validation_pass:
            # Every row this pass records is HOLDOUT EVIDENCE, never work: the
            # table shows it for scoring and the apply path refuses it.
            suggestions = [row.model_copy(update={"is_validation": True}) for row in suggestions]
        # The streaming driver recorded each entity's current row while it was
        # already in hand; hydrate from that instead of re-fetching the whole
        # scope (the fetch phase is what reached 8 GB).
        snapshots: dict[str, dict[str, Any]] = {}
        for record in records:
            snapshot = record.get("_current")
            shared_id = record.get("shared_id")
            if isinstance(snapshot, dict) and isinstance(shared_id, str) and shared_id not in snapshots:
                snapshots[shared_id] = snapshot
        property_types = self._property_types.property_types if self._property_types is not None else None
        if suggestions:
            await asyncio.to_thread(
                hydrate_current_values,
                self._entity_repository,
                suggestions,
                self._default_language,
                self._template_labels,
                types,
                property_types,
                snapshots,
            )
            suggestions = drop_unchanged_property_rows(suggestions)

        # A stopped pass (LLM budget/memory abort or script error) still has a
        # DEFINED scope. Every scoped entity it did not reach must appear in the
        # review table as an explicit display-only exclusion instead of
        # vanishing: an operator looking at a partial table cannot tell which
        # entities were skipped because nothing matched vs never processed.
        if not is_validation_pass and (aborted or error is not None):
            scope_targets: set[str] | None = None
            if processing is not None:
                scope_targets = set(processing)
            elif scope is not None:
                scope_targets = set(scope)
            if scope_targets:
                represented = {row.shared_id for row in suggestions if row.shared_id in scope_targets}
                missing_ids = sorted(scope_targets - represented)
                if missing_ids:
                    reason = _unprocessed_skip_reason(ledger, error, aborted)
                    detail = _unprocessed_detail(error, reason)
                    unprocessed = [
                        Suggestion(
                            run_id=run_id,
                            shared_id=shared_id,
                            op=SKIPPED_OP,
                            property_name=None,
                            language=None,
                            proposed_value=detail,
                            skip_reason=reason,
                            status=SuggestionStatus.PENDING,
                            created_at=now,
                        )
                        for shared_id in missing_ids
                    ]
                    await asyncio.to_thread(
                        hydrate_current_values,
                        self._entity_repository,
                        unprocessed,
                        self._default_language,
                        self._template_labels,
                        types,
                        property_types,
                        snapshots,
                    )
                    suggestions.extend(unprocessed)
                    logger.warning(
                        "prediction pass marked {} unprocessed scoped entit{} as excluded run={} reason={}",
                        len(unprocessed),
                        "y" if len(unprocessed) == 1 else "ies",
                        run_id,
                        reason,
                    )

        # 2. THE INTENT GATE — judged on those RENDERED rows, never on the raw
        #    records: a script can record hundreds of correct writes whose every
        #    value Uwazi already holds, and the filter turns them all into
        #    display-only matches. A record-level check passed exactly such a
        #    run. (A budget abort and a script error keep their own handling
        #    below.)
        refusal: str | None = None
        if error is None and not aborted and not scope_all_held_out:
            refusal = plan_refusal(records, suggestions, plan_kind, result)
            if refusal is not None and missing_shared_ids and self._every_row_missing(run_id, missing_shared_ids):
                # The script can no longer produce a row for ANY entity the
                # table holds: they were all deleted in Uwazi. Deleting the
                # stale rows is the reconciliation, not a failed generation.
                logger.info(
                    "prediction pass run={}: accepting an empty plan; every tabled entity is gone from Uwazi",
                    run_id,
                )
                refusal = None
        if refusal is not None:
            logger.warning("prediction pass REFUSED run={}: {}", run_id, refusal)
            final = pass_row.model_copy(
                update={
                    "status": PredictionAttemptStatus.FAILED,
                    "spent": ledger.snapshot(),
                    "error": refusal,
                    "refused_commit": True,
                    "finished_at": datetime.now(timezone.utc),
                }
            )
            self._store.save_pass(final)
            raise PredictionPassError(refusal)

        # 3. WHY THE TABLE CAN LOOK EMPTY. A script may record hundreds of correct
        #    changes that Uwazi ALREADY holds, and the no-op filter drops every
        #    one. What survives is only the script's failure/skip info rows, so the
        #    operator sees "105 entities could not be processed" and concludes the
        #    run did nothing (the reported case: 448 DOCUMENTs, all 448 already
        #    carrying their document_ref). The table must SAY that the work is
        #    already done instead of leaving the failure list as its only content.
        outcome = plan_outcome(records, suggestions)
        logger.info(
            "prediction pass run={} outcome: changes={} matched={} skipped={} info={} files={}",
            run_id,
            outcome.change_rows,
            outcome.matched_rows,
            outcome.skipped_rows,
            outcome.info_rows,
            outcome.file_rows,
        )
        if outcome.only_dropped_no_ops and not outcome.matched_rows:
            # A legacy/foreign row set that dropped every no-op without emitting
            # matched evidence still deserves an explicit explanation. A normal
            # pass now keeps one ``matched`` row per entity, so this synthetic
            # summary must NOT be added beside them: it would hide the actual
            # per-entity results behind one paragraph again.
            message = (
                f"Nothing to run: all {outcome.unchanged_rows} proposed change(s) already match the "
                "current values in Uwazi. The entities are up to date — this is a successful plan "
                "with no pending writes, not a failure."
            )
            suggestions.append(
                Suggestion(
                    run_id=run_id,
                    shared_id="plan-summary",
                    op=INFO_OP,
                    # The Target column reads ``entity_title`` for an info row, and
                    # info rows are never hydrated — so the headline must be here.
                    entity_title=message,
                    property_name=None,
                    proposed_value=message,
                    status=SuggestionStatus.PENDING,
                    created_at=now,
                )
            )
            logger.info(
                "prediction pass run={}: every recorded change was already applied ({} rows dropped)",
                run_id,
                outcome.unchanged_rows,
            )

        self.last_reconciliation = await asyncio.to_thread(
            self._store.reconcile_suggestions,
            run_id,
            suggestions,
            scope,
        )
        self.last_plan_outcome = outcome

        spent = ledger.snapshot()
        if aborted:
            logger.warning(
                "prediction pass ABORTED run={} after {:.1f}s: {}",
                run_id,
                time.monotonic() - started,
                error,
            )
            final = pass_row.model_copy(
                update={
                    "status": PredictionAttemptStatus.ABORTED,
                    "spent": spent,
                    "entities_done": len(scope) if scope is not None else len({s.shared_id for s in suggestions}),
                    "error": error,
                    "finished_at": datetime.now(timezone.utc),
                }
            )
            self._store.save_pass(final)
            return final

        if error is not None:
            final = pass_row.model_copy(
                update={
                    "status": PredictionAttemptStatus.FAILED,
                    "spent": spent,
                    "error": error,
                    "finished_at": datetime.now(timezone.utc),
                }
            )
            self._store.save_pass(final)
            # A script CRASH, not a refusal: the creation flow may spend ONE
            # repair round on it (the traceback re-opens the authoring turn).
            # A TRANSIENT upstream failure (an exhausted HTTP retry, a provider
            # 5xx) is NOT a script bug: re-authoring would burn a generation
            # turn on a correct script, so the caller retries the pass instead.
            raise PredictionPassError(error, refused=False, transient=is_transient_error(error))

        final = pass_row.model_copy(
            update={
                "status": PredictionAttemptStatus.COMPLETED,
                "spent": spent,
                "entities_total": len({s.shared_id for s in suggestions}),
                "entities_done": len({s.shared_id for s in suggestions}),
                "finished_at": datetime.now(timezone.utc),
            }
        )
        self._store.save_pass(final)
        logger.info(
            "prediction pass COMPLETED run={} suggestions={} entities={} in {:.1f}s",
            run_id,
            len(suggestions),
            final.entities_total,
            time.monotonic() - started,
        )
        return final

    # --- internals -----------------------------------------------------------

    def _every_row_missing(self, run_id: str, missing_shared_ids: Iterable[str]) -> bool:
        """Whether every entity the run has a row for is gone from Uwazi.

        Only then does an empty plan mean "the table is empty because its
        entities were deleted" rather than "the script stopped producing the
        work it used to": with even one live entity still tabled, a plan that
        records nothing is a failed generation and the gate must refuse it.
        """
        # Regular rows only: a validation (holdout) row is evidence, not work,
        # and its live entity must not keep a production table that is empty
        # because every production entity was deleted from being accepted.
        known = set(self._store.shared_ids(run_id, SuggestionFilter(is_validation=False)))
        gone = {str(one) for one in missing_shared_ids}
        return bool(known) and known <= gone

    def _run_script(
        self,
        script: str,
        records: list[dict[str, Any]],
        ledger: LlmLedger,
        run_id: str,
        scope: list[str] | None,
        excluded: set[str] | None = None,
        hidden_property: str | None = None,
        entity_dates: EntityDateScope | None = None,
        processing_scope: set[str] | None = None,
        discovery_templates: list[str] | None = None,
    ) -> tuple[str | None, str | None, bool]:
        """Execute the script on a worker thread's own loop (the sandbox pattern).

        Returns ``(result, error, aborted)`` where ``aborted`` distinguishes a
        budget halt (safe, expected, kept) from any other script error.
        """
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        done = 0
        base_row = self._store.get_pass(run_id) or PredictionPass(run_id=run_id, budget=ledger.budget)

        def progress(count: int) -> None:
            nonlocal done
            done += count
            self._store.save_pass(base_row.model_copy(update={"entities_done": done}))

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
                # apply_mode=True binds the REAL llm helpers when the runtime
                # is wired — the script's own llm_complete/llm_map calls, under
                # this pass's ledger. Without a runtime they are loud refusals.
                llm_runtime=self._llm_runtime,
                llm_ledger=ledger,
                llm_cache=self._llm_cache,
                apply_mode=self._llm_runtime is not None,
                entity_scope=set(scope) if scope is not None else None,
                exclude_scope=excluded or None,
                hidden_property=hidden_property,
                entity_dates=entity_dates,
                processing_scope=processing_scope,
                discovery_scope=processing_scope,
                discovery_templates=set(discovery_templates) if discovery_templates else None,
                # The streaming driver reports each page it reads, so a long
                # for_each_entity pass ticks entities_done instead of showing a
                # spinner for an hour.
                on_entities_read=progress,
            )
            # Out-of-band ceiling: a script can grow its own structures without
            # calling a guarded helper or the recorder (a real run reached
            # 18 GB that way). The watchdog injects PassMemoryExceeded into THIS
            # thread, so the abort lands even inside a pure Python loop.
            watchdog = PassMemoryWatchdog().start()
            try:
                result, error = run_script_sync(script, namespace)
            finally:
                watchdog.stop()
                rss_report("script finished")
        finally:
            loop.close()
        # A memory abort is a SAFE abort, exactly like a budget halt: it keeps
        # every row recorded before the ceiling and lets the pass finish as
        # ABORTED, instead of failing it and losing the work (and instead of
        # letting the host OOM killer end the server mid-pass).
        aborted = ledger.exceeded or (error or "").startswith("PassMemoryExceeded")
        return result, error, aborted


class PredictionPassError(RuntimeError):
    """The prediction script failed for a reason other than the LLM budget.

    ``refused`` separates the TWO failure kinds the pass can produce:

    - ``True`` — the INTENT GATE refused the plan (it contradicts its declared
      kind). That is the design answering the prompt; a caller must not try to
      "fix" it by re-authoring.
    - ``False`` — the script itself CRASHED (a model typo: the wrong helper
      name, an attribute the result object does not have). The traceback is the
      evidence an authoring repair round needs, which is what the creation flow
      runs once before giving up.

    ``transient`` marks the sub-case where the crash text is really an upstream
    failure (Uwazi/model 5xx, timeout, exhausted HTTP retry): the script may be
    correct, so the caller retries the PASS instead of asking the model to
    rewrite it.
    """

    def __init__(self, message: str, *, refused: bool = True, transient: bool = False) -> None:
        super().__init__(message)
        self.refused = refused
        self.transient = transient


__all__ = [
    "GeneratePredictionsUseCase",
    "PredictionPassError",
    "hydrate_current_values",
]
