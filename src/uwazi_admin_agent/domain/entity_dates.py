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

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timezone
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

# A raw numeric value at or above this magnitude is milliseconds, not seconds
# (the same threshold Uwazi's own display code uses). Values below are treated
# as seconds so a legacy/imported seconds timestamp stays readable.
_MILLISECONDS_THRESHOLD: int = 100_000_000_000

_END_OF_DAY: time = time(23, 59, 59, 999000)

DATE_SCOPE_HEADING: str = "### Entity Date Scope"

_ISO_DAY: str = r"\d{4}-\d{2}-\d{2}"
_RANGE_SEPARATOR: str = r"(?:→|->|–|—|\bto\b|\bthrough\b|\buntil\b)"
# An explicit ISO range anywhere in a prompt (a scope block or a chat answer).
_DATE_RANGE_RE: re.Pattern[str] = re.compile(
    rf"({_ISO_DAY})\s*{_RANGE_SEPARATOR}\s*({_ISO_DAY})",
    re.IGNORECASE,
)
# The wording that makes a bare range a DATE-SCOPE statement rather than some
# entity value the conversation quoted.
_DATE_SCOPE_WORDS_RE: re.Pattern[str] = re.compile(
    r"date\s+(?:scope|created|added)|creation\s+date|created\s+in\s+uwazi",
    re.IGNORECASE,
)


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
            return None, _day_bounds(end_day)[1] if end_day else None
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


def _range_days(value: Mapping[str, Any] | str | None) -> tuple[str | None, str | None]:
    """Normalize one operator range to ISO day strings (pure; None when unusable)."""
    if isinstance(value, str):
        day = _parse_day(value)
        return (day.isoformat(), day.isoformat()) if day else (None, None)
    if not isinstance(value, Mapping):
        return None, None
    start = _parse_day(value.get("from"))
    end = _parse_day(value.get("to"))
    return (start.isoformat() if start else None, end.isoformat() if end else None)


class EntityDateScope(BaseModel):
    """The wizard's entity-created window, persisted for every planning pass.

    An entity must have been CREATED inside the window to be processed. Either
    bound may be missing, which leaves that side open. Days are UTC calendar days
    and inclusive on both ends, matching the review table's date filters.

    Stored as ISO day strings (not epochs) so the manifest stays human-readable
    and the same scope can be re-applied after a generation retry or a sync.
    """

    model_config = ConfigDict(frozen=True)

    created_from: str | None = Field(default=None, description="First Date-created day (UTC, inclusive); None = open.")
    created_to: str | None = Field(default=None, description="Last Date-created day (UTC, inclusive); None = open.")

    @classmethod
    def from_selection(cls, date_added: Mapping[str, Any] | str | None) -> EntityDateScope | None:
        """Build a scope from the wizard's created-date control (pure)."""
        created_from, created_to = _range_days(date_added)
        if not any((created_from, created_to)):
            return None
        return cls(created_from=created_from, created_to=created_to)

    @classmethod
    def from_prompt(cls, prompt: str) -> EntityDateScope | None:
        """Recover the Date-created window a prompt states (pure).

        The wizard appends the scope block to the prompt, and a chat request
        that changes the window restates it in the conversation. The LAST
        statement wins: an explicit ``### Entity Date Scope`` block when the
        prompt was rewritten, otherwise the last ISO range mentioned next to
        date-scope wording (a clarification's prose says "Date created: ...
        2026-09-01 through 2026-09-30"). ``None`` = no window stated.
        """
        text = prompt or ""
        ranges = list(_DATE_RANGE_RE.finditer(text))
        block_at = text.rfind(DATE_SCOPE_HEADING)
        if block_at >= 0:
            block = text[block_at:]
            line = next((one for one in block.splitlines() if "Date created" in one), "")
            scope = cls._from_prompt_line(line)
            # An older block loses to a later restatement in the conversation;
            # a block at the end is the prompt's own final word.
            if scope is not None and (not ranges or block_at > ranges[-1].start()):
                return scope
        for match in reversed(ranges):
            lead = text[max(0, match.start() - 300) : match.start()]
            if _DATE_SCOPE_WORDS_RE.search(lead):
                return cls(created_from=match.group(1), created_to=match.group(2))
        return None

    @classmethod
    def _from_prompt_line(cls, line: str) -> EntityDateScope | None:
        """One ``Date created:`` line as a scope (pure; None when it names no day)."""
        days = [one for one in re.findall(_ISO_DAY, line or "") if _parse_day(one) is not None]
        if not days:
            return None
        if len(days) >= 2:
            return cls(created_from=days[0], created_to=days[1])
        lowered = line.lower()
        if "until" in lowered:
            return cls(created_to=days[0])
        if "from" in lowered:
            return cls(created_from=days[0])
        return cls(created_from=days[0], created_to=days[0])

    def created_range(self) -> tuple[int | None, int | None]:
        """The Date-created window as inclusive epoch-ms bounds."""
        return date_range_ms({"from": self.created_from, "to": self.created_to})

    def has_bounds(self) -> bool:
        """Whether any side of the window is set (pure)."""
        return any((self.created_from, self.created_to))

    def matches(self, creation_date: Any) -> bool:
        """Whether one entity was created inside the window (pure).

        An unknown date cannot be proven inside a window, so an entity with an
        unparseable/missing value on a CONSTRAINED window is excluded. A
        completely open window matches everything (including an unknown date).
        """
        return _within(epoch_ms(creation_date), *self.created_range())

    def _dimension_label(self, start: str | None, end: str | None) -> str:
        if start and end:
            return start if start == end else f"{start} → {end}"
        if start:
            return f"from {start}"
        return f"until {end}"

    def summary_label(self) -> str:
        """The one-line operator-facing summary for the Generate screen (pure)."""
        if not self.has_bounds():
            return ""
        return f"added {self._dimension_label(self.created_from, self.created_to)}"

    def prompt_lines(self) -> list[str]:
        """The prompt block lines the generated script sees (pure)."""
        lines = [
            DATE_SCOPE_HEADING,
            f"- **Date created:** {self._dimension_label(self.created_from, self.created_to)} (UTC days, inclusive)",
        ]
        lines.append(
            "- The agent filters entity discovery to this window before your code sees the entities; "
            "do not re-implement the date filter."
        )
        return lines


def _within(value: int | None, start: int | None, end: int | None) -> bool:
    """Whether ``value`` falls inside an inclusive window (pure)."""
    if start is None and end is None:
        return True
    if value is None:
        return False
    if start is not None and value < start:
        return False
    if end is not None and value > end:
        return False
    return True


def append_entity_date_scope(prompt: str, scope: EntityDateScope | None) -> str:
    """Append (or replace) the entity-date block on a prompt (pure).

    Re-running the wizard with a different window must not stack a second
    block: an existing scope section is replaced, and ``None`` removes it
    entirely (so a cleared selection sends the original prompt unchanged).
    """
    marker = "\n\n" + DATE_SCOPE_HEADING
    base = (prompt or "").split(marker, 1)[0].rstrip()
    if scope is None or not scope.has_bounds():
        return base
    return f"{base}\n\n" + "\n".join(scope.prompt_lines())


__all__ = [
    "DATE_SCOPE_HEADING",
    "EntityDateScope",
    "append_entity_date_scope",
    "date_range_label",
    "date_range_ms",
    "epoch_ms",
]
