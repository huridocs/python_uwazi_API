"""Instance-schema context for the prompt-clarification agent (option 1).

The clarification agent is TOOL-FREE by design (one cheap LLM call), so it
cannot call ``list_templates`` / ``get_templates_by_names`` the way the
generation agent can — which is exactly why it used to ask clarifying
questions ("which property?", "which template?") that the instance's own
schema answers. This module fetches the instance's template + thesaurus
definitions through the ALREADY-WIRED :class:`AdminAgentDeps` ports and
renders them as compact plain text the clarification system prompt embeds.

Renders ALL templates (names + every custom property with its type, filter
flag, and thesaurus name) plus the thesaurus NAMES — the level of detail a
prompt-reader needs to know which property names are real. Thesaurus VALUES
are deliberately NOT fetched (they can be hundreds of labels per thesaurus;
the generation agent resolves exact labels itself with
``get_thesauris_by_names``).

It also renders Uwazi's INTERNAL date properties (``creationDate`` / Date
added and ``editDate`` / Date modified). They are not custom template
properties, so a template's own ``[filterable]`` marker cannot describe them,
yet Uwazi makes them filterable by default. The clarification and selector
agents must see that, or they treat "modified since …" as impossible.

It also renders the instance's CONFIGURED LANGUAGES (keys, labels, default
flag). Without them the clarification agent cannot know which language keys
are valid and asks questions such as "which languages should the translation
be written into?" while noting that the instance's language set is not
visible. The languages come from the wired ``settings_api`` port.

Finally, it renders each property's LANGUAGE SCOPE and the rule that decides
it (:mod:`uwazi_admin_agent.domain.property_language_scope`): only the
free-text types are stored per language row, every other type is one value
shared by all of them. Without that, the agent asked "which language row
should receive that change?" about a multiselect — a question the data model
answers, so asking it is a gap in the agent's knowledge, not a real ambiguity.

It also renders TODAY'S DATE. The agent had no notion of the present, so a
document dated today (or earlier this month) read as "in the future" and it
asked the operator to change a date range that was already correct. The block
states the current day AND the rule: anything on or before today is present or
past; only a date strictly after today is future.

Pure formatting over fetched models; the fetch is best-effort: a failure to
read the schema must never block the clarification step (the agent falls back
to asking, behaving exactly as before).
"""

from __future__ import annotations

import asyncio
from datetime import date

from loguru import logger

from uwazi_admin_agent.domain.property_language_scope import language_scope_label, language_scope_rule
from uwazi_admin_agent.use_cases.admin_agent_deps import AdminAgentDeps
from uwazi_admin_agent.use_cases.instance_languages import (
    fetch_instance_languages,
    render_languages_section,
)
from uwazi_agent.domain.agent_template import AgentTemplate
from uwazi_api.domain.language import Language

# Uwazi's internal date properties: every template carries them in
# ``commonProperties`` (never in the template's own property list), and the
# template has no "Use as filter" setting for them because filtering is built
# in. The clarification + selector agents need this stated explicitly, or they
# treat "Date added"/"Date modified" as non-filterable.
INTERNAL_FILTERABLE_DATE_PROPERTIES: tuple[tuple[str, str], ...] = (
    ("creationDate", "Date added"),
    ("editDate", "Date modified"),
)


def render_template(template: AgentTemplate) -> str:
    """Render one template's property list as one line (pure).

    Each property carries its LANGUAGE SCOPE ("per-language" / "all languages"),
    so the agent can tell at a glance which properties need a language
    decision and which do not — the question it used to ask about a
    multiselect change (there is no language row choice for a shared value).

    The two Uwazi-managed date properties are appended to every non-empty
    template line with their default ``[filterable]`` marker: they never appear
    in ``template.properties`` (so they have no ``use_as_filter`` flag), but the
    question LLMs must not read that absence as "not filterable".
    """
    if not template.properties:
        return f"- {template.name}: (no custom properties)"
    parts: list[str] = []
    for prop in template.properties:
        # AgentPropertyType is a str-Enum; .value gives the lowercase Uwazi
        # name ("select", "multiselect", ...) the property docs use.
        descriptor = prop.type.value if hasattr(prop.type, "value") else str(prop.type)
        if prop.thesaurus_name:
            descriptor += f"; thesaurus: {prop.thesaurus_name}"
        rendered = f"{prop.name} ({descriptor}; {language_scope_label(descriptor)})"
        if prop.use_as_filter:
            rendered += " [filterable]"
        parts.append(rendered)
    for name, label in INTERNAL_FILTERABLE_DATE_PROPERTIES:
        parts.append(f'{name} (date; internal: "{label}"; all languages) [filterable]')
    return f"- {template.name}: {'; '.join(parts)}"


