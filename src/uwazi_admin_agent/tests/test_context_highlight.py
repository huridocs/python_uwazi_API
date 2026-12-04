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


# --- PDF spacing artifacts (the reported A /HRC/48/9 case) -------------------


def test_highlight_finds_a_code_when_pdf_spacing_differs() -> None:
    """The extracted value is normalized; the page text is not.

    PDF segmentation emitted ``A /HRC/48/9`` while the script proposed
    ``A/HRC/48/9``; the literal matcher found nothing, so the operator saw no
    highlight at all. The mark must wrap the ORIGINAL text.
    """
    text = "[page 1] A /HRC/48/9 United Nations General Assembly Distr.: General"
    result = highlight_context(text, ["A/HRC/48/9"])

    assert '<mark class="context-hit">A /HRC/48/9</mark>' in result
    # The displayed passage is not normalized: only the mark was inserted.
    assert result.replace('<mark class="context-hit">', "").replace("</mark>", "").startswith("[page 1] A /HRC/")


def test_highlight_tolerates_spaces_around_every_slash() -> None:
    result = highlight_context("Ref: A / HRC / 48 / 9 adopted", ["A/HRC/48/9"])
    assert '<mark class="context-hit">A / HRC / 48 / 9</mark>' in result


def test_highlight_tolerates_a_line_break_after_a_slash() -> None:
    result = highlight_context("Ref: A/HRC/48/\n9 adopted", ["A/HRC/48/9"])
    assert '<mark class="context-hit">A/HRC/48/\n9</mark>' in result


def test_highlight_tolerates_a_non_breaking_space() -> None:
    result = highlight_context("Ref:\u00a0A /HRC/48/9 adopted", ["A/HRC/48/9"])
    assert "A /HRC/48/9</mark>" in result


def test_highlight_matches_when_the_proposal_carries_the_space() -> None:
    """The script may propose the raw spaced form; the context may be tight."""
    result = highlight_context("Ref: A/HRC/48/9 adopted", ["A /HRC/48/9"])
    assert '<mark class="context-hit">A/HRC/48/9</mark>' in result


def test_spacing_tolerance_does_not_join_plain_digits() -> None:
    """Conservative normalization: ``1 2 3`` must not match the value ``123``."""
    assert "<mark" not in highlight_context("counts: 1 2 3", ["123"])


def test_highlight_reports_which_proposals_were_found() -> None:
    from uwazi_admin_agent.domain.context_highlight import build_context_highlight

    highlighted = build_context_highlight("A /HRC/48/9 adopted", ["A/HRC/48/9", "A/HRC/48/10"])
    assert highlighted.matched is True
    assert set(highlighted.matched_values) == {"A/HRC/48/9"}


def test_unmatched_suggestion_gets_a_note() -> None:
    from uwazi_admin_agent.domain.context_highlight import (
        UNMATCHED_CONTEXT_NOTE,
        build_context_highlight,
        suggestion_context_note,
    )

    highlighted = build_context_highlight("A passage that does not quote the code", ["A/HRC/48/9"])
    assert highlighted.matched is False
    assert suggestion_context_note(highlighted, "A/HRC/48/9") == UNMATCHED_CONTEXT_NOTE
    # No proposal means nothing to verify: no caveat.
    assert suggestion_context_note(highlighted, None) == ""


def test_a_matched_suggestion_gets_no_note() -> None:
    from uwazi_admin_agent.domain.context_highlight import build_context_highlight, suggestion_context_note

    highlighted = build_context_highlight("A /HRC/48/9 adopted", ["A/HRC/48/9"])
    assert suggestion_context_note(highlighted, "A/HRC/48/9") == ""


def test_window_still_centres_on_a_spacing_tolerant_match() -> None:
    text = ("header " * 500) + "the code is A /HRC/48/9 here " + ("tail " * 500)
    result = highlight_context(text, ["A/HRC/48/9"], window_chars=200)
    assert result.startswith("…") and result.endswith("…")
    assert "A /HRC/48/9</mark>" in result
    assert len(result) < len(text)
