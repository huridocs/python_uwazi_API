"""Offline tests for the context highlighter (pure, no NiceGUI)."""

from __future__ import annotations

from uwazi_admin_agent.domain.context_highlight import (
    CONTEXT_WINDOW_CHARS,
    highlight_context,
    highlight_values,
)


def test_highlight_marks_every_occurrence_case_insensitively() -> None:
    text = "Adopted on 19 December 2025. The 2025 session ended."
    result = highlight_context(text, ["2025"])
    assert result.count('<mark class="context-hit">2025</mark>') == 2


def test_highlight_escapes_html_before_inserting_its_own_tags() -> None:
    """Script/model text is DATA: only the highlighter's tags may survive."""
    text = "<script>alert(1)</script> year 2025"
    result = highlight_context(text, ["2025"])
    assert "<script>" not in result
    assert "&lt;script&gt;" in result
    assert '<mark class="context-hit">2025</mark>' in result


def test_highlight_windows_a_long_text_around_the_first_match() -> None:
    text = ("header " * 500) + "the year is 2025 here " + ("tail " * 500)
    result = highlight_context(text, ["2025"], window_chars=200)
    assert result.startswith("…")
    assert result.endswith("…")
    assert len(result) < len(text)
    assert "the year is <mark" in result
    assert '<mark class="context-hit">2025</mark>' in result


def test_highlight_keeps_a_short_context_whole() -> None:
    text = "Resolution A/RES/80/190 adopted in December 2025"
    assert highlight_context(text, ["2025"], window_chars=CONTEXT_WINDOW_CHARS) == (
        'Resolution A/RES/80/190 adopted in December <mark class="context-hit">2025</mark>'
    )


def test_highlight_without_a_match_returns_the_escaped_text() -> None:
    assert highlight_context("no value here", ["2025"]) == "no value here"
    assert highlight_context("<b>no hit</b>", ["2025"]) == "&lt;b&gt;no hit&lt;/b&gt;"


def test_highlight_accepts_uzazi_shaped_values_and_ignores_tiny_ones() -> None:
    assert highlight_values([{"value": "uuid", "label": "Treaty"}]) == ["Treaty"]
    assert highlight_values(["2025", "a", None, "—"]) == ["2025"]


def test_highlight_covers_select_values_and_multiple_candidates() -> None:
    text = "The document type is Treaty, adopted in 2025."
    result = highlight_context(text, [["Treaty"], "2025"])
    assert '<mark class="context-hit">Treaty</mark>' in result
    assert '<mark class="context-hit">2025</mark>' in result


def test_highlight_is_empty_for_an_empty_context() -> None:
    assert highlight_context(None, ["2025"]) == ""
    assert highlight_context("   ", ["2025"]) == ""
