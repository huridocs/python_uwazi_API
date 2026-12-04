"""Turn a ``RunConfig.prompt`` into a :class:`GeneratedScript`.

A thin pydantic-ai ``Agent`` use case: the agent plans the bulk change with
read/inspect tools (schema inspection, entity discovery sampling, HTML/URL
peeking, segmentation) and emits ONE deterministic script whose recorded
writes become the review table. The script is NEVER executed against Uwazi
during authoring (no dummy-validation gate, no dry run) — the operator's
review table IS the proof step. A script that CRASHES during that first
planning pass gets ONE repair round (see ``create_and_generate``): the
traceback re-opens this same authoring turn with the failed source before the
run is declared failed.

The generated script MAY call ``llm_complete``/``llm_map``; the LLM caps the
operator approves in the wizard (a request cap + a dollar cap) are enforced on
THOSE calls by the :class:`LlmLedger` bound into the script's namespace when
the planning pass runs — never on this generation conversation, which keeps
the built-in ``MAX_LLM_CALLS`` pydantic-ai cap. The approved caps are also
rendered into this agent's system prompt (see
:mod:`uwazi_admin_agent.use_cases.script_budget`): with an allowance the
generator should use the LLM where judgment genuinely helps, and with no
allowance it must stay pure-Python.

The model comes from the injected :class:`LlmPort` (reused from
``uwazi_agent``); the live :class:`AdminAgentDeps` (entity API, entity store,
...) is stored on the use case. The system prompt instructs the generator to
avoid the LLM tools in the script whenever pure computation suffices, so the
caps are a ceiling, not a quota. The instance's configured language keys are
appended to that prompt at run time: the script must only write languages the
instance actually has, never an invented candidate list.

Not unit-tested (needs an LLM); validated by import + agent construction with a
``TestModel`` and by the review-table flow.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from loguru import logger
from pydantic_ai import Agent, UsageLimits
from pydantic_ai.models import Model

from uwazi_admin_agent.configuration import (
    LLM_MAX_OUTPUT_TOKENS,
    MAX_LLM_CALLS,
    TRANSIENT_RETRY_ATTEMPTS,
    TRANSIENT_RETRY_BASE_SECONDS,
)
from uwazi_admin_agent.domain.generated_script import GeneratedScript
from uwazi_admin_agent.domain.llm_budget import LlmBudget
from uwazi_admin_agent.use_cases.admin_agent_deps import AdminAgentDeps
from uwazi_admin_agent.use_cases.author_extractor_tool import author_html_extractor, build_extractor_agent
from uwazi_admin_agent.use_cases.extraction_benchmark_tool import benchmark_extractor
from uwazi_admin_agent.use_cases.generation_stages import (
    STAGE_SCRIPT,
    STAGE_THINKING,
    benchmark_stage,
    tool_stage,
)
from uwazi_admin_agent.use_cases.instance_languages import fetch_instance_languages, system_prompt_with_languages
from uwazi_admin_agent.use_cases.llm_call_retry import run_with_transient_retries
from uwazi_admin_agent.use_cases.peek_file_tools import peek_entity_files, peek_file_text
from uwazi_admin_agent.use_cases.script_budget import system_prompt_with_script_budget
from uwazi_admin_agent.use_cases.segmentation_tools import peek_segmentation, peek_segmentation_by_entity
from uwazi_admin_agent.use_cases.system_prompt import SYSTEM_PROMPT
from uwazi_admin_agent.use_cases.url_fetch_tools import peek_url_text
from uwazi_agent.ports.llm_port import LlmPort
from uwazi_agent.use_cases.tools.get_template_names import list_templates
from uwazi_agent.use_cases.tools.get_templates_by_names import get_templates_by_names
from uwazi_agent.use_cases.tools.get_thesauris_by_names import get_thesauris_by_names
from uwazi_agent.use_cases.tools.get_thesauris_names import list_thesauri
from uwazi_agent.use_cases.tools.query_entities import query_entities


class GenerateScriptUseCase:
    """Build the script-generation agent, run it once, return a :class:`GeneratedScript`."""

    def __init__(
        self,
        llm: LlmPort,
        deps: AdminAgentDeps,
        max_requests: int = MAX_LLM_CALLS,
        max_output_tokens: int = LLM_MAX_OUTPUT_TOKENS,
        budget: LlmBudget | None = None,
    ) -> None:
        self._llm: LlmPort = llm
        # The operator-approved ceiling from the wizard's caps step: the
        # request cap pydantic-ai enforces for every turn, and the per-call
        # output budget (the GENERATION conversation's caps, not the script's).
        self._max_requests: int = max(1, max_requests)
        self._max_output_tokens: int = max(1, max_output_tokens)
        # The caps the operator approved for the GENERATED SCRIPT's own
        # llm_complete/llm_map calls. They are not enforced here (the planning
        # pass's ledger does that); they are rendered into the system prompt so
        # the generator plans LLM usage — or pure Python — with the real
        # allowance in view.
        self._budget: LlmBudget | None = budget
        self._deps: AdminAgentDeps = deps
        # Build the extractor subagent ONCE (the use case owns the LlmPort) and
        # share it with the author_html_extractor tool via the deps.
        deps.extractor_agent = build_extractor_agent(self._llm.get_model())

    @staticmethod
    def _build_agent(
        model: Model,
        max_output_tokens: int = LLM_MAX_OUTPUT_TOKENS,
        system_prompt: str = SYSTEM_PROMPT,
    ) -> Agent[AdminAgentDeps, GeneratedScript]:
        """Construct the pydantic-ai agent (no deps/llm instance needed).

        ``system_prompt`` defaults to the static contract; :meth:`execute` and
        :meth:`repair` pass the contract plus the instance's configured
        languages so the script never invents language keys.

        ``model_settings`` raises the per-call OUTPUT token budget above the
        provider default so a long script + the ``GeneratedScript`` JSON
        wrapping + reasoning fits; without it pydantic-ai aborts the final emit
        with ``UnexpectedModelBehavior`` (intermittent — short scripts fit the
        default). Scoped here rather than on the shared ``OllamaAdapter`` so
        only this package's generation is affected. Independent of
        ``UsageLimits(request_limit=...)`` (a request count, not tokens); both
        come from the operator-approved generation budget (the dollar cap
        approved in the wizard is for the SCRIPT's LLM tool calls, not here).
        """
        return Agent(
            model,
            system_prompt=system_prompt,
            deps_type=AdminAgentDeps,
            output_type=GeneratedScript,
            tools=[
                # Discovery sampling: entities (for the script's target set).
                query_entities,
                # Schema inspection: without these the LLM cannot learn a
                # template's property names/types/required-fields or thesaurus
                # labels, so it GUESSES (e.g. a `summary` property that does
                # not exist). These read-only tools are reused from
                # `uwazi_agent` (plan §3: import, not copy). All deps they
                # touch (template_api, thesauri_api, template_mapper,
                # schema_store) are wired in `drivers/runtime.py`.
                get_templates_by_names,
                list_templates,
                get_thesauris_by_names,
                list_thesauri,
                # HTML extraction: sampling peek tools + the nested extractor author.
                author_html_extractor,
                # Strategy evidence: score candidate extractors against the values
                # the samples ALREADY carry, before committing to a bulk write.
                benchmark_extractor,
                peek_entity_files,
                peek_file_text,
                # Document segmentation: read the structured text of a primary
                # document (paragraphs, page-ordered) for extraction over docs.
                peek_segmentation,
                peek_segmentation_by_entity,
                # External URL fetch: read a referenced page (an entity's Source
                # Page URL / URL attachment) when there is no uploaded file.
                peek_url_text,
            ],
            model_settings={"max_tokens": max_output_tokens},
        )

    async def _system_prompt(self) -> str:
        """The contract PLUS this instance's configured language keys and the approved script budget.

        The generator writes ``language=`` arguments, so it must know the real
        set. Without it the model invents candidate lists of ISO codes and the
        script plans writes into languages the instance does not have. The
        fetch is best-effort: on failure the prompt says the list is
        unavailable and forbids inventing one.

        The operator's caps for the generated script's LLM helpers follow the
        languages: they tell the generator whether it may spend on
        ``llm_complete``/``llm_map`` at all, and how far.
        """
        return system_prompt_with_script_budget(
            system_prompt_with_languages(SYSTEM_PROMPT, await fetch_instance_languages(self._deps)),
            self._budget,
        )

    async def execute(
        self,
        prompt: str,
        on_stage: Callable[[str], None] | None = None,
    ) -> GeneratedScript:
        """Run the agent once on ``prompt`` and return the generated script.

        ``on_stage`` (optional) receives a SHORT operator-facing sentence when
        the turn moves to a different kind of work (reading the schema,
        sampling entities, authoring the extractor, running the benchmark,
        emitting the script). The tasks table shows it beside the run's status
        so a minute-long generation reports what it is doing instead of a bare
        spinner. It must not block: the driver only writes a registry entry.

        Every turn starts from a FRESH conversation with the CURRENT system
        prompt. There is deliberately no history replay: a persisted
        conversation carries the system prompt of the moment it was captured,
        and pydantic-ai only injects ``system_prompt=`` when the history is
        empty — so a "repair" turn silently ran the OLD contract (the
        two-script selection/apply contract of early runs), whatever the prompt
        said. The whole operator context is folded into ``prompt`` instead
        (see :func:`uwazi_admin_agent.domain.prompt_chat.build_final_prompt_from_chat`).
        """
        agent = self._build_agent(self._llm.get_model(), self._max_output_tokens, await self._system_prompt())
        # Fresh count for every turn: the refinement cap is per generation turn,
        # and a turn starts from a fresh conversation (no history replay).
        self._deps.benchmark_refinements_used = 0
        # A transient provider failure (a 502, a read timeout, the server's own
        # retry budget exhausted) is retried ONCE before the operator sees
        # "Generation failed": the turn is long and expensive, and a single blip
        # used to throw the whole authoring turn away.
        run = await run_with_transient_retries(
            lambda: agent.run(
                prompt,
                deps=self._deps,
                usage_limits=UsageLimits(request_limit=self._max_requests),
                event_stream_handler=_stage_handler(on_stage),
            ),
            attempts=TRANSIENT_RETRY_ATTEMPTS,
            base_delay_seconds=TRANSIENT_RETRY_BASE_SECONDS,
            label="script generation",
        )
        script = self._coerce_result(run)
        logger.info("generated script: lines={} preview={}", script.python_code.count("\n") + 1, script.python_code[:200])
        return script

    @staticmethod
    def _coerce_result(run: Any) -> GeneratedScript:
        output = getattr(run, "output", None)
        if isinstance(output, GeneratedScript):
            return output
        raise RuntimeError(f"Agent returned an unsupported output type: {type(output).__name__}")


def _stage_handler(on_stage: Callable[[str], None] | None):
    """The pydantic-ai ``event_stream_handler`` that reports the current stage.

    Only TOOL BOUNDARIES are reported (not token deltas): a stage is a kind of
    work, and the table would otherwise be repainted on every streamed chunk.
    The benchmark is numbered, because re-running it is the refinement loop's
    visible signal.
    """
    if on_stage is None:
        return None

    benchmarks = 0
    last = ""

    def _report(text: str) -> None:
        nonlocal last
        if text == last:
            return
        last = text
        on_stage(text)

    async def _handle(ctx: Any, events: Any) -> None:
        nonlocal benchmarks
        from pydantic_ai.messages import (
            FinalResultEvent,
            FunctionToolCallEvent,
            OutputToolCallEvent,
        )

        async for event in events:
            if isinstance(event, FunctionToolCallEvent):
                name = event.part.tool_name
                if name == "benchmark_extractor":
                    benchmarks += 1
                    _report(benchmark_stage(benchmarks))
                else:
                    _report(tool_stage(name))
            elif isinstance(event, OutputToolCallEvent):
                _report(STAGE_SCRIPT)
            elif isinstance(event, FinalResultEvent):
                _report(STAGE_SCRIPT)

    _report(STAGE_THINKING)
    return _handle
