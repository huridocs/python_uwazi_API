"""Durable prompt-feedback records and their pure helpers.

A review row the operator flags with "Fix the prompt" becomes a
:class:`FeedbackEntry`: the row's rendered snapshot plus the operator who
flagged it, the task's prompt context and its lifecycle status. Feedback lives
in its own per-instance database so deleting a run never loses the record, and
the review table derives its row marker from the active entries instead of
mutable suggestion columns.

Pure: no I/O, no NiceGUI.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict

from uwazi_admin_agent.domain.prompt_revision import (
    SuggestionCorrection,
    correction_summary,
    property_line,
)


class FeedbackStatus(str, Enum):
    """Lifecycle of one feedback entry."""

    PENDING = "pending"
    IN_PROMPT = "in_prompt"
    APPLIED = "applied"
    DISMISSED = "dismissed"


class FeedbackEntry(BaseModel):
    """One durable prompt-feedback record."""

    model_config = ConfigDict(frozen=True)

    id: int | None = None
    run_id: str
    suggestion_id: int | None = None
    shared_id: str
    entity_title: str = ""
    template_name: str | None = None
    language: str | None = None
    property_name: str | None = None
    property_label: str | None = None
    op: str | None = None
    detail_key: str | None = None
    current_value: str = ""
    proposed_value: str = ""
    evidence: str = ""
    reason: str = ""
    created_by: str
    task_prompt: str = ""
    task_validated_prompt: str | None = None
    created_at: datetime
    updated_at: datetime
    status: FeedbackStatus = FeedbackStatus.PENDING
    prompt_thread_id: str | None = None
    prompt_turn_id: int | None = None
    prompt_version_id: int | None = None
    applied_at: datetime | None = None
    dismissed_at: datetime | None = None


def feedback_from_correction(
    correction: SuggestionCorrection,
    *,
    run_id: str,
    user: str,
    task_prompt: str,
    task_validated_prompt: str | None,
    now: datetime,
) -> FeedbackEntry:
    """Build one PENDING entry from a review-row correction (pure)."""
    return FeedbackEntry(
        run_id=run_id,
        suggestion_id=correction.suggestion_id,
        shared_id=correction.shared_id,
        entity_title=correction.entity_title,
        template_name=correction.template_name,
        language=correction.language,
        property_name=correction.property_name,
        property_label=correction.property_label,
        op=correction.op,
        detail_key=correction.detail_key,
        current_value=correction.current_value,
        proposed_value=correction.proposed_value,
        evidence=correction.evidence,
        reason="",
        created_by=user,
        task_prompt=task_prompt,
        task_validated_prompt=task_validated_prompt,
        created_at=now,
        updated_at=now,
        status=FeedbackStatus.PENDING,
    )


def correction_of(entry: FeedbackEntry) -> SuggestionCorrection:
    """Render a feedback entry as its original correction shape (pure)."""
    return SuggestionCorrection(
        suggestion_id=entry.suggestion_id,
        shared_id=entry.shared_id,
        entity_title=entry.entity_title,
        template_name=entry.template_name,
        language=entry.language,
        property_name=entry.property_name,
        property_label=entry.property_label,
        op=entry.op,
        detail_key=entry.detail_key,
        current_value=entry.current_value,
        proposed_value=entry.proposed_value,
        evidence=entry.evidence,
        reason=entry.reason,
    )


def feedback_display_summary(entry: FeedbackEntry) -> str:
    """The compact card text for one feedback entry, including its author (pure)."""
    return correction_summary(correction_of(entry)) + "\nBy: " + (entry.created_by or "unknown")


def feedback_mark_tooltip(users: Iterable[str]) -> str:
    """The tooltip for a row's feedback icon (pure)."""
    distinct: list[str] = []
    for user in users:
        name = str(user or "").strip()
        if name and name not in distinct:
            distinct.append(name)
    if not distinct:
        return "Used to give prompt feedback"
    return f"Used to give prompt feedback by {', '.join(distinct)}"


def portable_feedback(entry: FeedbackEntry) -> FeedbackEntry:
    """A copy with local ids cleared for exports/imports (pure)."""
    return entry.model_copy(
        update={
            "id": None,
            "suggestion_id": None,
            "prompt_thread_id": None,
            "prompt_turn_id": None,
            "prompt_version_id": None,
        }
    )


def feedback_new_task_prompt(base_prompt: str, entries: Sequence[FeedbackEntry]) -> str:
    """Build a new-task prompt carrying selected feedback (pure)."""
    base = (base_prompt or "").strip() or "Create a task that follows these reviewed corrections."
    lines: list[str] = [base, "", "## Feedback from previous review", ""]
    total = len(entries)
    for index, entry in enumerate(entries, start=1):
        lines.append(f"### Feedback {index} of {total}")
        title = (entry.entity_title or "").strip()
        if title:
            lines.append(f"Entity: {title}")
        lines.append(f"SharedId: {entry.shared_id}")
        if entry.template_name:
            lines.append(f"Template: {entry.template_name}")
        if entry.language:
            lines.append(f"Language: {entry.language}")
        property_text = property_line(correction_of(entry))
        if property_text and property_text != "(whole entity)":
            lines.append(f"Property: {property_text}")
        lines.append(f"Current value in Uwazi: {entry.current_value or '— (empty)'}")
        lines.append(f"Proposed value (wrong): {entry.proposed_value or '— (empty)'}")
        lines.append(f"Feedback by: {entry.created_by or 'unknown'}")
        reason = entry.reason.strip() or "(the operator did not explain it; infer the cause from this row)"
        lines.append(f"Why this suggestion is wrong: {reason}")
        lines.append("")
    lines.append("Apply the general rule implied by each correction; do not special-case any entity's sharedId.")
    return "\n".join(lines)


__all__ = [
    "FeedbackEntry",
    "FeedbackStatus",
    "correction_of",
    "feedback_display_summary",
    "feedback_from_correction",
    "feedback_mark_tooltip",
    "feedback_new_task_prompt",
    "portable_feedback",
]
