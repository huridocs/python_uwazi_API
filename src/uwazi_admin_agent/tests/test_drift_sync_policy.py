"""Isolated tests for hiding sync when prompt rebuild is disabled (pure helpers)."""

from __future__ import annotations

from uwazi_admin_agent.drivers.web.review_view import drift_banner_text, drift_compact_label


def test_drifted_label_does_not_offer_sync_when_disabled() -> None:
    counts = {"new": 2}
    assert drift_compact_label("drifted", counts=counts) == "2 new — Sync with Uwazi"
    assert drift_compact_label("drifted", counts=counts, can_sync=False) == "2 new — sync disabled"
    assert drift_compact_label("drifted", can_sync=False) == "Out of date — sync disabled"


def test_drifted_tooltip_explains_sync_is_disabled() -> None:
    assert "Sync with Uwazi to update this table." in drift_banner_text(status="drifted", detail=None, counts={"new": 1})
    assert drift_banner_text(status="drifted", detail=None, counts={"new": 1}, can_sync=False) == (
        "Out of date — 1 new. Syncing is disabled for this task."
    )
