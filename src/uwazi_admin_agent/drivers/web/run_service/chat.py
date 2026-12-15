"""Web driver module split out of the original ``run_service`` (behavior preserved)."""

from __future__ import annotations

from uwazi_admin_agent.domain.prompt_understanding import PromptUnderstanding
from uwazi_admin_agent.drivers.runtime import build_runtime
from uwazi_admin_agent.use_cases.clarify_prompt_use_case import ClarifyPromptUseCase


async def clarify_prompt(
    url: str,
    prompt: str,
    user: str,
    password: str,
    allowance_note: str = "",
) -> PromptUnderstanding:
    """Run the prompt-validation step: restate the prompt + surface ambiguities.

    A lightweight, tool-free LLM call that runs BEFORE generation so the operator
    can confirm/rephrase. ``allowance_note`` carries the operator-approved AI
    caps (already-formatted; empty when unset). The test set is never sent to
    the clarification prompt. Raises on LLM failure; the caller shows a skip
    affordance.
    """
    runtime = build_runtime(user=user, password=password, url=url)
    use_case = ClarifyPromptUseCase(llm=runtime.llm, deps=runtime.deps)
    return await use_case.execute(prompt, allowance_note=allowance_note)
