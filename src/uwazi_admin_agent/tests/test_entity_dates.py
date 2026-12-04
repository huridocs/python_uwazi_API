"""Offline tests for the entity-date conversion used by the review filters (pure)."""

from __future__ import annotations

from datetime import date, datetime, timezone

from uwazi_admin_agent.domain.entity_dates import date_range_label, date_range_ms, epoch_ms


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
