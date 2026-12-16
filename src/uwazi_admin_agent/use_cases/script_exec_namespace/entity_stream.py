"""``for_each_entity``: the streaming driver that OWNS the loop.

The generated script used to own the iteration: it fetched the scope (or a page
of it), held the entities/segmentations/file bytes in its own lists, and only
then recorded. Memory therefore grew with the SCOPE and could not be bounded by
any helper — a real 7 000-entity pass reached several GB and the host OOM killer
took the server with it.

``for_each_entity`` inverts that. The TOOL pages the discovery, fetches one
entity's data, calls the script's tiny handler, records the outcome, and drops
everything before the next entity. The script never sees a list of the scope, so
there is nothing to accumulate: peak memory is one batch of small entity views
plus one entity's page text — flat in the number of entities.

The contract handed to the script:

    def handle(entity, read):
        text = read.page(1)                 # or read.segmentation()/files()/url_text()
        year = extract_year(text)           # the agent's pure logic
        if year is None:
            return {"skip": "no_match"}
        return {"metadata": {"year": year}, "context": first_date_line(text)}

    summary = for_each_entity(handle, template_name="Document",
                              filters=[{"property_name": "document_type", "values": []}])

The handler's return value is interpreted HERE (the script cannot get the
recording shape wrong):

- ``None`` — processed, nothing recorded
- ``{"skip": reason, "detail"?, "basis"?, "context"?}`` — a skipped row
- ``{"metadata": {...}, "context"?}`` — one update row (``op`` defaults to update)
- ``{"op": "delete" | "publish" | "unpublish"}`` — the whole-entity operation
- ``{"op": "create", "metadata": {...}, "title": ...}`` — one create

An exception raised by the handler is isolated to that entity: it is recorded as
``extraction_error`` and the pass continues.

The driver delegates every read and every record/write to the namespace's OWN
bound functions (looked up at call time), so it behaves identically in the
dry-run (recorded writes), the real exec (BackupIntercept writes) and the
scoped namespaces (holdout/target filters), with no second implementation of
the recording rules.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterable
from typing import Any

from loguru import logger

from uwazi_admin_agent.configuration import BATCHED_READ_CHUNK_SIZE, MAX_ENTITIES_READ_PER_PASS
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.llm_budget import LlmBudgetExceededError
from uwazi_admin_agent.use_cases.pass_memory import PassMemoryExceeded, check_pass_memory, current_rss_mb
from uwazi_admin_agent.use_cases.script_exec_namespace.scope import (
    evaluation_filters,
    strip_measured_property,
)
from uwazi_agent.domain.agent_search_filter import AgentSearchFilter
from uwazi_agent.ports.entity_api_port import EntityApiPort

#: Elasticsearch's ``index.max_result_window``: a page may never start at or
#: beyond it, and ``from + size`` must stay inside it. The driver stops there and
#: reports ``truncated`` instead of failing the whole pass.
MAX_RESULT_WINDOW: int = 10_000

#: Upper bound on one discovery page. The handler runs per entity afterwards, so a
#: page is only a memory unit (~100 small views); 500 is a generous ceiling.
MAX_PAGE_SIZE: int = 500


class EntityReader:
    """The per-entity accessor handed to ``handler`` as ``read``.

    Every method delegates to the namespace's bound helper of the same kind, so
    the holdout/target scoping and the ``hidden_property`` guard apply exactly as
    they do for a script that calls those helpers directly. Only ONE entity's
    data is ever in flight.
    """

    def __init__(self, shared_id: str, language: str, reads: dict[str, Any]) -> None:
        self._shared_id = shared_id
        self._language = language
        self._reads = reads

    @property
    def shared_id(self) -> str:
        return self._shared_id

    def page(self, page: int = 1) -> str | None:
        """That page's text (``None`` = no document/segmentation, ``""`` = empty page)."""
        text: str | None = self._reads["get_page_text"](self._shared_id, page, self._language)
        return text

    def segmentation(self) -> dict | None:
        """The whole primary-document segmentation (prefer :meth:`page` when one page suffices)."""
        segmentation: dict | None = self._reads["get_segmentation"](self._shared_id, self._language)
        return segmentation

    def files(self) -> list[dict]:
        """The entity's uploaded files (documents + attachments); ``[]`` when none."""
        files: list[dict] = self._reads["get_entity_files"](self._shared_id, self._language) or []
        return files

    def file_bytes(self, filename: str) -> bytes | None:
        """One file's raw bytes by storage filename (parse only the entity you are on)."""
        data: bytes | None = self._reads["get_file_bytes"](filename)
        return data

    def url_text(self) -> str | None:
        """The entity's source-page text, when it has no uploaded file."""
        text: str | None = self._reads["get_url_text"](self._shared_id, self._language)
        return text


