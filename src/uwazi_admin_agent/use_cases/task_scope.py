"""Resolve a fill task's change population (the entities the task changes).

The change scope is owned by the harness, not baked into the generation prompt:
a fill task's script is generated population-agnostically and the harness drives
which entities it actually processes (production planning) and which entities
it scores (the holdout test set). The two populations are independent — the
change scope is resolved here from the wizard's ``all``/``empty``/``filter``
answer plus the manifest's Date-created window, and the validation set is
resolved separately by :mod:`uwazi_admin_agent.use_cases.validation_sampling`.

- ``all`` — every entity of the configured templates (or every template when
  none was chosen), inside the run's date window.
- ``empty`` — entities where the target property is blank in the task language
  (the "only entities where the target property is currently empty" scope),
  inside the run's date window.
- ``filter`` — entities selected by the LLM-authored read-only selector for
  the operator's condition, kept only when their template is one of the
  configured templates and their creation date matches the run's window.

Order is preserved (the instance's discovery order for ``all``/``empty``, the
selector's order for ``filter``) and ids are deduplicated.
"""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from uwazi_admin_agent.configuration import MAX_ENTITIES_PER_SEARCH
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.suggestion_scoring import value_in_language
from uwazi_admin_agent.domain.task_scope import (
    TASK_SCOPE_ALL,
    TASK_SCOPE_EMPTY,
    TASK_SCOPE_FILTER,
    TaskScopeConfig,
    canonicalize_template_names,
)
from uwazi_admin_agent.domain.validation_selector import (
    selector_entity_dicts,
    selector_result_limit,
    selector_shared_ids,
)
from uwazi_admin_agent.ports.entity_repository_port import EntityRepositoryPort
from uwazi_admin_agent.ports.segmentation_repository_port import SegmentationRepositoryPort
from uwazi_admin_agent.use_cases.script_exec_namespace import (
    build_validation_selector_namespace,
    run_script_sync,
)
from uwazi_admin_agent.use_cases.source_checks import SourcePreconditionChecker
from uwazi_agent.ports.entity_api_port import EntityApiPort


def _shared_id(entity: Any) -> str:
    """One entity's shared id, whichever shape it carries (pure)."""
    if isinstance(entity, dict):
        return str(entity.get("shared_id") or entity.get("sharedId") or "").strip()
    return str(getattr(entity, "shared_id", "") or "").strip()


def _template_name(entity: Any) -> str:
    """One entity's template name, whichever shape it carries (pure)."""
    if isinstance(entity, dict):
        return str(entity.get("template_name") or entity.get("template") or "").strip()
    return str(getattr(entity, "template_name", "") or "").strip()


def _creation_date(entity: Any) -> Any:
    """One entity's creation date, whichever shape it carries (pure)."""
    if isinstance(entity, dict):
        return entity.get("creation_date", entity.get("creationDate"))
    return getattr(entity, "creation_date", None)


def _matches_dates(entity: Any, entity_dates: EntityDateScope | None) -> bool:
    """Whether one entity was created inside the run's date window (pure)."""
    if entity_dates is None:
        return True
    return entity_dates.matches(_creation_date(entity))


def _entity_metadata(entity: Any) -> dict[str, Any]:
    """The metadata dict carried by either entity shape (pure)."""
    if isinstance(entity, dict):
        metadata = entity.get("metadata")
    else:
        metadata = getattr(entity, "metadata", None)
    return metadata if isinstance(metadata, dict) else {}


@dataclass
class TaskScopeDiagnostics:
    """Why a task scope resolved to zero entities (counts only, no payloads)."""

    raw_selected: int = 0
    eligible: int = 0
    template_skips: int = 0
    date_skips: int = 0
    unresolved_skips: int = 0
    populated_skips: int = 0
    source_skips: int = 0
    source_reasons: Counter[str] = field(default_factory=Counter)


def _is_blank(value: Any) -> bool:
    """Whether a property value is empty/whitespace/empty-container (pure)."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return not value
    return False


def _run_selector(
    entity_api: EntityApiPort,
    code: str,
) -> tuple[Any, dict[str, tuple[str, Any]], int | None]:
    """Execute a task-scope selector on its own event loop (worker thread).

    Returns the selector's ``result``, the compact ``(template_name,
    creation_date)`` identities of every entity its read helpers observed, and
    the optional ``result_limit`` it declared. The caller filters the selected
    ids first and only then applies the limit, so an over-selected buffer can
    fill the quota after ineligible entities are dropped.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    observed: dict[str, tuple[str, Any]] = {}
    try:
        namespace = build_validation_selector_namespace(entity_api, loop, observed)
        _result, error = run_script_sync(code, namespace)
    finally:
        loop.close()
    if error is not None:
        raise ValueError(f"the task scope selector failed: {error.strip().splitlines()[0]}")
    return namespace.get("result"), observed, selector_result_limit(namespace.get("result_limit"))