def render_internal_filterable_properties() -> str:
    """Render the always-filterable internal date properties (pure).

    Its own block, not a template line, because the properties are not
    template-specific: they exist on EVERY template and the template's own
    property list (and its ``[filterable]`` markers) cannot express them.
    """
    lines = [
        "INTERNAL DATE PROPERTIES — on EVERY template; Uwazi-managed (never a write target) and ALWAYS filterable "
        '(they have no "Use as filter" setting because Uwazi enables filtering by default):'
    ]
    lines.extend(
        f'- {name} — label "{label}"; type date; [filterable] with date_from/date_to '
        '(for example "modified since 2025-01-01").'
        for name, label in INTERNAL_FILTERABLE_DATE_PROPERTIES
    )
    return "\n".join(lines)


def render_current_date(today: date | None = None) -> str:
    """Today's date and the present-vs-future rule the agent must apply (pure).

    ``today`` is injectable so the block is testable without freezing time.
    """
    day = today or date.today()
    return "\n".join(
        [
            "CURRENT DATE (the instance's present — use it whenever a date is involved):",
            f"- Today is {day.isoformat()} ({day.strftime('%A')}).",
            "- A date ON OR BEFORE today is PRESENT or PAST, never future. A document dated today, earlier this "
            "week, or earlier this month is NOT a future date and is NOT a reason to question or change a date "
            "range. Only a date STRICTLY AFTER today is in the future; ask about that only if the value is "
            "clearly wrong or the operator explicitly asked for a future window.",
        ]
    )


def render_schema(
    templates: list[AgentTemplate],
    thesaurus_names: list[str],
    languages: list[Language] | None = None,
    today: date | None = None,
) -> str:
    """Render the fetched schema as the block the clarification prompt embeds (pure).

    Section headers are the literal strings the system prompt references.
    ``languages`` is ``None`` when the instance's language list could not be
    read, which is rendered as a distinct "unavailable" note so the agent does
    not mistake it for "no languages configured". ``today`` is injectable for
    tests; production reads the local current day.
    """
    template_lines = [render_template(t) for t in templates] or ["- (none)"]
    thesaurus_lines = [f"- {name}" for name in thesaurus_names] or ["- (none)"]
    return "\n".join(
        [
            render_current_date(today),
            "",
            "INSTANCE TEMPLATES (real property names — never ask which property exists; use these):",
            *template_lines,
            "",
            render_internal_filterable_properties(),
            "",
            language_scope_rule(),
            "",
            "THESAURI NAMES (controlled vocabularies for select/multiselect values):",
            *thesaurus_lines,
            "",
            render_languages_section(languages),
        ]
    )


async def fetch_schema_context(deps: AdminAgentDeps | None) -> str:
    """Fetch the instance schema through the wired deps and render it (best-effort).

    Templates, thesaurus names and configured languages are fetched in parallel
    (three independent read calls). Any failure — unwired ports, a dead
    instance, a domain error — degrades to a note naming the gap instead of
    raising: clarification must stay available when generation-time schema
    reads work but this pass's fetch hits a transient problem.
    """
    if deps is None:
        return "\n\n".join(
            [
                render_current_date(),
                "(instance schema unavailable: no template/thesaurus API wired — ask about anything the schema "
                "would answer)",
                render_internal_filterable_properties(),
            ]
        )
    try:
        templates, thesauri, languages = await asyncio.gather(
            deps.template_api.get_templates(),
            deps.thesauri_api.get_thesauris(language="en"),
            fetch_instance_languages(deps),
        )
        thesaurus_names = [t.name for t in thesauri]
    except Exception as exc:  # noqa: BLE001 — degrade, never block clarification
        logger.warning("clarification schema fetch degraded: {}", exc)
        return "\n\n".join(
            [
                render_current_date(),
                f"(instance schema unavailable: fetch failed ({type(exc).__name__}) — "
                "ask about anything the schema would answer)",
                render_internal_filterable_properties(),
            ]
        )
    return render_schema(list(templates), thesaurus_names, languages)
