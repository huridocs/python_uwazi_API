"""Highlight the value inside the context text a review row shows (pure).

A row's ``context`` is the passage the script read (up to ~900 characters by
contract, occasionally a whole page). The operator has to find the part that
supports the suggestion, and scanning a long paragraph for "2025" is exactly the
work the metadata-extraction tool removes by highlighting its source. This
module produces a small, SAFE HTML fragment for those cells:

* every value is HTML-escaped BEFORE any tag is inserted, so a context that
  contains ``<script>`` stays text (the only tags in the result are ours);
* the FIRST occurrence of the suggested/current value centres a WINDOW of the
  text, so a very long context starts at the relevant passage instead of at
  page 1's header;
* all occurrences of the value(s) are wrapped in ``<mark class="context-hit">``.

Pure: no I/O, no NiceGUI, deterministic — the exact markup is unit-testable.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from typing import Any

from uwazi_admin_agent.domain.metadata_diff import render_metadata_value

#: Default window around the match when a context is longer than this (chars).
#: The prompt asks scripts for ~900-char passages; a larger context gets
#: centred on the first match rather than clipped from the start.
CONTEXT_WINDOW_CHARS: int = 1200

#: Values shorter than this are not highlighted: marking every "1" or "a" would
#: turn the evidence into confetti.
MIN_HIGHLIGHT_CHARS: int = 2

_ESCAPED_MARK = '<mark class="context-hit">{}</mark>'


def highlight_values(values: Iterable[Any]) -> list[str]:
    """The distinct display strings worth highlighting, longest first (pure).

    A proposal can be a scalar, a thesaurus label list or a Uwazi
    ``{"value", "label"}`` shape; :func:`render_metadata_value` gives the same
    text the table's Current/Suggestion cells show. Values too short to be a
    useful anchor, and the empty-value em dash, are dropped.
    """
    found: list[str] = []
    for value in values:
        if value is None:
            continue
        text = render_metadata_value(value).strip()
        if len(text) < MIN_HIGHLIGHT_CHARS or text == "—":
            continue
        if text not in found:
            found.append(text)
    # Longest first so a value containing another value wins at the same
    # position in the alternation below.
    return sorted(found, key=len, reverse=True)


def _first_match(text: str, values: list[str]) -> int:
    """The earliest case-insensitive occurrence of any value, or -1 (pure)."""
    lowered = text.lower()
    positions = [lowered.find(value.lower()) for value in values]
    positions = [position for position in positions if position >= 0]
    return min(positions) if positions else -1


def _window(text: str, index: int, window_chars: int | None) -> tuple[str, str, str]:
    """``(snippet, prefix, suffix)`` around ``index`` (pure).

    ``prefix``/``suffix`` are ellipsis markers ("…") telling the operator the
    text was cut. A short text, or ``window_chars=None``, is returned whole.
    """
    if window_chars is None or len(text) <= window_chars:
        return text, "", ""
    if index < 0:
        return text[:window_chars], "", "…"
    start = max(0, index - window_chars // 3)
    end = min(len(text), start + window_chars)
    if end == len(text):
        start = max(0, end - window_chars)
    return text[start:end], ("…" if start > 0 else ""), ("…" if end < len(text) else "")


def highlight_context(
    text: str | None,
    values: Iterable[Any],
    *,
    window_chars: int | None = CONTEXT_WINDOW_CHARS,
) -> str:
    """The context as safe HTML with its value(s) marked and long text windowed.

    Returns ``""`` for an empty context. When no value can be located, the
    escaped text is returned (windowed at the start) WITHOUT a highlight — the
    operator still sees the evidence; nothing is fabricated.
    """
    raw = (text or "").strip()
    if not raw:
        return ""
    needles = highlight_values(values)
    index = _first_match(raw, needles) if needles else -1
    snippet, prefix, suffix = _window(raw, index, window_chars)
    escaped = html.escape(snippet, quote=False)
    if needles:
        alternation = "|".join(re.escape(html.escape(value, quote=False)) for value in needles)
        escaped = re.sub(
            f"({alternation})",
            lambda match: _ESCAPED_MARK.format(match.group(0)),
            escaped,
            flags=re.IGNORECASE,
        )
    return f"{prefix}{escaped}{suffix}"


__all__ = ["CONTEXT_WINDOW_CHARS", "MIN_HIGHLIGHT_CHARS", "highlight_context", "highlight_values"]
