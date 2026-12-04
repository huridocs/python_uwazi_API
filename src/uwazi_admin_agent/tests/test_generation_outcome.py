"""Offline tests for how a failed planning pass is presented (pure)."""

from __future__ import annotations

from uwazi_admin_agent.domain.generation_outcome import plan_failure_outcome
from uwazi_admin_agent.domain.manifest import RunStatus


def test_no_rows_is_a_generation_failure() -> None:
    outcome = plan_failure_outcome(0, "ResponseError('too many 500 error responses')")
    assert outcome.status is RunStatus.GENERATION_FAILED
    assert outcome.kept_rows == 0
    assert outcome.message == "ResponseError('too many 500 error responses')"


def test_rows_kept_make_the_run_usable_with_a_warning() -> None:
    outcome = plan_failure_outcome(1_234, "ValueError: boom\n\ntraceback")
    assert outcome.status is RunStatus.PLANNED
    assert outcome.kept_rows == 1_234
    assert "1,234 suggestions" in outcome.message
    assert "were kept" in outcome.message
    assert "ValueError: boom" in outcome.message
    # The multi-line traceback must not leak into the toast's single sentence.
    assert "traceback" not in outcome.message


def test_single_row_reads_singular() -> None:
    outcome = plan_failure_outcome(1, "boom")
    assert "1 suggestion " in outcome.message
    assert "suggestions" not in outcome.message


def test_negative_counts_are_clamped_to_no_rows() -> None:
    outcome = plan_failure_outcome(-5, "boom")
    assert outcome.status is RunStatus.GENERATION_FAILED
    assert outcome.kept_rows == 0
