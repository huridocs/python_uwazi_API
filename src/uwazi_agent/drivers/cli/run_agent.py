import asyncio
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from uwazi_agent.adapters.llm.factory import build_llm
from uwazi_agent.adapters.uwazi_api.uwazi_api_adapter import UwaziApiAdapter
from uwazi_agent.llm_catalog import active_model_name
from uwazi_agent.logging_config import setup_logging
from uwazi_agent.use_cases.run_agent_use_case import RunAgentUseCase
from uwazi_api.domain.credentials import has_credentials
from uwazi_api.instance_urls import first_instance_url

PROJECT_ROOT = Path(__file__).resolve().parents[3]
load_dotenv(PROJECT_ROOT / ".env")

# ``UWAZI_URL`` may be a comma-separated LIST (the admin agent accepts several
# instances). This CLI targets exactly ONE — the first configured URL, the same
# convention the admin CLI and the property filler use.
UWAZI_URL = first_instance_url(os.environ.get("UWAZI_URL"))
if not UWAZI_URL:
    raise RuntimeError("UWAZI_URL is not set — point it at the instance to administer")
UWAZI_USER = os.environ.get("UWAZI_USER", "")
UWAZI_PASSWORD = os.environ.get("UWAZI_PASSWORD", "")
if not has_credentials(UWAZI_USER, UWAZI_PASSWORD):
    raise RuntimeError(
        "UWAZI_USER and UWAZI_PASSWORD are required — set them in the environment or the repo-root .env. "
        "No default account is ever assumed."
    )


MAX_CONTEXT_EXCHANGES = 10


async def main() -> None:
    setup_logging(url=UWAZI_URL, user=UWAZI_USER)

    uwazi_api = UwaziApiAdapter(user=UWAZI_USER, password=UWAZI_PASSWORD, url=UWAZI_URL)
    llm = build_llm()
    use_case = RunAgentUseCase(
        llm=llm,
        thesauri_api=uwazi_api,
        template_api=uwazi_api,
        template_mapper=uwazi_api.template_mapper,
        entity_api=uwazi_api,
        page_api=uwazi_api,
        relationship_type_api=uwazi_api,
        relationship_api=uwazi_api,
        settings_api=uwazi_api,
        stats_api=uwazi_api,
    )

    context_parts: list[str] = []

    while True:
        print("\n--- Enter your task (or press Enter or type 'exit' to quit) ---", file=sys.stderr)
        print("Task: ", end="", file=sys.stderr, flush=True)
        task = input().strip()
        if not task or task.lower() == "exit":
            break

        context = "\n\n".join(context_parts) if context_parts else ""

        print(f"Sending task to {active_model_name(os.environ)} via RunAgentUseCase...\n")
        result = await use_case.execute(task_description=task, context=context)

        sys.stderr.flush()
        print("\n=== Agent output ===")
        print(result.output)
        if result.thinking:
            print("\n=== Agent thinking ===")
            print(result.thinking)

        sys.stdout.flush()

        context_parts.append(f"Previous task: {task}\nPrevious answer: {result.output}")
        if len(context_parts) > MAX_CONTEXT_EXCHANGES:
            context_parts = context_parts[-MAX_CONTEXT_EXCHANGES:]


if __name__ == "__main__":
    asyncio.run(main())
