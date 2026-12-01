"""Pure tests for the page-scoped text extraction used by ``get_page_text``."""

from __future__ import annotations

from uwazi_admin_agent.use_cases.segmentation_tools import page_text


def _segmentation(*paragraphs: tuple[int, str], text: str | None = None) -> dict:
    """A ``segmentation_to_dict``-shaped dict with the given (page, text) rows."""
    rows = [
        {"page_number": page, "text": body, "left": 0, "top": 0, "width": 1, "height": 1, "type": "Text"}
        for page, body in paragraphs
    ]
    return {
        "filename": "doc.pdf",
        "status": "ready",
        "pages": max((page for page, _ in paragraphs), default=0),
        "text": text if text is not None else "\n".join(body for _, body in paragraphs),
        "paragraphs": rows,
    }


def test_page_one_returns_only_that_page() -> None:
    seg = _segmentation((1, "Resolution 22 December 2025"), (2, "Article 1"), (2, "Article 2"))
    assert page_text(seg, 1) == "Resolution 22 December 2025"


def test_other_page_returns_its_own_text_in_reading_order() -> None:
    seg = _segmentation((1, "cover"), (2, "first"), (2, "second"))
    assert page_text(seg, 2) == "first\nsecond"


def test_page_without_text_is_empty_not_the_whole_document() -> None:
    seg = _segmentation((2, "only page two has text"))
    assert page_text(seg, 1) == ""


def test_no_page_numbers_falls_back_to_the_whole_text() -> None:
    """Some segmenters omit page numbers; the short document stays readable."""
    seg = {"status": "ready", "pages": 0, "text": "  the whole text  ", "paragraphs": [{"text": "x"}]}
    assert page_text(seg, 1) == "the whole text"


def test_paragraphs_without_page_numbers_use_the_joined_text() -> None:
    seg = {"text": "joined", "paragraphs": [{"text": "a"}, {"text": "b"}]}
    assert page_text(seg, 1) == "joined"


def test_text_is_stripped() -> None:
    seg = _segmentation((1, "  spaced  "))
    assert page_text(seg, 1) == "spaced"


def test_missing_or_malformed_input_is_empty() -> None:
    assert page_text({}, 1) == ""
    assert page_text({"paragraphs": None, "text": None}, 1) == ""
    assert page_text("not a dict", 1) == ""  # type: ignore[arg-type]
    assert page_text({"paragraphs": [{"page_number": "1", "text": "x"}], "text": "fallback"}, 1) == "fallback"


def test_none_paragraph_text_does_not_crash() -> None:
    seg = _segmentation((1, "kept"))
    seg["paragraphs"].append({"page_number": 1, "text": None})
    assert page_text(seg, 1) == "kept"
