"""Highlight the value inside the context text a review row shows (pure).

A row's ``context`` is the passage the script read (up to ~900 characters by
contract, occasionally a whole page). The operator has to find the part that
supports the suggestion, and scanning a long paragraph for "2025" is exactly the
work the metadata-extraction tool removes by highlighting its source. This
module produces a small, SAFE HTML fragment for those cells:

* every value is HTML-escaped BEFORE any tag is inserted, so a context that
  contains ``<script>`` stays text (the only tags in the result are ours);
* the first occurrence of the suggested/current value centres a WINDOW of the
  text, so a very long context starts at the relevant passage instead of at
  page 1's header;
* every occurrence of the value(s) is wrapped in ``<mark class="context-hit">``.

**Matching is whitespace-tolerant while the DISPLAYED text stays verbatim.**
PDF segmentation regularly inserts spaces around punctuation, so the page text
says ``A /HRC/48/9`` while the extracted (normalized) proposal is
``A/HRC/48/9``. A literal substring search found nothing and the operator saw an
unmarked passage. A normalized copy of the context (whitespace next to
``/ - . : _`` ignored, runs of whitespace collapsed) is used only to LOCATE the
value; each normalized position maps back to the original characters, so the
mark wraps the real source text (``A /HRC/48/9``). See :func:`build_context_highlight`.

Pure: no I/O, no NiceGUI, deterministic — the exact markup is unit-testable.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from uwazi_admin_agent.domain.metadata_diff import render_metadata_value

#: Default window around the match when a context is longer than this (chars).
#: The prompt asks scripts for ~900-char passages; a larger context gets
#: centred on the first match rather than clipped from the start.
CONTEXT_WINDOW_CHARS: int = 1200

#: Values shorter than this are not highlighted: marking every "1" or "a" would
#: turn the evidence into confetti.
MIN_HIGHLIGHT_CHARS: int = 2

#: Shown under a context when a proposed value could not be located in it even
#: after the spacing-tolerant match: the operator must verify that row by hand.
UNMATCHED_CONTEXT_NOTE: str = "Suggested value not found in this passage — verify manually."

# A whitespace between a token and one of these punctuation marks is an artifact
# of the PDF extraction, not meaningful separation: ``A /HRC`` is the same code
# as ``A/HRC``. These are the separators every reference/date shape uses.
_TIGHT_PUNCTUATION: frozenset[str] = frozenset("/\\-–—.:_")

# Zero-width/format characters that some PDFs emit inside a code. Dropped from
# the normalized view (and from the value's) so they cannot split a match.
_IGNORABLE_CHARS: frozenset[str] = frozenset("\u200b\u200c\u200d\u2060\ufeff\u00ad")

_MARK = '<mark class="context-hit">{}</mark>'


@dataclass(frozen=True)
class ContextHighlight:
    """The rendered context fragment plus what the matcher found (pure)."""

    html: str
    matched_values: tuple[str, ...] = ()
    values: tuple[str, ...] = field(default_factory=tuple)

    @property
    def matched(self) -> bool:
        """Whether at least one value was located and marked."""
        return bool(self.matched_values)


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
    # position when spans are de-overlapped below.
    return sorted(found, key=len, reverse=True)


def suggestion_context_note(highlighted: ContextHighlight, proposed: Any) -> str:
    """The caveat shown under a context for an unlocatable suggestion (pure).

    ``""`` when there is nothing to verify (no context, no proposal, or every
    part of the proposal was found). The note is intentionally about the
    SUGGESTION, not about any value: a row may show a current value that the
    passage does not quote while the proposal is the thing being checked.
    """
    candidates = highlight_values([proposed])
    if not highlighted.html or not candidates:
        return ""
    if all(candidate in highlighted.matched_values for candidate in candidates):
        return ""
    return UNMATCHED_CONTEXT_NOTE


def _next_significant(text: str, index: int) -> str:
    """The next non-space, non-ignorable character at/after ``index`` (pure)."""
    while index < len(text):
        char = text[index]
        if char.isspace() or char in _IGNORABLE_CHARS:
            index += 1
            continue
        return char
    return ""


def _normalized(text: str) -> tuple[str, list[int], list[int]]:
    """``(normalized, raw_starts, raw_ends)`` for whitespace-tolerant matching (pure).

    Every normalized character maps to a range of the ORIGINAL text, so a match
    can be rendered against the real characters (including the spaces the
    normalization ignored). Runs of whitespace become one space unless they sit
    next to :data:`_TIGHT_PUNCTUATION`, in which case they are dropped.
    """
    chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char in _IGNORABLE_CHARS:
            index += 1
            continue
        if char.isspace():
            run_end = index
            while run_end < len(text) and (text[run_end].isspace() or text[run_end] in _IGNORABLE_CHARS):
                run_end += 1
            previous = chars[-1] if chars else ""
            following = _next_significant(text, run_end)
            if previous in _TIGHT_PUNCTUATION or following in _TIGHT_PUNCTUATION:
                index = run_end
                continue
            chars.append(" ")
            starts.append(index)
            ends.append(run_end)
            index = run_end
            continue
        chars.append(char)
        starts.append(index)
        ends.append(index + 1)
        index += 1
    return "".join(chars), starts, ends


def _normalized_value(value: str) -> str:
    """The normalized needle for one display value (pure)."""
    return _normalized(value)[0].strip()


def _find_spans(text: str, values: list[str]) -> list[tuple[int, int, str]]:
    """Raw ``(start, end, value)`` spans for every locatable value (pure).

    Values are matched case-insensitively against the normalized text, then
    mapped back to raw offsets. Overlapping spans are dropped, keeping the
    earliest and longest, so one character can never be marked twice.
    """
    if not text or not values:
        return []
    normalized, starts, ends = _normalized(text)
    if not normalized:
        return []
    spans: list[tuple[int, int, str]] = []
    for value in values:
        needle = _normalized_value(value)
        if not needle:
            continue
        for match in re.finditer(re.escape(needle), normalized, flags=re.IGNORECASE):
            if match.start() == match.end():
                continue
            spans.append((starts[match.start()], ends[match.end() - 1], value))
    spans.sort(key=lambda span: (span[0], -(span[1] - span[0])))
    kept: list[tuple[int, int, str]] = []
    last_end = -1
    for span in spans:
        if span[0] < last_end:
            continue
        kept.append(span)
        last_end = span[1]
    return kept


def _window(
    text: str,
    first_start: int,
    first_end: int,
    window_chars: int | None,
) -> tuple[str, str, str, int]:
    """``(snippet, prefix, suffix, snippet_offset)`` around the first match (pure).

    The snippet always contains the first match in full. ``prefix``/``suffix``
    are ellipsis markers telling the operator the text was cut. A short text, or
    ``window_chars=None``, is returned whole.
    """
    if window_chars is None or len(text) <= window_chars:
        return text, "", "", 0
    if first_start < 0:
        return text[:window_chars], "", "…", 0
    start = max(0, first_start - window_chars // 3)
    end = min(len(text), start + window_chars)
    if end < first_end and first_end - first_start <= window_chars:
        # The whole match fits in one window: pull the window back so the mark
        # is visible end-to-end rather than clipped at the right edge.
        end = min(len(text), first_end)
        start = max(0, end - window_chars)
    return text[start:end], ("…" if start > 0 else ""), ("…" if end < len(text) else ""), start


def _render(snippet: str, spans: list[tuple[int, int, str]], offset: int) -> str:
    """Escape ``snippet`` and wrap the in-window spans in marks (pure)."""
    parts: list[str] = []
    cursor = 0
    for start, end, _value in spans:
        local_start = max(0, start - offset)
        local_end = min(len(snippet), end - offset)
        if local_end <= local_start:
            continue
        if local_start > cursor:
            parts.append(html.escape(snippet[cursor:local_start], quote=False))
        parts.append(_MARK.format(html.escape(snippet[local_start:local_end], quote=False)))
        cursor = local_end
    if cursor < len(snippet):
        parts.append(html.escape(snippet[cursor:], quote=False))
    return "".join(parts)


def build_context_highlight(
    text: str | None,
    values: Iterable[Any],
    *,
    window_chars: int | None = CONTEXT_WINDOW_CHARS,
) -> ContextHighlight:
    """The context as safe HTML with its values marked, plus match metadata.

    Returns an empty ``html`` for an empty context. When a value cannot be
    located, the escaped text is returned (windowed at the start) WITHOUT a
    highlight — the operator still sees the evidence; nothing is fabricated.
    ``matched_values`` says which of :func:`highlight_values` were found, so the
    caller can show :data:`UNMATCHED_CONTEXT_NOTE` for the ones that were not.
    """
    raw = (text or "").strip()
    if not raw:
        return ContextHighlight(html="", matched_values=(), values=())
    needles = highlight_values(values)
    spans = _find_spans(raw, needles)
    first_start = spans[0][0] if spans else -1
    first_end = spans[0][1] if spans else -1
    snippet, prefix, suffix, offset = _window(raw, first_start, first_end, window_chars)
    body = _render(snippet, spans, offset)
    matched = tuple(dict.fromkeys(value for _start, _end, value in spans))
    return ContextHighlight(
        html=f"{prefix}{body}{suffix}",
        matched_values=matched,
        values=tuple(needles),
    )


def highlight_context(
    text: str | None,
    values: Iterable[Any],
    *,
    window_chars: int | None = CONTEXT_WINDOW_CHARS,
) -> str:
    """The rendered context HTML (the compatibility wrapper for call sites)."""
    return build_context_highlight(text, values, window_chars=window_chars).html


__all__ = [
    "CONTEXT_WINDOW_CHARS",
    "ContextHighlight",
    "MIN_HIGHLIGHT_CHARS",
    "UNMATCHED_CONTEXT_NOTE",
    "build_context_highlight",
    "highlight_context",
    "highlight_values",
    "suggestion_context_note",
]
