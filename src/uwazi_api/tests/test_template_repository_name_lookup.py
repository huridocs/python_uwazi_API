"""Isolated tests for case-insensitive template name resolution (per AGENTS.md)."""

from __future__ import annotations

from uwazi_api.domain.template import Template
from uwazi_api.use_cases.repositories.template_repository import find_template_by_name


def _templates() -> list[Template]:
    return [Template(_id="t1", name="DOCUMENT"), Template(_id="t2", name="Case")]


def test_exact_name_wins() -> None:
    found = find_template_by_name(_templates(), "DOCUMENT")
    assert found is not None and found.id == "t1"


def test_trimmed_case_insensitive_match_resolves() -> None:
    found = find_template_by_name(_templates(), " Document ")
    assert found is not None and found.id == "t1"
    found = find_template_by_name(_templates(), "case")
    assert found is not None and found.id == "t2"


def test_unknown_or_blank_name_returns_none() -> None:
    assert find_template_by_name(_templates(), "Nope") is None
    assert find_template_by_name(_templates(), "   ") is None