def _entity_view(entity: dict[str, Any], language: str) -> dict[str, Any]:
    """The small dict the handler receives (pure)."""
    return {
        "shared_id": str(entity.get("shared_id") or ""),
        "title": entity.get("title") or "",
        "template_name": entity.get("template_name") or "",
        "language": entity.get("language") or language,
        "metadata": entity.get("metadata") or {},
        # The entity's Uwazi dates travel with the view so the post-scan
        # hydration can record them (the review's date filters) without a
        # second per-entity read.
        "creation_date": entity.get("creation_date"),
        "edit_date": entity.get("edit_date"),
    }


def _update_payload(view: dict[str, Any], outcome: dict[str, Any], language: str) -> dict[str, Any]:
    """The ``update_entities`` dict for one handler outcome (pure)."""
    context = outcome.get("context")
    if context is None:
        context = outcome.get("_context")
    payload: dict[str, Any] = {
        "shared_id": view["shared_id"],
        "template_name": view["template_name"],
        "metadata": outcome.get("metadata") or {},
        # The CURRENT row, captured while the entity is already in hand. The
        # post-scan hydration uses this instead of re-fetching every entity over
        # HTTP (that phase grew to 8 GB on a real pass).
        "_current": {
            "metadata": view["metadata"],
            "title": view.get("title"),
            "template_name": view["template_name"],
            "language": language,
            "creation_date": view.get("creation_date"),
            "edit_date": view.get("edit_date"),
        },
    }
    if context is not None:
        payload["context"] = context
    return payload


def _record_outcome(
    outcome: Any,
    *,
    view: dict[str, Any],
    language: str,
    namespace: dict[str, Any],
    summary: dict[str, int],
    pending_updates: list[dict[str, Any]],
) -> None:
    """Interpret one handler result and delegate the recording (never raises).

    UPDATE outcomes are collected in ``pending_updates`` and written per page:
    one bulk call instead of one call per entity keeps the recorder log (and the
    write path) proportional to the number of PAGES, not entities.
    """
    if outcome is None:
        summary["processed"] += 1
        return
    if not isinstance(outcome, dict):
        raise TypeError(f"handler must return None or a dict, got {type(outcome).__name__}")

    shared_id = view["shared_id"]
    if outcome.get("skip"):
        namespace["record_skipped"](
            shared_id,
            str(outcome["skip"]),
            title=view.get("title"),
            template_name=view["template_name"] or None,
            detail=outcome.get("detail"),
            basis=outcome.get("basis"),
            context=outcome.get("context"),
        )
        summary["skipped"] += 1
        summary["processed"] += 1
        return

    op = str(outcome.get("op") or "update").strip().lower()
    if op in {"delete", "publish", "unpublish"}:
        if op == "delete":
            namespace["delete_entities"]([shared_id])
        else:
            namespace[f"{op}_entities"]([shared_id])
        summary["recorded"] += 1
        summary["processed"] += 1
        return

    metadata = outcome.get("metadata")
    if not isinstance(metadata, dict) or not metadata:
        # An empty update is a no-op: record it with the script's reason when
        # given, else as "nothing matched" — never an empty write.
        namespace["record_skipped"](
            shared_id,
            str(outcome.get("reason") or "no_match"),
            title=view.get("title"),
            template_name=view["template_name"] or None,
            detail=outcome.get("detail"),
            context=outcome.get("context"),
        )
        summary["skipped"] += 1
        summary["processed"] += 1
        return

    if op == "create":
        payload = _update_payload(view, outcome, language)
        # A create has no shared_id (Uwazi assigns it); the source entity's own
        # id is provenance, not an input.
        payload.pop("shared_id", None)
        payload["title"] = outcome.get("title") or view.get("title")
        namespace["create_entities"]([payload], language)
        summary["recorded"] += 1
        summary["processed"] += 1
        return

    pending_updates.append(_update_payload(view, outcome, language))
    summary["recorded"] += 1
    summary["processed"] += 1