def _full_template_entities(entity_api: EntityApiPort, template_name: str, language: str) -> list[dict[str, Any]]:
    """Read every entity of one template as full dicts through the selector namespace."""
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        namespace = build_validation_selector_namespace(entity_api, loop)
        result = namespace["query_entities_full"](
            mode="by_template",
            template_name=template_name,
            language=language,
            limit=MAX_ENTITIES_PER_SEARCH,
        )
    finally:
        loop.close()
    if isinstance(result, str):
        raise ValueError(f"the task scope selector failed: {result.strip().splitlines()[0]}")
    if not isinstance(result, list):
        return []
    return [entity for entity in result if isinstance(entity, dict)]


_IDENTITY_FETCH_CHUNK: int = 50


async def _fetch_identities(
    entity_api: EntityApiPort,
    shared_ids: list[str],
    language: str,
) -> dict[str, tuple[str, Any]]:
    """Fetch identities for ids the selector named without reading them.

    Chunks the fallback reads so at most ``_IDENTITY_FETCH_CHUNK`` entities are
    in memory at once and returns only ``(template_name, creation_date)`` per
    id. A failed lookup drops the missing ids only (the caller treats absent
    ids as unreadable and omits them).
    """
    found: dict[str, tuple[str, Any]] = {}
    if not shared_ids:
        return found
    started = time.monotonic()
    done = 0
    try:
        for offset in range(0, len(shared_ids), _IDENTITY_FETCH_CHUNK):
            chunk = shared_ids[offset : offset + _IDENTITY_FETCH_CHUNK]
            entities = await entity_api.get_entities_by_shared_ids(chunk, language, limit=len(chunk))
            for entity in entities:
                shared_id = _shared_id(entity)
                if not shared_id or shared_id in found:
                    continue
                found[shared_id] = (_template_name(entity), _creation_date(entity))
            previous_done = done
            done = offset + len(chunk)
            if done // 500 > previous_done // 500 or done >= len(shared_ids):
                logger.info(
                    "task scope: fetched {}/{} selected entities ({:.1f}s)",
                    done,
                    len(shared_ids),
                    time.monotonic() - started,
                )
    except Exception as exc:  # noqa: BLE001 — an unreadable id is dropped, not fatal
        logger.warning("task scope: could not read the selected entities: {}", exc)
        return {}
    return found


