"""Turning a WRONG suggestion into a prompt-revision request (pure).

The review table shows what the run's script WOULD write. When a proposed value
is wrong, the fix belongs in the SCRIPT's logic, not in one row: the entity
detail window attaches the offending row (the entity, the property, Uwazi's
current value and the value the script proposed) to the prompt chat, so the
operator can say why it is wrong and the generation LLM revises the script with
that evidence in hand.

``correction_request`` is the text that request opens with; the operator's
explanation is folded into it. ``prompt_with_previous_script`` is how the fix
flow sends the run's CURRENT script alongside that prompt, so the generator
REVISES a script the operator already reviewed instead of recreating it from
scratch.

The helpers here are PURE (no I/O, no LLM) so the exact text the generation LLM
receives is unit-testable.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict

# The heading the correction's own details are rendered under, in the request
# the generation LLM receives.
CORRECTION_HEADING: str = "## Incorrect suggestion to fix"

# The heading the run's CURRENT script is attached under. The fix flow sends it
# with the prompt: the generator must revise that script, not start over.
PREVIOUS_SCRIPT_HEADING: str = "## Current script (revise it, do not start over)"

# What the trailing instruction asks for: a GENERAL rule, never a one-row hack. It also
# keeps the generation turn on the SAME authoring path as the first generation: the
# operator is adding information, so the improved script must be re-derived with the
# same tools (schema reads, extractor authoring, the benchmark) rather than patched.
_CORRECTION_INSTRUCTION: str = (
    "Change the SCRIPT's logic so it stops producing this value. Fix the general rule the "
    "script follows — do NOT special-case this entity's sharedId — and keep every other "
    "value the script already produces. Use the run's current script as the starting point "
    "and change only what this correction requires. Follow the same authoring logic as the "
    "first generation: you may call the SAME tools again (peek_entity_files, "
    "peek_segmentation_by_entity, peek_url_text, author_html_extractor and "
    "benchmark_extractor) to verify and improve the extraction strategy — the operator is "
    "giving you MORE information, so the result must get better, not worse. Benchmark any "
    "re-authored extractor against the known values before emitting the full improved "
    "script."
)


class SuggestionCorrection(BaseModel):
    """One review row the operator flagged as wrong, plus their explanation.

    Built from a :class:`~uwazi_admin_agent.domain.suggestion.Suggestion` by the
    entity window (the values are already rendered for display) and handed to
    the prompt chat, which records it as the opening request and renders it as
    an attachment above the conversation.
    """

    model_config = ConfigDict(frozen=True)

    suggestion_id: int | None = None
    shared_id: str
    entity_title: str = ""
    template_name: str | None = None
    language: str | None = None
    property_name: str | None = None
    property_label: str | None = None
    current_value: str = ""
    proposed_value: str = ""
    evidence: str = ""
    reason: str = ""
    op: str | None = None
    detail_key: str | None = None


# The heading the plan-pass crash report is attached under, in the repair
# request the generation LLM receives when a FRESHLY generated script crashed
# before any review table existed.
SCRIPT_CRASH_HEADING: str = "## Script crash to fix"

# The heading used when the safety gate refused the SOURCE before it ran. The
# repair has to restructure the rejected shape, not patch a traceback.
SCRIPT_REJECTED_HEADING: str = "## Script rejected before it ran"


def _previous_script_section(script: str, lead: str) -> str:
    """The failed source block both repair requests append (pure)."""
    script_text = (script or "").strip()
    if not script_text:
        return ""
    return f"\n\n{PREVIOUS_SCRIPT_HEADING}\n{lead}\n\n```python\n{script_text}\n```"


REJECTION_PREFIX: str = "ScriptRejected:"


def is_script_rejection(error: str) -> bool:
    """Whether a planning error is the safety gate's source REJECTION (pure).

    The gate stops a script BEFORE ``exec``; its message starts with
    ``ScriptRejected:``. That is different from a runtime crash: the plan may be
    right and only the script's shape wrong (a materialised scope, an import,
    a dunder). The repair request has to say so, or the authoring model patches
    a typo it will never find instead of restructuring the script.
    """
    return (error or "").strip().startswith(REJECTION_PREFIX)


def script_rejection_request(prompt: str, script: str, rejection: str, plan_kind: str | None = None) -> str:
    """The creation flow's repair request for a script the safety gate REJECTED (pure).

    The crash request tells the model to "fix ONLY what this crash requires"
    and cites helper typos. That is the wrong instruction for a gate rejection:
    the offending construct must be REPLACED, not patched. In particular, a
    script that discovers entities and then reads them per entity has to move
    the reads into ``for_each_entity``; a generic crash framing left the read
    loop in place and the second pass was rejected for the same reason.
    """
    prompt_text = (prompt or "").strip()
    refused = (rejection or "").strip()
    kind_text = f"plan_kind='{plan_kind}'" if (plan_kind or "").strip() else "the same plan_kind it declared"
    materialisation = any(
        marker in refused for marker in ("materiali", "query_entities", "discovers the entity set", "for_each_entity")
    )
    llm_batching = "llm_complete" in refused or "llm_map" in refused
    if materialisation:
        guidance = (
            "This is not a typo: the gate enforces the script's memory contract. A script that "
            "discovers entities with `query_entities` / `query_entities_full` and then reads them "
            "in a Python loop retains every read result, so it is refused. A task that reads per "
            "entity MUST walk the scope with the streaming tool:\n\n"
            "    def handle(entity, read):\n"
            "        # entity: {shared_id, title, template_name, language, metadata}\n"
            "        # read:   page(n=1) / segmentation() / files() / file_bytes(name) / url_text()\n"
            "        ...\n"
            '        return {"metadata": {...}, "context": ...}  # or {"skip": reason}\n\n'
            '    summary = for_each_entity(handle, template_name="...", filters=[...])\n\n'
            "`query_entities_full` itself is fine for a query or reference lookup: it fetches at "
            "most 10 000 entities per call, and a larger `limit` is clamped to that cap."
        )
    elif llm_batching:
        guidance = (
            "This is not a typo: the gate enforces the script's LLM concurrency contract. "
            "`llm_complete` and one-item `llm_map` calls are refused because they send one serial "
            "request per call. Rewrite the LLM work as batched `llm_map` calls:\n\n"
            "    instruction = ...  # constant across the batch (KV-cache friendly)\n"
            "    items = [text_a, text_b, ...]  # collect a batch of at least 2 entity texts\n"
            "    outs = llm_map(instruction, items)  # splits into batches and runs them concurrently\n"
            "    for item, reply in zip(items, outs):\n"
            "        ...  # outs[i] belongs to items[i]\n\n"
            "Collect the batch of texts before calling `llm_map`; never call the LLM once per "
            "entity and never use `llm_complete`."
        )
    else:
        guidance = (
            "This is not a typo: the gate refuses the construct the rejection names before running "
            "anything, so that construct must be removed or replaced — not patched around."
        )
    request = (
        f"{prompt_text}\n\n"
        f"{SCRIPT_REJECTED_HEADING}\n"
        "The script you generated was REJECTED by the safety gate BEFORE the planning pass ran it, "
        "so the run was not created. Here is the exact rejection:\n\n"
        f"{refused}\n\n"
        f"{guidance} "
        "Output the CORRECTED FULL script, keeping every other behavior and "
        f"{kind_text}; change only the shape the rejection names."
    )
    return request + _previous_script_section(
        script,
        "This is the rejected script. Restructure the part the rejection names; keep the rest.",
    )


def repair_request(prompt: str, script: str, error: str, plan_kind: str | None = None) -> str:
    """The repair request for a failed plan pass, chosen by failure kind (pure).

    A source REJECTION is a shape violation ("replace the materialised scope"),
    not a runtime crash ("fix the typo"), so the two get different instructions.
    """
    if is_script_rejection(error):
        return script_rejection_request(prompt, script, error, plan_kind)
    return script_repair_request(prompt, script, error, plan_kind)


def script_repair_request(prompt: str, script: str, error: str, plan_kind: str | None = None) -> str:
    """The creation flow's ONE self-repair round (pure).

    A freshly generated script that CRASHES during its first planning pass (the
    model wrote a helper or attribute that does not exist) used to end the whole
    generation with a bare traceback, and the operator's only escape was a Retry
    that re-authored the script from the SAME prompt — ready to repeat the typo.

    The traceback is exactly the evidence the authoring agent needs, so this is
    the request that re-opens the generation with it: the original task, the
    crash text, and the failed script to revise. The plan itself is NOT up for
    renegotiation — only the code that crashed changes, and the run's declared
    plan kind is stated so the repair cannot drift into a different plan.
    """
    prompt_text = (prompt or "").strip()
    crash = (error or "").strip()
    kind_text = f"plan_kind='{plan_kind}'" if (plan_kind or "").strip() else "the same plan_kind it declared"
    request = (
        f"{prompt_text}\n\n"
        f"{SCRIPT_CRASH_HEADING}\n"
        "The script you generated CRASHED while the review table was being built, so the run was not "
        "created. Here is the exact crash:\n\n"
        f"{crash}\n\n"
        "Output the CORRECTED FULL script. Fix ONLY what this crash requires — a misspelled or "
        "nonexistent helper name, an attribute the result object does not actually have, a wrong "
        f"shape — and keep every other behavior of the script, including {kind_text}. The plan is "
        "correct; the code is not."
    )
    script_text = (script or "").strip()
    if not script_text:
        return request
    return (
        f"{request}\n\n"
        f"{PREVIOUS_SCRIPT_HEADING}\n"
        "This is the crashed script. Revise it rather than starting over — everything the crash does "
        "not mention is presumed to work.\n\n"
        f"```python\n{script_text}\n```"
    )


def property_line(correction: SuggestionCorrection) -> str:
    """How the flagged property is named in the request ("Document Ref (document_ref)")."""
    label = (correction.property_label or "").strip()
    name = (correction.property_name or "").strip()
    if label and name and label != name:
        return f"{label} ({name})"
    return label or name or "(whole entity)"


def correction_summary(correction: SuggestionCorrection) -> str:
    """The compact attachment the chat shows above its conversation (pure)."""
    title = (correction.entity_title or "").strip() or correction.shared_id
    lines = [f"{title} — {correction.shared_id}"]
    if correction.template_name:
        lines.append(f"Template: {correction.template_name}")
    property_text = property_line(correction)
    if correction.language:
        property_text = f"{property_text} · {correction.language}"
    lines.append(f"Property: {property_text}")
    lines.append(f"Current value in Uwazi: {correction.current_value or '— (empty)'}")
    lines.append(f"Proposed value (wrong): {correction.proposed_value or '— (empty)'}")
    return "\n".join(lines)


def correction_request(correction: SuggestionCorrection) -> str:
    """The operator request that opens the fix turn (pure).

    It carries everything the generation LLM needs to understand the defect —
    the entity, the template/property, Uwazi's current value, the value the
    script proposed — plus the operator's explanation when they gave one. The
    closing instruction asks for a general rule, because a correction that only
    patches one entity leaves the rest of the table broken.
    """
    sections: list[str] = [CORRECTION_HEADING, _correction_body(correction), "", _CORRECTION_INSTRUCTION]
    return "\n".join(sections)


def correction_key(correction: SuggestionCorrection) -> tuple[str, str, str]:
    """The identity of one flagged row: (sharedId, language, property) (pure).

    Two clicks on the same row's "Fix the prompt" are the same fix, not two;
    the operator's explanation may differ, and the later one wins.
    """
    return (
        correction.shared_id.strip(),
        correction.language or "",
        correction.property_name or "",
    )


def merge_corrections(
    existing: list[SuggestionCorrection],
    incoming: SuggestionCorrection,
) -> list[SuggestionCorrection]:
    """``existing`` plus ``incoming``, replacing a row already flagged (pure).

    The chat accumulates the mistakes the operator flags across several
    "Fix the prompt" clicks, so the SAME row clicked twice must stay ONE fix
    (with the latest explanation) rather than produce duplicate sections in the
    regeneration request.
    """
    key = correction_key(incoming)
    merged: list[SuggestionCorrection] = []
    replaced = False
    for item in existing:
        if correction_key(item) == key:
            merged.append(incoming)
            replaced = True
        else:
            merged.append(item)
    if not replaced:
        merged.append(incoming)
    return merged


def combined_correction_request(corrections: list[SuggestionCorrection]) -> str:
    """The ONE operator request carrying every flagged row (pure).

    The operator can flag several wrong suggestions before regenerating: each
    is added to the chat's pending fixes, and they are sent together so ONE
    regeneration fixes them all. A single correction keeps the exact text of
    :func:`correction_request`; several are numbered under one heading with the
    same shared closing instruction.
    """
    if not corrections:
        return ""
    if len(corrections) == 1:
        return correction_request(corrections[0])
    sections: list[str] = [f"{CORRECTION_HEADING} ({len(corrections)} rows)"]
    for index, correction in enumerate(corrections, start=1):
        sections.extend(["", f"### Fix {index} of {len(corrections)}", _correction_body(correction)])
    sections.extend(["", "Why these suggestions are wrong:", "(see each fix above)", "", _CORRECTION_INSTRUCTION])
    return "\n".join(sections)


def _correction_body(correction: SuggestionCorrection) -> str:
    """One correction's evidence block, without the heading or instructions (pure)."""
    title = (correction.entity_title or "").strip() or correction.shared_id
    reason = correction.reason.strip() or "(the operator did not explain it; infer the cause from this row)"
    lines: list[str] = [
        f"Entity: {title} ({correction.shared_id})",
        f"Template: {correction.template_name or '(unknown)'}",
        f"Language: {correction.language or '(not language-specific)'}",
        f"Property: {property_line(correction)}",
        "",
        "Current value in Uwazi:",
        correction.current_value or "— (empty)",
        "",
        "Value the current script proposed (incorrect):",
        correction.proposed_value or "— (empty)",
    ]
    evidence = correction.evidence.strip()
    if evidence:
        lines.extend(["", "Evidence the script recorded for this row:", evidence])
    lines.extend(["", "Why this suggestion is wrong:", reason])
    return "\n".join(lines)


