"""Isolated tests for the tasks table's Performance column (per AGENTS.md).

Real objects only: a ``RunSummary`` value, a ``ValidationScore`` value and the
row/column builders. The column must stay backwards compatible with tasks that
have no stored score (every task created before validation scores existed).
"""

from __future__ import annotations

from datetime import datetime, timezone

from uwazi_admin_agent.domain.manifest import RunStatus
from uwazi_admin_agent.domain.validation import METRIC_ACCURACY, ValidationScore
from uwazi_admin_agent.drivers.web.app.broadcast import _creating_to_row, _summary_to_row
from uwazi_admin_agent.drivers.web.app.runs_table import _columns
from uwazi_admin_agent.drivers.web.run_service import RunSummary


def _summary(performance: ValidationScore | None = None) -> RunSummary:
    return RunSummary(
        run_id="task",
        last_executed_at=None,
        status=RunStatus.PLANNED,
        created_at=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
        prompt="p",
        modified=0,
        deleted=0,
        created=0,
        rewired=0,
        error=None,
        performance=performance,
    )


def _score() -> ValidationScore:
    return ValidationScore(
        run_id="task",
        set_version=1,
        script_hash="abc",
        property_name="states",
        metric=METRIC_ACCURACY,
        value=0.875,
        matched=7,
        mismatched=1,
        judged=8,
        entities=4,
        created_at=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
    )


def test_the_tasks_table_has_a_performance_column() -> None:
    column = next(col for col in _columns() if col["name"] == "performance")
    assert column["label"] == "Performance"
    assert column["field"] == "performance_value"
    assert column["sortable"] is True


def test_a_task_without_a_score_shows_a_dash_and_sorts_with_no_value() -> None:
    row = _summary_to_row(_summary(), "http://instance")
    assert row["performance"] == "—"
    assert row["performance_value"] is None
    assert row["performance_tooltip"] == ""


def test_a_task_with_a_score_shows_the_same_percentage_as_the_review_page() -> None:
    score = _score()
    row = _summary_to_row(_summary(score), "http://instance")
    assert row["performance"] == score.value_text() == "87.5%"
    assert row["performance_value"] == 0.875
    assert "accuracy" in row["performance_tooltip"]
    assert "measured: states" in row["performance_tooltip"]


def test_an_in_flight_task_has_no_performance_yet() -> None:
    row = _creating_to_row("being-made")
    assert row["performance"] == "—"
    assert row["performance_value"] is None


def test_run_summary_without_the_new_field_still_works() -> None:
    """Legacy callers constructing RunSummary without ``performance`` keep working."""
    summary = RunSummary(
        run_id="legacy",
        last_executed_at=None,
        status=RunStatus.PLANNED,
        created_at=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
        prompt="p",
        modified=0,
        deleted=0,
        created=0,
        rewired=0,
        error=None,
    )
    assert summary.performance is None
