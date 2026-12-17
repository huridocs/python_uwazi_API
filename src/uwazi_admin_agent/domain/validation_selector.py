"""The LLM-authored entity selector that picks an entity population.

Two uses share one selector contract: the wizard's test-set selector (a held-out
sample described by the operator) and the fill task's change-population selector
(the entities matching a custom scope condition). The operator DESCRIBES the
population ("the 2024 judgments of the Kigali court", "these shared ids: ...",
"every entity modified since March"). A free-text instance search cannot
express that — it has no property filters, no dates, no id lists — so the
description is turned into a small Python selector by the LLM: the same
``query_entities`` / ``query_entities_full`` helpers a generated script already
uses, in a read-only namespace, with ``result`` holding the chosen entities.

Pure: the prompt builders, the output model, and the normalization of whatever
the selector put in ``result``. The execution lives in
:mod:`uwazi_admin_agent.use_cases.validation_sampling` (test set) and
:mod:`uwazi_admin_agent.use_cases.task_scope` (change population).
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

_SELECTOR_CONTRACT = """\
ALREADY BOUND — never import them, never define them:
  query_entities(mode, language='en', limit=10000, search_term=None,
                 template_name=None, filters=None, published=None,
                 shared_ids=None)
      mode "by_text"     — fuzzy free-text search (`search_term`).
      mode "by_filter"   — exact filters on the template's FILTERABLE
                           (`use_as_filter`) properties. `filters` is a list of
                           dicts, AND-combined:
                             {"property_name": <name>, "values": [<labels>]}
                             {"property_name": <name>, "date_from": "YYYY-MM-DD",
                              "date_to": "YYYY-MM-DD"}
                           `values` are thesaurus LABELS (never UUIDs).
      mode "by_template" — every entity of one template (`template_name`).
      mode "by_ids"      — the entities you name (`shared_ids`).
      RETURN SHAPES (get this right — the wrong one raises AttributeError):
        * "by_ids" returns a LIST of entity dicts (the SAME dict shape as
          query_entities_full), so read each id with `d["shared_id"]`:
              dicts = query_entities(mode="by_ids", shared_ids=["abc123"])
              result = [d["shared_id"] for d in dicts]
              # WRONG: dicts.summary, dicts["summary"]
        * "by_text" / "by_filter" / "by_template" return an OBJECT with
          ATTRIBUTE access (never subscript it):
              res = query_entities(mode="by_template", template_name="Judgment")
              result = res.summary.shared_ids   # every matched id (a list[str])
              # WRONG: res["summary"], list(res), res[0]
  query_entities_full(mode, language='en', limit=10000, search_term=None,
                      template_name=None, filters=None, published=None)
      The SAME three SEARCH modes ("by_text"/"by_filter"/"by_template" — NOT
      "by_ids"), returning a list[dict] of full entity dicts instead:
          shared_id, title, template_name, metadata, creation_date, edit_date
      Subscript it like a list; never use attribute access on it.
  json, re, datetime, collections, itertools are bound like modules
  (`json.loads`, `datetime.datetime.now()`, `re.search`, ...).

FILTER SHAPE (`filters`, `by_filter` mode only — a list of dicts, AND-combined,
one per property):
  - set-valued properties (`select`/`multiselect`/`relationship`):
        {"property_name": <name>, "values": [<labels>]}
    SPECIAL VALUE `"any"` = the property HAS a value (a server-side exists
    query); SPECIAL VALUE `"missing"` = the property is UNSET;
    `["missing", "label1"]` matches either. Both sentinels work on set-valued
    properties ONLY — do NOT use them on text/markdown properties.
  - date properties:
        {"property_name": <name>, "date_from": "YYYY-MM-DD",
         "date_to": "YYYY-MM-DD"}    (either or both, inclusive)
  - `creationDate` (label "Date added") and `editDate` (label "Date modified")
    are filterable on EVERY template even though they are not custom
    properties.
  Only properties marked [filterable] in the schema may be filtered on.