async def resolve_task_scope(
    entity_api: EntityApiPort,
    config: TaskScopeConfig,
    *,
    all_template_names: list[str] | None = None,
    entity_dates: EntityDateScope | None = None,
    entity_repository: EntityRepositoryPort | None = None,
    segmentation_repository: SegmentationRepositoryPort | None = None,
    diagnostics: TaskScopeDiagnostics | None = None,
) -> list[str]:
    """Resolve the sharedIds a fill task's change population covers (in order).

    The wizard's declared source and input-language preconditions are enforced
    here: an entity without the declared readable primary document, uploaded
    attachment or metadata input in an acceptable language is not part of the
    population. The script then runs only on entities that can satisfy the
    declared source instead of recording ``no_segmentation`` for every row.
    """
    available = [str(name).strip() for name in (all_template_names or []) if str(name).strip()]
    templates = [str(name).strip() for name in config.template_names if str(name).strip()]
    if not templates:
        templates = available
    elif available:
        templates = canonicalize_template_names(templates, available)
    if not templates:
        raise ValueError("task scope has no template")
    allowed_templates = {template.casefold() for template in templates}
    checker = SourcePreconditionChecker(
        config,
        row_language=config.language,
        entity_repository=entity_repository,
        segmentation_repository=segmentation_repository,
    )

    if config.mode == TASK_SCOPE_ALL:
        ids: list[str] = []
        seen: set[str] = set()
        for template in templates:
            result = await entity_api.get_entities_by_template(template, config.language, limit=MAX_ENTITIES_PER_SEARCH)
            entities = list(getattr(result, "_all_entities", None) or []) or list(getattr(result, "examples", None) or [])
            for entity in entities:
                shared_id = _shared_id(entity)
                if not shared_id or shared_id in seen:
                    continue
                if not _matches_dates(entity, entity_dates):
                    if diagnostics is not None:
                        diagnostics.date_skips += 1
                    continue
                if diagnostics is not None:
                    diagnostics.eligible += 1
                reason = await checker.check(shared_id, _entity_metadata(entity), metadata_language=config.language)
                if reason is not None:
                    if diagnostics is not None:
                        diagnostics.source_skips += 1
                        diagnostics.source_reasons[reason] += 1
                    continue
                seen.add(shared_id)
                ids.append(shared_id)
        return ids

    if config.mode == TASK_SCOPE_EMPTY:
        property_name = config.target_property.strip()
        if not property_name:
            raise ValueError("empty task scope needs a target property")
        ids = []
        seen = set()
        for template in templates:
            entities = await asyncio.to_thread(_full_template_entities, entity_api, template, config.language)
            for entity in entities:
                shared_id = _shared_id(entity)
                if not shared_id or shared_id in seen:
                    continue
                metadata = entity.get("metadata") if isinstance(entity.get("metadata"), dict) else {}
                value = value_in_language(metadata.get(property_name), config.language)
                if not _is_blank(value):
                    if diagnostics is not None:
                        diagnostics.populated_skips += 1
                    continue
                if not _matches_dates(entity, entity_dates):
                    if diagnostics is not None:
                        diagnostics.date_skips += 1
                    continue
                if diagnostics is not None:
                    diagnostics.eligible += 1
                reason = await checker.check(shared_id, _entity_metadata(entity), metadata_language=config.language)
                if reason is not None:
                    if diagnostics is not None:
                        diagnostics.source_skips += 1
                        diagnostics.source_reasons[reason] += 1
                    continue
                seen.add(shared_id)
                ids.append(shared_id)
        return ids

    if config.mode == TASK_SCOPE_FILTER:
        code = config.selector_code.strip()
        if not code:
            raise ValueError("filter task scope has no selector code")
        raw, observed, result_limit = await asyncio.to_thread(_run_selector, entity_api, code)
        selected = selector_shared_ids(raw)
        if diagnostics is not None:
            diagnostics.raw_selected = len(selected)
        by_id: dict[str, Any] = dict(selector_entity_dicts(raw))
        identities: dict[str, tuple[str, Any]] = {}
        for shared_id, entity in by_id.items():
            identities.setdefault(shared_id, (_template_name(entity), _creation_date(entity)))
        for shared_id in selected:
            if shared_id not in identities and shared_id in observed:
                identities[shared_id] = observed[shared_id]
        by_id.clear()
        observed.clear()
        missing = [shared_id for shared_id in selected if shared_id not in identities]
        identities.update(await _fetch_identities(entity_api, missing, config.language))
        ids = []
        for shared_id in selected:
            identity = identities.get(shared_id)
            if identity is None:
                if diagnostics is not None:
                    diagnostics.unresolved_skips += 1
                continue
            template_name, creation_date = identity
            if template_name.casefold() not in allowed_templates:
                if diagnostics is not None:
                    diagnostics.template_skips += 1
                continue
            if entity_dates is not None and not entity_dates.matches(creation_date):
                if diagnostics is not None:
                    diagnostics.date_skips += 1
                continue
            if diagnostics is not None:
                diagnostics.eligible += 1
            reason = await checker.check(shared_id, None, metadata_language=config.language)
            if reason is not None:
                if diagnostics is not None:
                    diagnostics.source_skips += 1
                    diagnostics.source_reasons[reason] += 1
                continue
            ids.append(shared_id)
            if result_limit is not None and len(ids) >= result_limit:
                break
        return ids

    raise ValueError(f"unknown task scope mode: {config.mode!r}")


def describe_empty_task_scope(config: TaskScopeConfig, diagnostics: TaskScopeDiagnostics) -> str:
    """An actionable error sentence for an empty resolved task scope (pure)."""
    prefix = "The task's entity scope selected no entities."
    if diagnostics.source_skips:
        matched = diagnostics.eligible
        lead = (
            f"{matched} matched the scope but failed the declared source/language preconditions"
            if matched
            else "no entity passed the declared source/language preconditions"
        )
        reasons = "; ".join(f"{reason} ({count})" for reason, count in diagnostics.source_reasons.most_common(3))
        return f"{prefix} {lead}: {reasons}. Change the source/language answers in Task settings, or widen the entity scope."
    if config.mode == TASK_SCOPE_FILTER:
        if diagnostics.raw_selected == 0:
            filt = " ".join(config.scope_filter.split())
            hint = f" ({filt[:120]})" if filt else ""
            return (
                f"{prefix} The scope filter selected no entities{hint}. Broaden the filter or check the selected templates."
            )
        parts: list[str] = []
        if diagnostics.template_skips:
            parts.append(f"{diagnostics.template_skips} were outside the selected templates")
        if diagnostics.date_skips:
            parts.append(f"{diagnostics.date_skips} were outside the entity date window")
        if diagnostics.unresolved_skips:
            parts.append(f"{diagnostics.unresolved_skips} could not be read from Uwazi")
        if parts:
            return f"{prefix} {'; '.join(parts)}."
        return f"{prefix} Check the entity scope filter and template choices in Task settings."
    if config.mode == TASK_SCOPE_EMPTY:
        if diagnostics.populated_skips:
            return (
                f"{prefix} The target property {config.target_property!r} is already populated on "
                f"{diagnostics.populated_skips} matching entities; no entity has it empty."
            )
        return f"{prefix} No entity of the selected templates is inside the configured scope."
    templates = ", ".join(config.template_names) or "the selected templates"
    if diagnostics.date_skips:
        return f"{prefix} All {diagnostics.date_skips} candidate entities fall outside the entity date window."
    return f"{prefix} No entities were found in {templates}."


__all__ = [
    "TaskScopeDiagnostics",
    "describe_empty_task_scope",
    "resolve_task_scope",
]
