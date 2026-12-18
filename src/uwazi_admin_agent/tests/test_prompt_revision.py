"""Isolated unit tests for the prompt-revision seam (per AGENTS.md).

Pure functions over literal inputs: no mocks, no network, no env credentials.
The prompt chat's LLM-backed turn is not unit-tested; the text it records —
what the generation LLM receives when the operator flags a wrong suggestion —
is.
"""

from __future__ import annotations

from uwazi_admin_agent.domain.prompt_revision import (
    CORRECTION_HEADING,
    PREVIOUS_SCRIPT_HEADING,
    SCRIPT_CRASH_HEADING,
    SCRIPT_REJECTED_HEADING,
    SuggestionCorrection,
    correction_request,
    correction_summary,
    is_script_rejection,
    prompt_with_previous_script,
    property_line,
    repair_request,
    script_rejection_request,
    script_repair_request,
)
from uwazi_admin_agent.domain.suggestion import Suggestion
from uwazi_admin_agent.drivers.web.review_page.entity_window import _suggestion_correction

CORRECTION = SuggestionCorrection(
    shared_id="abc123",
    entity_title="Case 7 — Land dispute",
    template_name="Decision",
    language="en",
    property_name="document_ref",
    property_label="Document Ref",
    current_value="— (empty)",
    proposed_value="2020-01-01",
    evidence="page 1: 'Ref. 2020-01-01'",
    reason="That date is the filing date, not the document reference.",
)


def test_property_line_prefers_the_label_and_keeps_the_raw_name() -> None:
    assert property_line(CORRECTION) == "Document Ref (document_ref)"


def test_property_line_falls_back_to_the_raw_name() -> None:
    raw_only = CORRECTION.model_copy(update={"property_label": "document_ref"})
    assert property_line(raw_only) == "document_ref"
    unnamed = CORRECTION.model_copy(update={"property_label": None, "property_name": None})
    assert property_line(unnamed) == "(whole entity)"


def test_correction_request_carries_the_row_and_the_operator_explanation() -> None:
    request = correction_request(CORRECTION)

    assert request.startswith(CORRECTION_HEADING)
    assert "Case 7 — Land dispute (abc123)" in request
    assert "Template: Decision" in request
    assert "Language: en" in request
    assert "Property: Document Ref (document_ref)" in request
    assert "Current value in Uwazi:\n— (empty)" in request
    assert "Value the current script proposed (incorrect):\n2020-01-01" in request
    assert "User feedback:\nThat date is the filing date" in request
    assert "Evidence the script recorded for this row" not in request
    assert "Change the SCRIPT's logic" not in request
    assert "do NOT special-case this entity's sharedId" not in request


def test_correction_request_without_feedback_keeps_only_the_values() -> None:
    request = correction_request(CORRECTION.model_copy(update={"reason": "  "}))
    assert "User feedback:" not in request
    assert "the operator did not explain it" not in request


def test_correction_request_omits_evidence_and_extra_prose() -> None:
    request = correction_request(CORRECTION)
    assert "Evidence the script recorded for this row" not in request
    assert "page 1: 'Ref. 2020-01-01'" not in request


def test_correction_summary_is_the_attachment_shown_above_the_chat() -> None:
    summary = correction_summary(CORRECTION)
    assert summary.splitlines() == [
        "Case 7 — Land dispute — abc123",
        "Template: Decision",
        "Property: Document Ref (document_ref) · en",
        "Current value in Uwazi: — (empty)",
        "Proposed value (wrong): 2020-01-01",
    ]


def test_correction_summary_falls_back_to_the_shared_id_as_title() -> None:
    summary = correction_summary(CORRECTION.model_copy(update={"entity_title": ""}))
    assert summary.startswith("abc123 — abc123")


def test_prompt_with_previous_script_sends_the_prompt_first_and_the_script_after() -> None:
    script = "def run(ctx):\n    ctx.update(...)\n"
    combined = prompt_with_previous_script("Fix the extraction.", script)

    assert combined.startswith("Fix the extraction.")
    assert PREVIOUS_SCRIPT_HEADING in combined
    assert "```python\ndef run(ctx):\n    ctx.update(...)\n```" in combined
    assert combined.index("Fix the extraction.") < combined.index("def run(ctx):")


def test_prompt_with_previous_script_without_a_script_changes_nothing() -> None:
    assert prompt_with_previous_script("Fix the extraction.", "  \n") == "Fix the extraction."


def test_the_entity_window_builds_the_correction_from_a_review_row() -> None:
    suggestion = Suggestion(
        run_id="run-1",
        shared_id="abc123",
        entity_title="Case 7",
        template_name="Decision",
        op="update",
        language="en",
        property_name="document_ref",
        proposed_value=[{"value": "2020-01-01", "language": "en"}],
        current_value=[{"value": "", "language": "en"}],
        context="page 1: 'Ref. 2020-01-01'",
    )

    correction = _suggestion_correction(suggestion, {"document_ref": "Document Ref"}, {})

    assert correction.shared_id == "abc123"
    assert correction.property_label == "Document Ref"
    assert correction.current_value == ""
    assert correction.proposed_value == "2020-01-01"
    assert correction.evidence == "page 1: 'Ref. 2020-01-01'"
    assert "Document Ref (document_ref)" in correction_request(correction)


