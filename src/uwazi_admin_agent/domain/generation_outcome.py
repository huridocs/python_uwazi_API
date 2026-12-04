"""What a failed planning pass leaves behind for the operator (pure).

A plan pass can fail AFTER it recorded some rows (a script crash on entity N, or
an upstream 500 while the scan was reading). The review rows are merged into the
live table before the failure is reported, so the run has usable data even
though the pass did not finish. Marking that run ``generation_failed`` was a
contradiction the operator hit in practice: the toast said the task failed, yet
the review table showed processed entities, and the only offered action (Retry)
deleted the rows they were looking at.

This module makes the decision explicit and unit-testable: a failed pass with
NO rows is a generation failure (nothing to review); a failed pass WITH rows is a
``planned`` run that carries a warning and keeps its rows.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from uwazi_admin_agent.domain.manifest import RunStatus


class PlanFailureOutcome(BaseModel):
    """The persisted status + operator sentence for a failed planning pass."""

    model_config = ConfigDict(frozen=True)

    status: RunStatus = Field(description="The run status to persist (PLANNED or GENERATION_FAILED).")
    kept_rows: int = Field(ge=0, description="How many review rows survive the failure.")
    message: str = Field(description="One operator-facing sentence (toast + manifest error).")


def plan_failure_outcome(kept_rows: int, error: str) -> PlanFailureOutcome:
    """Decide how a failed planning pass is presented (pure).

    ``kept_rows`` counts the run's review rows AFTER the failed pass merged what
    it recorded. Zero rows means the task has nothing to review: a normal
    generation failure. A positive count means the task IS usable: the rows are
    the evidence of what the script would write, so the run stays ``planned``
    with a warning that names how far it got.
    """
    rows = max(int(kept_rows), 0)
    detail = (error or "").strip().splitlines()[0] if (error or "").strip() else "unknown error"
    if rows <= 0:
        return PlanFailureOutcome(
            status=RunStatus.GENERATION_FAILED,
            kept_rows=0,
            message=error or "Generation failed.",
        )
    entities = "suggestion" if rows == 1 else "suggestions"
    return PlanFailureOutcome(
        status=RunStatus.PLANNED,
        kept_rows=rows,
        message=(
            f"The planning pass stopped before it finished ({detail}), but the {rows:,} {entities} it already "
            "recorded were kept. Review them, or regenerate the task to complete the table."
        ),
    )


__all__ = ["PlanFailureOutcome", "plan_failure_outcome"]
