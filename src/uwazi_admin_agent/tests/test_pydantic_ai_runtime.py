"""Isolated unit tests for the pydantic-ai runtime's prompt/usage helpers (per AGENTS.md).

Real objects throughout: a real :class:`pydantic_ai.AgentRunResult` carrying a
real :class:`pydantic_ai.usage.RunUsage`, the real :func:`_usage_of` transform,
and the pure prompt builders. No network, no model, no instance, no mocks.
"""

import os

from pydantic_ai import AgentRunResult
from pydantic_ai._agent_graph import GraphAgentState
from pydantic_ai.usage import RunUsage

from uwazi_admin_agent.adapters.pydantic_ai_runtime import (
    _batch_prompt,
    _complete_prompt,
    _usage_of,
)
from uwazi_admin_agent.domain.llm_budget import LlmUsage


def _run_with(usage: RunUsage) -> AgentRunResult[str]:
    """A real run result whose accumulated usage is ``usage``."""
    state = GraphAgentState()
    state.usage = usage
    return AgentRunResult("output", _state=state)


def test_usage_of_reads_the_run_usage_property() -> None:
    """pydantic-ai 2.x exposes ``usage`` as a property, not a callable."""
    run = _run_with(RunUsage(requests=2, input_tokens=30, output_tokens=12))

    assert _usage_of(run) == LlmUsage(requests=2, input_tokens=30, output_tokens=12)


def test_usage_of_defaults_to_zero_for_a_fresh_run() -> None:
    """A run that made no request yet converts to an all-zero usage."""
    assert _usage_of(_run_with(RunUsage())) == LlmUsage()


def test_complete_prompt_keeps_the_instruction_prefix_identical_across_texts() -> None:
    first = _complete_prompt("Extract the date.", "first document")
    second = _complete_prompt("Extract the date.", "second document")
    shared = "### INSTRUCTION\nExtract the date.\n\n### TEXT\n"
    assert first.startswith(shared)
    assert second.startswith(shared)
    assert os.path.commonprefix([first, second]) == shared


def test_batch_prompt_puts_variable_items_after_rules_instruction_and_count() -> None:
    first = _batch_prompt("Label every item.", ["alpha", "beta"])
    second = _batch_prompt("Label every item.", ["gamma", "delta"])
    shared_prefix = first.split("alpha", 1)[0]
    assert shared_prefix.startswith("Process every item independently and reply with ONLY a JSON array")
    assert "### INSTRUCTION\nLabel every item." in shared_prefix
    assert "You are given 2 item(s)" in shared_prefix
    assert shared_prefix.endswith("### ITEM 0\n")
    assert second.startswith(shared_prefix)
    assert os.path.commonprefix([first, second]) == shared_prefix
    # A different call-site instruction still shares the static format rules.
    other = _batch_prompt("Another task.", ["alpha", "beta"])
    shared_rules = first.split("### INSTRUCTION", 1)[0]
    assert other.startswith(shared_rules)
    assert len(shared_rules) > 100