def prompt_with_previous_script(prompt: str, script: str) -> str:
    """Send ``prompt`` alongside the run's CURRENT script (pure).

    The fix flow's generator must revise a known-good script instead of writing
    a new one: the review table was built by that script, so keeping the parts
    that already work is what makes a correction a correction. An empty script
    (a run with no committed source) leaves the prompt untouched.
    """
    prompt_text = (prompt or "").strip()
    script_text = (script or "").strip()
    if not script_text:
        return prompt_text
    return (
        f"{prompt_text}\n\n"
        f"{PREVIOUS_SCRIPT_HEADING}\n"
        "This is the run's current, committed script — the one whose review table the "
        "operator is fixing. Revise it: apply every fix above and keep everything else "
        "that already works. Re-derive the changed logic the SAME way the first "
        "generation did: inspect the schema, sample the sources, and use "
        "author_html_extractor / benchmark_extractor when extraction accuracy is what "
        "must improve. The operator is adding information, so the new script must be "
        "better than this one.\n\n"
        f"```python\n{script_text}\n```"
    )


__all__ = [
    "CORRECTION_HEADING",
    "PREVIOUS_SCRIPT_HEADING",
    "SCRIPT_CRASH_HEADING",
    "SCRIPT_REJECTED_HEADING",
    "SuggestionCorrection",
    "combined_correction_request",
    "correction_key",
    "correction_request",
    "correction_summary",
    "is_script_rejection",
    "merge_corrections",
    "property_line",
    "prompt_with_previous_script",
    "repair_request",
    "script_rejection_request",
    "script_repair_request",
]
