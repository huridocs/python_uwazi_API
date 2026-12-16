"""The change population of a fill-a-property task (pure).

The wizard asks "Which entities should be included?" — the entities the task
actually changes. This model is the harness-owned counterpart to the validation
test set: the two populations are independent, and the harness applies each one
at its own boundary (planning/refresh for the change scope, evaluation for the
test set).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Literal

from pydantic import ConfigDict, Field

from uwazi_admin_agent.domain.source_preconditions import SourceLanguagePreconditions

TASK_SCOPE_ALL = "all"
TASK_SCOPE_EMPTY = "empty"
TASK_SCOPE_FILTER = "filter"
TASK_SCOPE_MODES: tuple[str, ...] = (TASK_SCOPE_ALL, TASK_SCOPE_EMPTY, TASK_SCOPE_FILTER)


def canonicalize_template_names(names: Iterable[str], available: Iterable[str]) -> list[str]:
    """Map requested template names to the instance's exact names (pure).

    Exact and trimmed names win; otherwise a trimmed case-insensitive match is
    accepted ("Document" -> "DOCUMENT"). Unknown names raise a ValueError that
    lists the available templates, so a bad wizard/selector guess fails with a
    readable error instead of a search failure later. The requested order is
    kept and duplicates are dropped.
    """
    choices = list(dict.fromkeys(str(name).strip() for name in available if str(name).strip()))
    by_folded = {choice.casefold(): choice for choice in choices}
    result: list[str] = []
    unknown: list[str] = []
    for raw in names:
        cleaned = str(raw).strip()
        if not cleaned:
            continue
        if cleaned in choices:
            found = cleaned
        else:
            found = by_folded.get(cleaned.casefold())
        if found is None:
            unknown.append(cleaned)
        elif found not in result:
            result.append(found)
    if unknown:
        available_text = ", ".join(choices) or "(none)"
        requested_text = ", ".join(unknown)
        raise ValueError(f"unknown template(s): {requested_text}; available templates: {available_text}")
    return result


class TaskScopeConfig(SourceLanguagePreconditions):
    """The wizard's change-population answer for one fill task (intent only; no I/O)."""

    model_config = ConfigDict(frozen=True)

    mode: Literal["all", "empty", "filter"] = TASK_SCOPE_ALL
    template_names: list[str] = Field(default_factory=list, description="Templates the scope is drawn from.")
    target_property: str = Field(default="", description="The property the task fills.")
    property_type: str = Field(default="", description="The target property's Uwazi type.")
    scope_filter: str = Field(
        default="",
        description="The operator's free-text scope condition when mode == 'filter'.",
    )
    selector_code: str = Field(
        default="",
        description="The LLM-authored read-only selector that picks the filter population.",
    )
    selector_explanation: str = Field(
        default="",
        description="The operator's own description of the scope condition.",
    )
    language: str = Field(default="en", description="Entity row the scope is read in.")


__all__ = [
    "TASK_SCOPE_ALL",
    "TASK_SCOPE_EMPTY",
    "TASK_SCOPE_FILTER",
    "TASK_SCOPE_MODES",
    "TaskScopeConfig",
    "canonicalize_template_names",
]
