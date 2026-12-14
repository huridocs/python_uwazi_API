"""Unit tests for the clarification schema-context renderer (§ clarification).

Pure, offline, no mocks: rendering templates/thesaurus names into the text
block the clarification system prompt embeds are deterministic transformations
of literal models; the no-deps degeneration is a fixed fallback string. The
live fetch against a real instance is the web driver's responsibility (same
validation path as the other live-wired use cases).
"""

from datetime import date

from uwazi_admin_agent.domain.prompt_understanding import PromptUnderstanding  # noqa: F401 — import sanity
from uwazi_admin_agent.use_cases.clarify_schema_context import (
    fetch_schema_context,
    render_current_date,
    render_schema,
    render_template,
)
from uwazi_agent.domain.agent_property import AgentProperty
from uwazi_agent.domain.agent_template import AgentTemplate
from uwazi_api.domain.language import Language


def _template(name: str, *props: AgentProperty) -> AgentTemplate:
    return AgentTemplate(name=name, properties=list(props))


def _prop(name: str, type_: str = "text", thesaurus_name: str | None = None, filterable: bool = False) -> AgentProperty:
    return AgentProperty(name=name, type=type_, thesaurus_name=thesaurus_name, use_as_filter=filterable)


def test_render_template_lists_properties_with_type_and_thesaurus() -> None:
    line = render_template(
        _template(
            "Judgment",
            _prop("summary", type_="text"),
            _prop("document_type", type_="multiselect", thesaurus_name="Document types", filterable=True),
        )
    )
    assert "Judgment" in line
    assert "summary (text; per-language)" in line
    assert "document_type (multiselect; thesaurus: Document types; all languages) [filterable]" in line


def test_render_template_marks_a_shared_property_as_all_languages() -> None:
    """The agent must see at a glance that a multiselect needs no language."""
    line = render_template(_template("Case", _prop("languages", type_="multiselect")))
    assert "all languages" in line


def test_render_template_without_properties_shows_placeholder() -> None:
    assert render_template(_template("Empty")) == "- Empty: (no custom properties)"


def test_render_schema_lists_templates_and_thesauri() -> None:
    block = render_schema([_template("A", _prop("x"))], ["Types"])
    assert "INSTANCE TEMPLATES" in block
    assert "- A: x (text; per-language)" in block
    assert "THESAURI NAMES" in block
    assert "- Types" in block


def test_render_schema_states_the_property_language_scope_rule() -> None:
    """The rule the agent needs to stop asking about a shared value's language."""
    block = render_schema([_template("A", _prop("x"))], ["Types"])
    assert "PROPERTY LANGUAGE SCOPE" in block
    assert "PER-LANGUAGE types" in block
    assert "LANGUAGE-INDEPENDENT types" in block
    assert "NEVER ask which language row" in block


def test_render_template_marks_internal_dates_filterable_by_default() -> None:
    """The internal dates never carry a custom ``use_as_filter`` flag."""
    line = render_template(_template("A", _prop("x")))
    assert 'creationDate (date; internal: "Date added"; all languages) [filterable]' in line
    assert 'editDate (date; internal: "Date modified"; all languages) [filterable]' in line


def test_render_schema_marks_internal_dates_filterable_by_default() -> None:
    """Date added/modified are internal: no "Use as filter" flag, yet filterable.

    The clarification and selector agents read this block; without the explicit
    note they treated the internal dates as non-filterable.
    """
    block = render_schema([_template("A", _prop("x"))], [])
    assert "INTERNAL DATE PROPERTIES" in block
    assert 'no "Use as filter" setting' in block
    assert 'creationDate — label "Date added"; type date; [filterable]' in block
    assert 'editDate — label "Date modified"; type date; [filterable]' in block


def test_render_schema_lists_configured_languages() -> None:
    block = render_schema(
        [],
        [],
        [Language(key="en", label="English", default=True), Language(key="es", label="Spanish")],
    )
    assert "INSTANCE LANGUAGES" in block
    assert "- en (English) [default]" in block
    assert "- es (Spanish)" in block
    assert "unavailable" not in block


def test_render_schema_language_section_distinguishes_unavailable_from_empty() -> None:
    unavailable = render_schema([], [], None)
    assert "INSTANCE LANGUAGES" in unavailable
    assert "(unavailable: the instance's language list could not be read)" in unavailable

    empty = render_schema([], [], [])
    assert "- (none configured)" in empty
    assert "unavailable" not in empty


def test_render_current_date_states_today_and_the_present_rule() -> None:
    """The agent had no notion of "now", so it called today's date future.

    The block must carry the concrete day AND the rule that removes the false
    future-date question.
    """
    block = render_current_date(date(2026, 12, 14))
    assert "CURRENT DATE" in block
    assert "Today is 2026-12-14 (Monday)." in block
    assert "ON OR BEFORE today is PRESENT or PAST" in block
    assert "STRICTLY AFTER today is in the future" in block


def test_render_schema_embeds_the_current_date() -> None:
    block = render_schema([_template("A", _prop("x"))], [], today=date(2026, 12, 14))
    assert "CURRENT DATE" in block
    assert "2026-12-14" in block


def test_fetch_schema_context_no_deps_still_carries_the_current_date() -> None:
    import asyncio

    text = asyncio.run(fetch_schema_context(None))
    assert "CURRENT DATE" in text


def test_render_schema_empty_sections_renders_none_placeholders() -> None:
    block = render_schema([], [])
    assert "- (none)" in block


def test_fetch_schema_context_degrades_when_no_deps_wired() -> None:
    import asyncio

    text = asyncio.run(fetch_schema_context(None))
    assert "instance schema unavailable" in text
    assert "no template/thesaurus API wired" in text
