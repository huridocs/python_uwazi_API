"""Isolated tests for the review table's durable feedback marks (offline, pure)."""

from __future__ import annotations

from datetime import datetime, timezone

from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry
from uwazi_admin_agent.domain.suggestion import OperationReviewRow, Suggestion, SuggestionStatus
from uwazi_admin_agent.drivers.web import operations_view as view

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def _entry(created_by: str = "alice") -> FeedbackEntry:
    return FeedbackEntry(
        run_id="r",
        suggestion_id=1,
        shared_id="ent",
        created_by=created_by,
        created_at=NOW,
        updated_at=NOW,
    )


def _sub(
    sub_id: int = 1,
    *,
    property_name: str = "document_ref",
    status: SuggestionStatus = SuggestionStatus.PENDING,
) -> Suggestion:
    return Suggestion(
        id=sub_id,
        run_id="r",
        shared_id="ent",
        entity_title="Title",
        op="update",
        property_name=property_name,
        language="en",
        proposed_value="new",
        current_value="old",
        status=status,
        created_at=NOW,
    )


def _row(subs: list[Suggestion]) -> OperationReviewRow:
    return OperationReviewRow(
        shared_id="ent",
        entity_title="Title",
        template_names=["Rec"],
        ops=["update"],
        properties=[sub.property_name for sub in subs if sub.property_name],
        languages=["en"],
        proposal_count=len(subs),
        pending=sum(1 for sub in subs if sub.status is SuggestionStatus.PENDING),
        applied=sum(1 for sub in subs if sub.status is SuggestionStatus.APPLIED),
        reverted=0,
        discarded=sum(1 for sub in subs if sub.status is SuggestionStatus.DISCARDED),
        match_summary="n/a",
        has_outcome=True,
        subs=subs,
    )


def test_operation_row_marks_parent_and_only_the_matching_suboperation() -> None:
    payload = view.operation_row(
        _row([_sub(1), _sub(2, property_name="other")]),
        feedback_marks={1: _entry("alice")},
    )

    assert payload["feedback_marked"] is True
    assert payload["feedback_tooltip"] == "Used to give prompt feedback by alice"
    subs = {sub["id"]: sub for sub in payload["subs"]}
    assert subs[1]["feedback_marked"] is True
    assert subs[1]["feedback_tooltip"] == "Used to give prompt feedback by alice"
    assert subs[2]["feedback_marked"] is False
    assert subs[2]["feedback_tooltip"] == ""


def test_unmarked_operation_and_suboperations_report_no_feedback() -> None:
    payload = view.operation_row(_row([_sub(1)]), feedback_marks={999: _entry()})

    assert payload["feedback_marked"] is False
    assert payload["feedback_tooltip"] == ""
    assert payload["subs"][0]["feedback_marked"] is False
    assert payload["subs"][0]["feedback_tooltip"] == ""

    no_marks = view.operation_row(_row([_sub(1)]))
    assert no_marks["feedback_marked"] is False
    assert no_marks["feedback_tooltip"] == ""


def test_feedback_mark_is_independent_of_suggestion_execution_status() -> None:
    for status in (SuggestionStatus.PENDING, SuggestionStatus.DISCARDED, SuggestionStatus.APPLIED):
        payload = view.operation_row(
            _row([_sub(1, status=status)]),
            feedback_marks={1: _entry("alice")},
        )
        assert payload["feedback_marked"] is True
        assert payload["feedback_tooltip"] == "Used to give prompt feedback by alice"
        assert payload["subs"][0]["feedback_marked"] is True


def test_multiple_marked_subs_combine_distinct_users_in_tooltip() -> None:
    payload = view.operation_row(
        _row([_sub(1), _sub(2, property_name="other")]),
        feedback_marks={1: _entry("alice"), 2: _entry("bob")},
    )

    assert payload["feedback_tooltip"] == "Used to give prompt feedback by alice, bob"
