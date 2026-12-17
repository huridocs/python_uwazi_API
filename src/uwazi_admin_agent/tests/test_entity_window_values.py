"""Isolated tests for entity-window multilabel pills and apply-button summaries (pure)."""

from __future__ import annotations

from uwazi_admin_agent.domain.relationship_values import SELECT_TYPE
from uwazi_admin_agent.domain.select_values import MULTISELECT_TYPE
from uwazi_admin_agent.domain.suggestion import Suggestion
from uwazi_admin_agent.drivers.web.review_page.entity_window import (
    _apply_summary_lines,
    _multivalue_labels,
)


def _suggestion(**kw) -> Suggestion:
    return Suggestion(run_id="r", shared_id="s1", op="update", property_name="rights", **kw)


def test_multivalue_labels_returns_one_label_per_value() -> None:
    assert _multivalue_labels(
        [
            {"value": "u1", "label": "Civil and Political Rights: Freedom of association"},
            {"value": "u2", "label": "Civil and Political Rights: Right to privacy"},
        ],
        MULTISELECT_TYPE,
    ) == [
        "Civil and Political Rights: Freedom of association",
        "Civil and Political Rights: Right to privacy",
    ]
    assert _multivalue_labels("plain text", "text") == []


def test_apply_summary_lists_unpredicted_recommended_and_written_values() -> None:
    suggestion = _suggestion(
        current_value=["A", "B", "C"],
        proposed_value=["B", "D"],
    )
    assert _apply_summary_lines(suggestion, MULTISELECT_TYPE) == [
        "Not predicted, will be removed when applied: A, C",
        "Recommended: B, D",
        "Will write: B, D",
    ]


def test_apply_summary_follows_the_operator_selection() -> None:
    suggestion = _suggestion(
        current_value=["A", "B"],
        proposed_value=["B", "C"],
        rejected_values=["C"],
        selected_values=["A", "B"],
    )
    assert _apply_summary_lines(suggestion, MULTISELECT_TYPE) == [
        "Recommended: B, C",
        "Will write: A, B",
    ]


def test_single_select_summary_omits_recommended() -> None:
    suggestion = _suggestion(current_value="A", proposed_value="B")
    assert _apply_summary_lines(suggestion, SELECT_TYPE) == [
        "Not predicted, will be removed when applied: A",
        "Will write: B",
    ]