ENTITY METADATA SHAPE (CRITICAL — filtering on a wrong shape silently finds
nothing):
    `d["metadata"]` maps a property NAME to its value, and the value's shape
    depends on the property TYPE (the values are ALREADY what an operator reads,
    never `{"value": ...}` envelopes):
      - text / markdown / select / date / numeric / link -> ONE value:
            {"title": "Case A", "metadata": {"summary": "the text", "court": "Kigali"}}
      - multiselect -> a LIST of labels:  ["alpha", "beta"]
      - relationship -> a LIST of dicts with `shared_id` and `title`:
            [{"shared_id": "abc123", "title": "Japan"}]
    A property the entity does not carry is ABSENT from `metadata` (use
    `d["metadata"].get(name)`, never `d["metadata"][name]`). NEVER look for a
    "value" key inside a metadata entry: only a relationship entry carries
    `shared_id`, and no entry carries a "language" key.

OUTPUT — set `result` to EITHER a list of shared ids (strings) or a list of
entity dicts. Anything else is rejected:
    # entities matching a property filter:
    docs = query_entities_full(
        mode="by_filter", template_name="Document",
        filters=[{"property_name": "Author", "values": ["any"]}])
    result = docs
    # a condition only Python can express: fetch BROADLY, filter, return ALL
    # the matches (never slice the result to a requested size)
    docs = query_entities_full(mode="by_template", template_name="Document")
    result = [d for d in docs if "imprisonment" in (d["title"] or "").lower()]
    # entities named explicitly by the operator:
    dicts = query_entities(mode="by_ids", shared_ids=["abc123", "def456"])
    result = [d["shared_id"] for d in dicts]

RULES
  - READ only. There are no write helpers and no LLM helpers; do not try.
  - Deterministic: there is no `random`, and repeated runs must select the
    same entities.
  - Copy template and property names EXACTLY as the schema spells them
    (Uwazi template names are case-sensitive), and only filter on properties
    marked [filterable]. The internal date properties `creationDate` (label
    "Date added") and `editDate` (label "Date modified") are [filterable] on
    EVERY template by default even though they are not custom properties;
    filter them with `date_from`/`date_to`.
  - Never hardcode a shared id unless the operator supplied it.
  - 10000 CAP: a search reads at most 10 000 entities (the Elasticsearch
    window). `by_template` is newest-first, so it is the right call for "the
    newest N"; if the needed entities may be older than that window, partition
    with `by_filter` (specific labels or `values=["any"]`) and/or
    `creationDate` `date_from`/`date_to` windows and query each part. Never
    assume a template has fewer than 10 000 entities.
  - Keep it short: one or two calls, no functions, no classes, no imports.
"""

SELECTOR_SYSTEM_PROMPT = (
    """\
You write ONE short Python snippet that SELECTS the entities of a Uwazi test
set. The snippet is executed as-is in a read-only sandbox: it may only READ
entities and must set the variable `result`.

"""
    + _SELECTOR_CONTRACT
    + """
TEST-SET RULES
  - ORDER: `by_text`/`by_filter`/`by_template` return NEWEST-CREATED FIRST.
    Return the population in the order the operator asked for; sort explicitly
    only when that order is not newest-first (e.g. "oldest first").
  - The ENGINE applies the cap: it keeps at most the requested number of
    ELIGIBLE entities, in the order you return them, and drops any entity
    without a value for the measured property. Apply every condition FIRST,
    then return the matches in order. It is fine to stop collecting once you
    have at least the requested number of ELIGIBLE matches (or all of them when
    fewer exist); NEVER slice the candidate window before filtering.
  - NEVER truncate before filtering: `limit` bounds how many CANDIDATES a
    discovery call reads, not how many entities the test set keeps. Never pass
    the requested sample size as `limit`: reading the newest N entities and
    then filtering them returns fewer than asked. Read a broad window (default
    10000, or a server-side filter that narrows first), apply every condition,
    then return the matches; the engine takes the first N.
  - SCOREABLE candidates: when the measured property (name in CONSTRAINTS) is
    filterable and select/multiselect/relationship, add
    `{"property_name": <measured>, "values": ["any"]}` to `filters` so every
    candidate you return can actually be scored.

INSTANCE SCHEMA (the real templates, properties and languages — never invent):
{instance_schema}
"""
)

TASK_SCOPE_SYSTEM_PROMPT = (
    """\
