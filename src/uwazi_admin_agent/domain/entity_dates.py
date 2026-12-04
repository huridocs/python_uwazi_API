"""Entity dates for the review filters: Uwazi epochs and operator date ranges.

Uwazi stores ``creationDate``/``editDate`` as milliseconds since the epoch (its
API returns numbers; the agent's ``AgentEntity`` renders them as ISO strings).
The review table's "Date added" / "Date modified" filters compare against those
two fields, so this module owns the two pure conversions between what a raw/
snapshot carries and what an SQL comparison needs.

Everything is UTC: Uwazi's timestamps are UTC and a date picked in the filter is
a calendar day, so a single day means ``00:00:00.000`` through
``23:59:59.999`` UTC of that day.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timezone
from typing import Any

# A raw numeric value at or above this magnitude is milliseconds, not seconds
# (the same threshold Uwazi's own display code uses). Values below are treated
# as seconds so a legacy/imported seconds timestamp stays readable.
_MILLISECONDS_THRESHOLD: int = 100_000_000_000

_END_OF_DAY: time = time(23, 59, 59, 999000)


def epoch_ms(value: Any) -> int | None:
    """Coerce one Uwazi date value to epoch milliseconds (pure).

    Accepts an int/float (milliseconds; seconds are scaled up), a numeric
    string, an ISO date (``2026-01-01``), an ISO datetime, or ``None``. Anything
    unparseable returns ``None`` — an unknown date must never become 1970 and
    silently match a range.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number == 0:
            return None
        return int(number if abs(number) >= _MILLISECONDS_THRESHOLD else number * 1000)
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return int(moment.timestamp() * 1000)
    if isinstance(value, date):
        return int(datetime.combine(value, time.min, tzinfo=timezone.utc).timestamp() * 1000)
    text = str(value).strip()
    if not text:
        return None
    try:
        return epoch_ms(float(text))
    except ValueError:
        pass
    try:
        parsed_date = date.fromisoformat(text)
        return epoch_ms(parsed_date)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return epoch_ms(parsed)
    except ValueError:
        return None


def _day_bounds(day: date) -> tuple[int, int]:
    start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    end = datetime.combine(day, _END_OF_DAY, tzinfo=timezone.utc)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _parse_day(value: Any) -> date | None:
    """One calendar day from a date/ISO string (pure; None when unparseable)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        parsed = epoch_ms(text)
        if parsed is None:
            return None
        return datetime.fromtimestamp(parsed / 1000, tz=timezone.utc).date()


def date_range_ms(value: Mapping[str, Any] | Iterable[Any] | str | None) -> tuple[int | None, int | None]:
    """Inclusive ``(from_ms, to_ms)`` for an operator date/range selection (pure).

    Accepts the review control's shapes:

    - ``{"from": "2026-01-01", "to": "2026-01-10"}`` — a range;
    - ``{"from": "2026-01-01"}`` — from that day onward;
    - ``{"to": "2026-01-10"}`` — up to the end of that day;
    - a single ISO date / ``date`` / ``datetime`` — that whole calendar day;
    - a list of dates — the range spanning its earliest and latest day;
    - ``None``/``""``/``{}`` — no constraint ``(None, None)``.

    A selected day is inclusive on BOTH ends (UTC), which is what an operator
    means by "added on 5 January": 00:00 through 23:59:59.999.
    """
    if value is None:
        return None, None
    if isinstance(value, str):
        day = _parse_day(value)
        return _day_bounds(day) if day else (None, None)
    if isinstance(value, Mapping):
        start_day = _parse_day(value.get("from"))
        end_day = _parse_day(value.get("to"))
        if start_day is None and end_day is None:
            return None, None
        if start_day is None:
            return None, _day_bounds(end_day)[1] if end_day else None  # type: ignore[arg-type]
        if end_day is None:
            return _day_bounds(start_day)[0], None
        low, high = sorted((start_day, end_day))
        return _day_bounds(low)[0], _day_bounds(high)[1]
    days = [day for item in value if (day := _parse_day(item)) is not None]
    if not days:
        return None, None
    low, high = min(days), max(days)
    return (_day_bounds(low)[0], _day_bounds(high)[1]) if low != high else _day_bounds(low)


def date_range_label(value: Mapping[str, Any] | None) -> str:
    """The filter button's label for a date selection (pure)."""
    if not value:
        return "Any date"
    start = str(value.get("from") or "").strip()
    end = str(value.get("to") or "").strip()
    if start and end:
        return start if start == end else f"{start} → {end}"
    return start or end or "Any date"


__all__ = ["date_range_label", "date_range_ms", "epoch_ms"]