def _read_one(
    shared_id: str,
    *,
    entity_api: EntityApiPort,
    loop: asyncio.AbstractEventLoop,
    language: str,
) -> list[dict[str, Any]]:
    """Fetch ONE entity as the same full dict the discovery returns (apply runs)."""
    entities = loop.run_until_complete(
        entity_api.get_entities_by_shared_ids(shared_ids=[shared_id], language=language, limit=1)
    )
    return [entity.model_dump() for entity in entities]


def build_for_each_entity_helper(
    *,
    entity_api: EntityApiPort | None,
    loop: asyncio.AbstractEventLoop,
    namespace: dict[str, Any],
    default_language: str,
    entity_scope: set[str] | None = None,
    exclude_scope: set[str] | None = None,
    target_shared_id: str | None = None,
    entity_dates: EntityDateScope | None = None,
    on_progress: Callable[[int], None] | None = None,
    evaluation_scope: set[str] | None = None,
    evaluation_templates: set[str] | None = None,
    hidden_property: str | None = None,
    processing_scope: set[str] | None = None,
) -> Callable[..., dict[str, Any]]:
    """Build the ``for_each_entity`` bound into a namespace (real or dry-run).

    ``namespace`` is the namespace being built: every read/write/record call is
    resolved from it AT CALL TIME, so the wrappers applied after construction
    (scope, exclusion, hidden property) are honoured. ``entity_scope`` /
    ``exclude_scope`` filter the discovery ids; the per-entity readers are
    filtered again by the namespace wrappers themselves.

    ``entity_dates`` is the run's wizard date window: an out-of-scope entity is
    skipped BEFORE the handler runs, so its data is never read and nothing is
    recorded for it. The discovery pages still count as read (the filter is
    applied to what the search returned), and ``summary["filtered"]`` says how
    many were skipped this way.

    ``on_progress`` receives the number of entities each page read, so the pass
    row's ``entities_done`` ticks while a long stream runs (the operator sees the
    task moving instead of a spinner).

    ``evaluation_scope``/``evaluation_templates`` are the SCORING pass's frozen
    sample: those entities are dispatched FIRST, on top of the read budget, and
    the discovery's filter on the measured property is dropped (see
    :func:`~uwazi_admin_agent.use_cases.script_exec_namespace.scope.evaluation_filters`).
    The streaming path used to resolve its discovery directly and so never saw
    them: every held-out row came back with ``proposed_value=None``.

    ``hidden_property`` is the measured property whose STORED value no read may
    return (see ``strip_measured_property``): it applies here too, in the
    production planning pass as well, so a streamed script cannot restate the
    value the score compares it against.
    """
    scope = set(entity_scope) if entity_scope is not None else None
    excluded = set(exclude_scope or ())
    held_ids = set(evaluation_scope or ())
    held_templates = set(evaluation_templates or ())

    if entity_api is None:

        def for_each_entity_unwired(*args: Any, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError(
                "for_each_entity requires a wired entity_api (got None). "
                "Wire EntityApiPort into the runtime/execute use case to enable streaming extraction."
            )

        return for_each_entity_unwired

    def _visible(shared_id: str) -> bool:
        if scope is not None and shared_id not in scope:
            return False
        return shared_id not in excluded

    def for_each_entity(
        handler: Callable[[dict[str, Any], EntityReader], Any],
        *,
        template_name: str,
        filters: Iterable[AgentSearchFilter] | Iterable[dict[str, Any]] | None = None,
        language: str | None = None,
        batch_size: int | None = None,
        published: bool | None = None,
        max_entities: int | None = None,
    ) -> dict[str, Any]:
        """Stream the matching entities through ``handler``; record what it returns.

        ``handler(entity, read)`` is called ONCE per entity and its data is
        dropped before the next call. ``entity`` is a small dict
        (``shared_id``/``title``/``template_name``/``language``/``metadata``);
        ``read`` exposes :class:`EntityReader` (page/segmentation/files/
        file_bytes/url_text).

        Returns ``{"processed", "recorded", "skipped", "failed", "read",
        "truncated"}``: ``read`` counts the discovery rows consumed,
        ``truncated`` is True when the Elasticsearch 10k window or the per-pass
        read budget stopped the walk.
        """
        if not callable(handler):
            raise TypeError("for_each_entity(handler, ...): handler must be callable")
        if not template_name:
            raise ValueError("for_each_entity(...): template_name is required")

        from .reads import coerce_search_filters

        lang = language or default_language
        size = max(1, min(int(batch_size or BATCHED_READ_CHUNK_SIZE), MAX_PAGE_SIZE))
        budget = max(1, int(max_entities or MAX_ENTITIES_READ_PER_PASS))
        coerced = coerce_search_filters(list(filters) if filters else None)
        # The scoring pass: this template owns part of the frozen sample, so the
        # script's own "only where the measured property is empty" scope is
        # replaced by "these exact entities" (every held entity is on the wrong
        # side of that filter by construction).
        held = held_ids if not held_templates or template_name in held_templates else set()
        if held:
            coerced = evaluation_filters(coerced, hidden_property) or []

        summary: dict[str, Any] = {
            "processed": 0,
            "recorded": 0,
            "skipped": 0,
            "failed": 0,
            "read": 0,
            "filtered": 0,
            "truncated": False,
        }
        started = time.monotonic()
        reads = namespace
        reported = 0
        pending_updates: list[dict[str, Any]] = []
        #: Ids already dispatched in this call: the frozen sample goes first, so
        #: the discovery page that contains it must not process it twice.
        already: set[str] = set()

        def _flush_updates() -> None:
            if not pending_updates:
                return
            namespace["update_entities"](pending_updates, lang)
            pending_updates.clear()

        def _dispatch(entity: dict[str, Any], *, from_holdout: bool = False) -> None:
            view = _entity_view(entity, lang)
            if hidden_property:
                view = strip_measured_property(view, hidden_property)
            if not view["shared_id"]:
                return
            if from_holdout:
                # The frozen sample is already the set being scored: it was
                # date-scoped when it was sampled and it is never scoped/excluded
                # by the script's own discovery rules.
                already.add(view["shared_id"])
            else:
                if view["shared_id"] in already or not _visible(view["shared_id"]):
                    return
                if entity_dates is not None and not entity_dates.matches(view.get("creation_date")):
                    summary["filtered"] += 1
                    return
            check_pass_memory()
            try:
                outcome = handler(view, EntityReader(view["shared_id"], lang, reads))
                _record_outcome(
                    outcome,
                    view=view,
                    language=lang,
                    namespace=namespace,
                    summary=summary,
                    pending_updates=pending_updates,
                )
            except (LlmBudgetExceededError, PassMemoryExceeded):
                # These are PASS-level safety aborts (the approved AI cost cap
                # or the RSS ceiling), not a bad entity: the handler or the
                # ledger already decided the run must stop, so swallowing them
                # into a per-entity extraction_error skip hid the stop reason
                # and kept walking the scope.
                raise
            except Exception as exc:  # noqa: BLE001 — one bad entity never ends the pass
                logger.warning("for_each_entity: handler failed for {}: {}", view["shared_id"], exc)
                namespace["record_skipped"](
                    view["shared_id"],
                    "extraction_error",
                    title=view.get("title"),
                    template_name=view["template_name"] or None,
                    detail=f"{type(exc).__name__}: {exc}",
                )
                summary["failed"] += 1
                summary["processed"] += 1

        # Apply runs target ONE entity: read it directly instead of searching.
        if target_shared_id is not None:
            for entity in _read_one(target_shared_id, entity_api=entity_api, loop=loop, language=lang):
                summary["read"] += 1
                _dispatch(entity)
            _flush_updates()
            summary["elapsed"] = round(time.monotonic() - started, 1)
            return summary

        if processing_scope is not None:
            # Harness-owned processing scope: dispatch EXACTLY these entities,
            # through the read helpers so exclusion, hidden-property and
            # evaluation wrappers apply, and never search the template.
            requested = sorted(processing_scope)
            if not requested:
                summary["elapsed"] = round(time.monotonic() - started, 1)
                return summary
            fetch = reads.get("query_entities")
            if callable(fetch):
                fetched = fetch(
                    mode="by_ids",
                    language=lang,
                    limit=max(1, len(requested)),
                    shared_ids=requested,
                )
                if isinstance(fetched, str):
                    logger.warning("for_each_entity: could not read the processing scope: {}", fetched)
                    summary["elapsed"] = round(time.monotonic() - started, 1)
                    return summary
                entities = [entity for entity in fetched if isinstance(entity, dict)] if isinstance(fetched, list) else []
            else:
                entities = []
                for shared_id in requested:
                    entities.extend(_read_one(shared_id, entity_api=entity_api, loop=loop, language=lang))
            for entity in entities:
                _dispatch(entity, from_holdout=True)
            _flush_updates()
            summary["read"] = len(entities)
            summary["truncated"] = False
            if on_progress is not None and entities:
                on_progress(len(entities))
            summary["elapsed"] = round(time.monotonic() - started, 1)
            return summary

        if held:
            # Read the sample THROUGH the namespace, so the measured-property
            # guard and the evaluation wrappers apply exactly as they do for a
            # script that calls the helper directly.
            fetch = reads.get("query_entities")
            sample: list[dict[str, Any]] = []
            if callable(fetch):
                fetched = fetch(mode="by_ids", language=lang, limit=len(held), shared_ids=sorted(held))
                if isinstance(fetched, str):
                    logger.warning("for_each_entity: could not read the held-out sample: {}", fetched)
                elif isinstance(fetched, list):
                    sample = [entity for entity in fetched if isinstance(entity, dict)]
            else:
                for shared_id in sorted(held):
                    sample.extend(_read_one(shared_id, entity_api=entity_api, loop=loop, language=lang))
            for entity in sample:
                template = str(entity.get("template_name") or "")
                if template and template != template_name:
                    continue
                summary["read"] += 1
                _dispatch(entity, from_holdout=True)
            _flush_updates()
            if on_progress is not None and sample:
                on_progress(len(sample))

        offset = 0
        streamed = 0
        exhausted = False
        while offset < MAX_RESULT_WINDOW and streamed < budget:
            want = min(size, budget - streamed, MAX_RESULT_WINDOW - offset)
            if want <= 0:
                break
            check_pass_memory()
            result = loop.run_until_complete(
                entity_api.search_entities_by_filter(
                    template_name=template_name,
                    filters=coerced,
                    language=lang,
                    limit=want,
                    published=published,
                    start_from=offset,
                )
            )
            from .reads import build_full_entities_view

            entities = build_full_entities_view(result)
            if not entities:
                exhausted = True
                break
            summary["read"] += len(entities)
            streamed += len(entities)
            for entity in entities:
                _dispatch(entity)
            # One bulk write per page (not per entity): the recorder/write path
            # and its log stay proportional to PAGES, and the page's update dicts
            # are the only thing that survives the loop iteration.
            _flush_updates()
            if on_progress is not None:
                on_progress(len(entities))
            # ``entities`` (the whole page) goes out of scope here and is
            # dropped before the next request: this is the memory bound.
            offset += len(entities)
            if reported == 0 or streamed - reported >= 500:
                reported = streamed
                logger.info(
                    "for_each_entity: {} read, {} processed, {} recorded, {} skipped, {} failed, rss={:.0f}MB ({:.1f}s)",
                    summary["read"],
                    summary["processed"],
                    summary["recorded"],
                    summary["skipped"],
                    summary["failed"],
                    current_rss_mb(),
                    time.monotonic() - started,
                )
            if len(entities) < want:
                exhausted = True
                break

        summary["truncated"] = not exhausted
        summary["elapsed"] = round(time.monotonic() - started, 1)
        logger.info(
            "for_each_entity DONE: read={} processed={} recorded={} skipped={} failed={} truncated={} ({:.1f}s)",
            summary["read"],
            summary["processed"],
            summary["recorded"],
            summary["skipped"],
            summary["failed"],
            summary["truncated"],
            summary["elapsed"],
        )
        return summary

    return for_each_entity


__all__ = ["EntityReader", "build_for_each_entity_helper", "MAX_RESULT_WINDOW", "MAX_PAGE_SIZE"]
