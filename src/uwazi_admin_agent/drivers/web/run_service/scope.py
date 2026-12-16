"""Task-scope service glue for the web layer: compile, persist, resolve.

A fill task's change population is independent from its validation test set.
This module owns the harness side of that scope:

- :func:`task_scope_to_dict` / :func:`task_scope_from_dict` map the wizard
  model to/from the manifest's plain-dict field;
- :func:`run_task_scope` reads the scope a run was CREATED with;
- :func:`compile_task_scope` turns the operator's filter condition into the
  read-only selector snippet (one LLM call at task creation; retries reuse it);
- :func:`processing_scope_for_run` resolves the exact sharedIds a production
  planning or refresh pass may process (the change population minus the run's
  holdout test set).
"""

from __future__ import annotations

from typing import Any

from loguru import logger

from uwazi_admin_agent.adapters.validation_store import ValidationStore
from uwazi_admin_agent.domain.entity_dates import EntityDateScope
from uwazi_admin_agent.domain.run_name import validate_run_name
from uwazi_admin_agent.domain.task_scope import (
    TASK_SCOPE_FILTER,
    TaskScopeConfig,
    canonicalize_template_names,
)
from uwazi_admin_agent.drivers.runtime import build_backup_store, build_runtime
from uwazi_admin_agent.ports.backup_store_port import BackupStorePort
from uwazi_admin_agent.use_cases.generate_validation_selector_use_case import (
    GenerateValidationSelectorUseCase,
)
from uwazi_admin_agent.use_cases.task_scope import resolve_task_scope

from .wiring import _paths


def task_scope_to_dict(config: TaskScopeConfig | None) -> dict[str, Any] | None:
    """One task-scope config as a JSON-ready dict for the manifest (pure)."""
    if config is None:
        return None
    return config.model_dump(mode="json")


def task_scope_from_dict(data: Any) -> TaskScopeConfig | None:
    """The task-scope config a manifest stored, or ``None`` when there is none (pure).

    Mirrors :func:`validation_config_from_dict`: a malformed dict, or one with
    no recognized field, reads as "no harness scope" (legacy/prompt-scoped run)
    instead of failing the retry.
    """
    if not isinstance(data, dict) or not data:
        return None
    if not set(data).intersection(TaskScopeConfig.model_fields):
        logger.warning("ignoring a stored task scope with no known field: {}", data)
        return None
    try:
        return TaskScopeConfig.model_validate(data)
    except Exception:  # noqa: BLE001 — a broken scope must not break the retry
        logger.warning("could not read a stored task scope: {}", data)
        return None


def run_task_scope(
    url: str,
    run_id: str,
    *,
    backup_store: BackupStorePort | None = None,
) -> TaskScopeConfig | None:
    """The change-population recipe a run was CREATED with (on-disk reads only)."""
    try:
        manifest = (backup_store or build_backup_store(url)).load_manifest(run_id)
    except Exception as exc:  # noqa: BLE001 — a missing manifest has no scope
        logger.warning("could not read the manifest of {} for its task scope: {}", run_id, exc)
        return None
    return task_scope_from_dict(manifest.task_scope)


def update_task_scope_text(
    url: str,
    run_id: str,
    text: str,
    *,
    backup_store: BackupStorePort | None = None,
) -> TaskScopeConfig:
    """Persist edited operator text used to pick this task's entities.

    Only a filter-based entity scope has an editable text. The compiled
    selector is dropped so the next prepare/retry/regeneration authors one
    from the new text instead of silently keeping the old population.
    """
    run_id = validate_run_name(run_id)
    store = backup_store or build_backup_store(url)
    manifest = store.load_manifest(run_id)
    config = task_scope_from_dict(manifest.task_scope)
    if config is None:
        raise ValueError("This task has no entity-set recipe recorded.")
    if config.mode != TASK_SCOPE_FILTER:
        raise ValueError("Only a filter-based entity set has editable text.")
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("The entities-set text cannot be empty.")
    updated = config.model_copy(
        update={
            "scope_filter": cleaned,
            "selector_explanation": cleaned,
            "selector_code": "",
        }
    )
    manifest.task_scope = task_scope_to_dict(updated)
    store.save_manifest(run_id, manifest)
    return updated


async def compile_task_scope(
    config: TaskScopeConfig,
    *,
    user: str,
    password: str,
    url: str,
) -> TaskScopeConfig:
    """Author the scope selector for a filter scope (one LLM call; raises on failure)."""
    runtime = build_runtime(user=user, password=password, url=url)
    available = [str(name).strip() for name in await runtime.deps.template_api.get_template_names() if str(name).strip()]
    configured = [str(name).strip() for name in config.template_names if str(name).strip()]
    if configured:
        template_names = canonicalize_template_names(configured, available)
    else:
        template_names = available
    if not template_names:
        raise ValueError("the instance has no templates for this task scope")
    canonical_config = config.model_copy(update={"template_names": template_names})
    if canonical_config.mode != TASK_SCOPE_FILTER or canonical_config.selector_code.strip():
        return canonical_config
    selector = await GenerateValidationSelectorUseCase(llm=runtime.llm, deps=runtime.deps).execute_task_scope(
        canonical_config.scope_filter,
        template_names=template_names,
        language=canonical_config.language,
    )
    return canonical_config.model_copy(
        update={
            "selector_code": selector.python_code,
            "selector_explanation": canonical_config.selector_explanation or canonical_config.scope_filter,
        }
    )


async def processing_scope_for_run(
    url: str,
    run_id: str,
    user: str,
    password: str,
    *,
    runtime: Any = None,
    entity_dates: EntityDateScope | None = None,
) -> set[str] | None:
    """The sharedIds a production pass may process, or ``None`` for a legacy run.

    The run's change population is resolved from its stored task scope and then
    the holdout test set is subtracted: a test entity is scored by the harness,
    never turned into production work.
    """
    active = runtime if runtime is not None else build_runtime(user=user, password=password, url=url)
    try:
        manifest = active.backup_store.load_manifest(run_id)
    except Exception as exc:  # noqa: BLE001 — a missing manifest has no harness scope
        logger.warning("could not read the manifest of {} for its task scope: {}", run_id, exc)
        return None
    config = task_scope_from_dict(manifest.task_scope)
    if config is None:
        return None
    if config.mode == TASK_SCOPE_FILTER and not config.selector_code.strip():
        # The entities-set text was edited after creation: author the selector
        # before resolving the production population.
        config = await compile_task_scope(config, user=user, password=password, url=url)
        manifest.task_scope = task_scope_to_dict(config)
        active.backup_store.save_manifest(run_id, manifest)
    all_template_names = [
        str(name).strip() for name in await active.deps.template_api.get_template_names() if str(name).strip()
    ]
    scope_dates = manifest.entity_dates if entity_dates is None else entity_dates
    ids = await resolve_task_scope(
        active.entity_api,
        config,
        all_template_names=all_template_names,
        entity_dates=scope_dates,
        entity_repository=active.entity_repository,
        segmentation_repository=active.segmentation_repository,
    )
    validation = ValidationStore(_paths(url).runs_path / run_id).load_set()
    if validation is not None:
        held = set(validation.shared_ids)
        ids = [shared_id for shared_id in ids if shared_id not in held]
    return set(ids)


__all__ = [
    "compile_task_scope",
    "processing_scope_for_run",
    "run_task_scope",
    "task_scope_from_dict",
    "task_scope_to_dict",
    "update_task_scope_text",
]
