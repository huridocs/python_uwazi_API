"""Offline tests for the entity-date conversion used by the review filters (pure)."""

from __future__ import annotations

from datetime import date, datetime, timezone

from uwazi_admin_agent.domain.entity_dates import (
    DATE_SCOPE_HEADING,
    EntityDateScope,
    append_entity_date_scope,
    date_range_label,
    date_range_ms,
    epoch_ms,
)
from uwazi_admin_agent.domain.manifest import MigrationManifest, RunStatus


def _scope(**overrides: str | None) -> EntityDateScope:
    values: dict[str, str | None] = {
        "created_from": "2024-01-01",
        "created_to": "2024-12-31",
        "modified_from": None,
        "modified_to": None,
    }
    values.update(overrides)
    return EntityDateScope(**values)


def test_epoch_ms_accepts_uwazi_milliseconds() -> None:
    assert epoch_ms(1_796_376_657_645) == 1_796_376_657_645
    assert epoch_ms(1_796_376_657_645.0) == 1_796_376_657_645


def test_epoch_ms_scales_seconds_up() -> None:
    """A legacy/imported seconds timestamp must not land in 1970."""
    assert epoch_ms(1_796_376_657) == 1_796_376_657_000


def test_epoch_ms_accepts_iso_strings_and_dates() -> None:
    expected = int(datetime(2026, 1, 5, tzinfo=timezone.utc).timestamp() * 1000)
    assert epoch_ms("2026-01-05") == expected
    assert epoch_ms(date(2026, 1, 5)) == expected
    assert epoch_ms("2026-01-05T00:00:00Z") == expected
    assert epoch_ms("1796376657645") == 1_796_376_657_645


def test_epoch_ms_returns_none_for_missing_or_garbage() -> None:
    assert epoch_ms(None) is None
    assert epoch_ms("") is None
    assert epoch_ms("not a date") is None
    assert epoch_ms(0) is None


def test_date_range_ms_makes_a_single_day_inclusive() -> None:
    start, end = date_range_ms({"from": "2026-01-05", "to": "2026-01-05"})
    assert start == int(datetime(2026, 1, 5, 0, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    assert end == int(datetime(2026, 1, 5, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000)
    assert end - start == 86_399_999


def test_date_range_ms_orders_a_reversed_range() -> None:
    low, high = date_range_ms({"from": "2026-01-10", "to": "2026-01-01"})
    assert low is not None and high is not None and low < high
    assert low == int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def test_date_range_ms_accepts_open_ended_ranges() -> None:
    start, end = date_range_ms({"from": "2026-01-01"})
    assert start is not None and end is None
    start, end = date_range_ms({"to": "2026-01-01"})
    assert start is None
    assert end == int(datetime(2026, 1, 1, 23, 59, 59, 999000, tzinfo=timezone.utc).timestamp() * 1000)


def test_date_range_ms_accepts_a_single_date_or_a_list() -> None:
    assert date_range_ms("2026-01-05") == date_range_ms({"from": "2026-01-05", "to": "2026-01-05"})
    low, high = date_range_ms(["2026-01-05", "2026-01-08"])
    assert low == date_range_ms({"from": "2026-01-05"})[0]
    assert high == date_range_ms({"to": "2026-01-08"})[1]


def test_date_range_ms_no_selection_is_no_constraint() -> None:
    assert date_range_ms(None) == (None, None)
    assert date_range_ms({}) == (None, None)
    assert date_range_ms({"from": "", "to": ""}) == (None, None)


def test_date_range_label_reads_like_the_filter_button() -> None:
    assert date_range_label(None) == "Any date"
    assert date_range_label({"from": "2026-01-05"}) == "2026-01-05"
    assert date_range_label({"from": "2026-01-05", "to": "2026-01-05"}) == "2026-01-05"
    assert date_range_label({"from": "2026-01-05", "to": "2026-01-08"}) == "2026-01-05 → 2026-01-08"


# --- the wizard's task-scoping window --------------------------------------


def test_a_scope_is_built_from_the_wizard_selections() -> None:
    scope = EntityDateScope.from_selection(
        {"from": "2024-01-01", "to": "2024-12-31"},
        {"to": "2025-06-30"},
    )

    assert scope is not None
    assert (scope.created_from, scope.created_to) == ("2024-01-01", "2024-12-31")
    assert (scope.modified_from, scope.modified_to) == (None, "2025-06-30")
    assert EntityDateScope.from_selection(None, {}) is None


def test_a_scope_matches_inclusive_days_and_combines_dimensions() -> None:
    scope = _scope(modified_from="2024-06-01", modified_to="2024-06-30")

    assert scope.matches("2024-01-01", "2024-06-01") is True
    assert scope.matches("2024-12-31T23:59:59Z", "2024-06-30T23:59:59Z") is True
    assert scope.matches("2023-12-31", "2024-06-15") is False  # added too early
    assert scope.matches("2025-01-01", "2024-06-15") is False  # added too late
    assert scope.matches("2024-06-15", "2024-05-31") is False  # modified too early
    assert scope.matches("2024-06-15", "2024-07-01") is False  # modified too late


def test_a_scope_leaves_an_omitted_bound_open() -> None:
    from_scope = _scope(created_to=None)
    until_scope = _scope(created_from=None, created_to="2024-12-31")

    assert from_scope.matches("2099-01-01", None) is True
    assert until_scope.matches("1900-01-01", None) is True
    # An unconstrained dimension accepts an unknown date; a constrained one does not.
    assert _scope().matches(None, None) is False
    assert _scope().matches("2024-05-01", "2024-05-01") is True


def test_the_scope_describes_itself_for_the_generate_screen() -> None:
    scope = _scope(modified_from="2024-06-01", modified_to=None)

    assert scope.summary_label() == "added 2024-01-01 → 2024-12-31 · modified from 2024-06-01"


def test_the_scope_appends_to_a_prompt_and_replaces_an_old_block() -> None:
    scope = _scope()

    prompt = append_entity_date_scope("### Task Goal\n- Fill a value.", scope)
    assert "### Task Goal\n- Fill a value." in prompt
    assert DATE_SCOPE_HEADING in prompt
    assert "Date added:** 2024-01-01 → 2024-12-31" in prompt
    assert "UTC days, inclusive" in prompt

    replaced = append_entity_date_scope(prompt, _scope(created_from="2025-01-01", created_to="2025-12-31"))
    assert replaced.count(DATE_SCOPE_HEADING) == 1
    assert "2025-01-01 → 2025-12-31" in replaced
    assert append_entity_date_scope(prompt, None) == "### Task Goal\n- Fill a value."


def test_the_scope_survives_a_manifest_round_trip() -> None:
    manifest = MigrationManifest(
        run_id="dates-run",
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        prompt="fill",
        script="",
        status=RunStatus.NOT_PLANNED,
        entity_dates=_scope(),
    )

    restored = MigrationManifest.model_validate_json(manifest.model_dump_json())

    assert restored.entity_dates == _scope()
    assert (
        MigrationManifest(
            run_id="legacy",
            created_at=datetime(2025, 1, 1, tzinfo=timezone.utc),
            prompt="old",
            script="",
        ).entity_dates
        is None
    )