def test_the_entity_window_uses_the_skip_reason_as_evidence() -> None:
    suggestion = Suggestion(
        run_id="run-1",
        shared_id="abc123",
        op="skipped",
        property_name=None,
        skip_reason="no_document",
        proposed_value="No primary document attached.",
    )

    correction = _suggestion_correction(suggestion, {}, {})

    assert correction.evidence == "No primary document is attached to this entity."


def test_script_repair_request_carries_prompt_crash_and_failed_source() -> None:
    """The repair turn sees the original task, the exact crash, the failed source.

    A freshly generated script that crashed the first planning pass used to end
    the run, and Retry re-authored from the SAME prompt — ready to repeat the
    typo. The repair request must instead re-open the generation WITH the
    traceback (the evidence) and the crashed source (the thing to revise), while
    saying the PLAN is not up for renegotiation.
    """
    request = script_repair_request(
        "Extract recommendations per judgment.",
        "res = query_entities('by_text', search_term='rec')\nids = res.S\n",
        "AttributeError: 'types.SimpleNamespace' object has no attribute 'S'",
        plan_kind="changes",
    )

    assert request.startswith("Extract recommendations per judgment.")
    assert SCRIPT_CRASH_HEADING in request
    assert "'types.SimpleNamespace' object has no attribute 'S'" in request
    assert "Output the CORRECTED FULL script" in request
    assert "plan_kind='changes'" in request
    # The failed source rides along for revision, under the shared heading.
    assert PREVIOUS_SCRIPT_HEADING in request
    assert "res.S" in request


def test_script_repair_request_states_the_kind_constraint_without_a_declared_kind() -> None:
    request = script_repair_request("Do the thing.", "x = 1\n", "NameError: y", plan_kind=None)

    assert "the same plan_kind it declared" in request


def test_script_repair_request_without_a_failed_script_skips_the_source_section() -> None:
    request = script_repair_request("Do the thing.", "   \n", "NameError: y", plan_kind="query")

    assert PREVIOUS_SCRIPT_HEADING not in request
    assert "NameError: y" in request


REJECTION = (
    "ScriptRejected: this script discovers the entity set and then reads entities "
    "(get_segmentation), so memory grows with the scope. Use for_each_entity(handle, template_name=..., "
    "filters=...) with a per-entity handler — the tool fetches one entity, calls the handler, records "
    "the result and drops it."
)


def test_is_script_rejection_separates_the_gate_from_a_runtime_crash() -> None:
    assert is_script_rejection(REJECTION)
    assert is_script_rejection("  ScriptRejected: import statements are not allowed.")
    assert not is_script_rejection("AttributeError: 'NoneType' object has no attribute 'get'")
    assert not is_script_rejection("")


def test_script_rejection_request_asks_for_a_rewrite_not_a_typo_patch() -> None:
    request = script_rejection_request(
        "Link Rec.states from rec text.",
        "recs = query_entities_full('by_template', template_name='Rec', limit=10000)\n",
        REJECTION,
        plan_kind="changes",
    )

    assert request.startswith("Link Rec.states from rec text.")
    assert SCRIPT_REJECTED_HEADING in request
    assert "limit=10000" in request
    # The gate's rule, stated as a rewrite: stream the reads, keep queries bounded.
    assert "for_each_entity" in request
    assert "most 10 000 entities per call" in request
    assert "plan_kind='changes'" in request
    # The crash request's "patch only the typo" instruction would hide the fix.
    assert "Fix ONLY what this crash requires" not in request
    assert PREVIOUS_SCRIPT_HEADING in request


def test_script_rejection_request_explains_batched_llm_map() -> None:
    rejection = (
        "ScriptRejected: `llm_complete` is not allowed because it issues ONE serial request per call. "
        "Use `llm_map(instruction, items)` instead."
    )
    request = script_rejection_request(
        "Classify the documents.",
        "reply = llm_complete('Label', text)\n",
        rejection,
        plan_kind="changes",
    )
    assert "llm_map(instruction, items)" in request
    assert "at least 2 entity texts" in request
    assert "never call the LLM once per entity" in request


def test_repair_request_dispatches_by_failure_kind() -> None:
    rejected = repair_request("Do the thing.", "x = 1\n", REJECTION, "changes")
    crashed = repair_request("Do the thing.", "x = 1\n", "NameError: y", "changes")

    assert SCRIPT_REJECTED_HEADING in rejected
    assert SCRIPT_REJECTED_HEADING not in crashed
    assert SCRIPT_CRASH_HEADING in crashed