You write ONE short Python snippet that SELECTS the entities matching a task's
change-scope condition in a Uwazi instance. The snippet is executed as-is in a
read-only sandbox: it may only READ entities and must set the variable `result`.

"""
    + _SELECTOR_CONTRACT
    + """
TASK-POPULATION RULES
  - The operator's condition is the whole population rule. Follow its ordering,
    total count, per-category quotas and fallback rules exactly.
  - The engine does NOT top up, trim, or re-rank a returned list to fit a count.
    It only removes ids outside the target template(s) or date window and ids
    that fail the declared source/language preconditions.
  - If the condition specifies a final total or maximum ("N entities", "at most
    N", "100 in total", etc.), set `result_limit = N` (a positive integer). You
    MAY return an over-selected candidate buffer in the condition's priority
    order (preferred candidates first, fallback candidates after); the engine
    applies its template/date/source filters first, then keeps at most the first
    N usable entities. If the condition has no total maximum, do NOT set
    `result_limit` and return every matching entity.
  - If the condition specifies per-category quotas, fallback fill or a ranking,
    enforce them in the returned list order; `result_limit` only enforces the
    final total after the engine's preconditions.
  - ORDER: return entities in the instance's discovery order unless the
    condition asks for a different order (for example, preferred categories
    first and fallback categories later).
  - If the condition is only expressible in Python, fetch BROADLY, apply every
    condition, and return all matches (or the ordered candidate buffer above
    when a total limit is specified).
  - The target property is NOT the selection criterion unless the condition
    names it; never filter by whether it already has a value.

INSTANCE SCHEMA (the real templates, properties and languages — never invent):
{instance_schema}
"""
)


class EntitySelector(BaseModel):
    """The selector code the LLM wrote for the operator's description."""

    python_code: str = Field(
        min_length=1,
        description="The snippet: read-only discovery calls that set `result` to the selected shared ids.",
    )
    description: str | None = Field(default=None, description="One sentence: which entities it selects and why.")


def build_selector_request(
    explanation: str,
    *,
    template_names: list[str],
    property_name: str,
    sample_size: int,
    language: str,
    property_type: str = "",
) -> str:
    """The user prompt for the test-set selector turn (pure).

    The test-set selection is independent from the task's change population and
    date scope: the operator describes the test entities directly, and the
    harness scores the generated script against them in isolation.
    """
    templates = ", ".join(name for name in template_names if name.strip()) or "the templates the task targets"
    measured = f"{property_name} ({property_type})" if property_type.strip() else property_name
    lines = [
        "OPERATOR DESCRIPTION of how the test entities must be chosen:",
        (explanation or "").strip() or "(none given)",
        "",
        "CONSTRAINTS",
        f"- Target template(s): {templates}",
        f"- Measured property (the score reads it; entities must already carry a value): {measured}",
        f"- Language row to read: {language}",
        f"- The engine keeps at most {max(1, int(sample_size))} eligible entities, in the order you return them.",
        "",
        "Write the selector snippet and set `result`.",
    ]
    return "\n".join(lines)


def build_task_scope_selector_request(
    explanation: str,
    *,
    template_names: list[str],
    language: str,
    property_name: str = "",
    property_type: str = "",
) -> str:
    """The user prompt for the task-scope selector turn (pure).

    Supports both the test-set selector and the task-population selector.
    """
    templates = ", ".join(name for name in template_names if name.strip()) or "all templates"
    lines = [
        "OPERATOR CONDITION that selects the entities the task changes:",
        (explanation or "").strip() or "(none given)",
        "",
        "CONSTRAINTS",
        f"- Target template(s): {templates}",
        f"- Language row to read: {language}",
    ]
    if property_name.strip():
        target = f"{property_name} ({property_type})" if property_type.strip() else property_name
        lines.append(f"- Target property (written by the task; not itself a selection rule): {target}")
    lines.extend(
        [
            "",
            "Follow every total count, per-category quota, ordering and fallback rule",
            "in the operator condition inside the selector itself.",
            "The engine does NOT apply a sample cap and does NOT trim or top up the",
            "result; it only removes ids outside the target templates/date window and",
            "ids failing the declared source/language preconditions.",
            "When the condition specifies a final total or maximum N, set",
            "`result_limit = N`; you may return an ordered over-selected candidate",
            "buffer (preferred candidates first, fallback candidates later), because the",
            "engine keeps at most the first N eligible entities after its filters.",
            "Write the selector snippet and set `result`.",
        ]
    )
    return "\n".join(lines)


def selector_entity_dicts(value: Any) -> dict[str, dict[str, Any]]:
    """The entity dicts a selector returned, keyed by shared id (pure).

    Accepts a list of dicts (``query_entities_full`` / ``by_ids`` shapes), a
    single dict, or a list of ids (which yields nothing — the caller fetches
    them). Non-dict entries are ignored rather than trusted.
    """
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return {}
    found: dict[str, dict[str, Any]] = {}
    for item in value:
        if isinstance(item, dict):
            shared_id = str(item.get("shared_id") or "").strip()
            if shared_id:
                found.setdefault(shared_id, item)
    return found


def selector_shared_ids(value: Any) -> list[str]:
    """The shared ids a selector returned, in order and deduplicated (pure).

    Accepts ids, entity dicts (``shared_id``), a result object (``.summary``
    with ``shared_ids``) or a single value, so an LLM that returns
    ``result = res`` instead of ``result = res.summary.shared_ids`` still works.

    A bound read helper that refuses (``"Error: 'by_ids' mode requires ..."``) or
    an ``EntitySelector`` object comes back as its STRING with no ids: taking
    an error message as an id would freeze a set of entities that do not exist.
    """
    if isinstance(value, str):
        # A bound helper's refusal ("Error: ...") is not an id: freezing it would
        # point the set at an entity that does not exist.
        if value.lstrip().startswith("Error"):
            return []
        candidate = _strip_id(value)
        return [candidate] if candidate else []
    summary = getattr(value, "summary", None)
    if summary is not None:
        value = getattr(summary, "shared_ids", None) or []
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    ids: list[str] = []
    for item in value:
        if isinstance(item, dict):
            candidate = _strip_id(str(item.get("shared_id") or ""))
        else:
            candidate = _strip_id(str(item or ""))
        if candidate and candidate not in ids:
            ids.append(candidate)
    return ids


def selector_result_limit(value: Any) -> int | None:
    """Normalize an optional selector ``result_limit`` to a positive int (pure).

    A task-scope selector may set ``result_limit`` when the operator condition
    specifies a final total or maximum. The resolver applies it AFTER its
    template/date/source filters, so a selector can return an ordered buffer and
    still end up with at most the requested number of usable entities. Every
    other value (``None``, booleans, non-positive numbers, non-numeric strings)
    means "no limit" so a malformed optional annotation can neither fail nor
    truncate the scope.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            parsed = int(text)
            return parsed if parsed > 0 else None
    return None


def _strip_id(value: str) -> str:
    """One candidate shared id, trimmed (empty when blank) (pure)."""
    return value.strip()


# A token that looks like a Uwazi sharedId: the ids are short alphanumeric
# strings (``6g14bm8ub1a``). The pattern deliberately accepts any 4+ character
# run without spaces/punctuation so a hand-written "use entities with shared id
# abc123, def456" still yields both, while ordinary words ("entities", "with")
# can be probed and simply resolve to nothing.
_SHARED_ID_TOKEN = re.compile(r"[A-Za-z0-9_-]{4,}")


def shared_ids_in_text(text: str) -> list[str]:
    """The sharedId-shaped tokens an operator's description names (pure).

    Used as a FALLBACK when the LLM-authored selector fails or selects nothing:
    an operator who wrote "these shared ids: abc123, def456" asked for exactly
    those entities, and a selector that cannot run must not silently produce a
    set of some OTHER entities (or none at all). The candidates are probed
    against the instance by the caller, so a word that is not an id costs one
    failed lookup, never a wrong set.
    """
    found: list[str] = []
    for token in _SHARED_ID_TOKEN.findall(text or ""):
        if token not in found:
            found.append(token)
    return found


__all__ = [
    "SELECTOR_SYSTEM_PROMPT",
    "TASK_SCOPE_SYSTEM_PROMPT",
    "EntitySelector",
    "build_selector_request",
    "build_task_scope_selector_request",
    "selector_entity_dicts",
    "selector_shared_ids",
    "selector_result_limit",
    "shared_ids_in_text",
]
