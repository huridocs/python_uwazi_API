"""Build the LLM runtime a generated script's helpers run on.

The default is the application's configured provider (the shared
``build_llm``). When the run's manifest names a custom provider/model, the
runtime is rebuilt for that pair from the key store instead, so every
``llm_complete`` / ``llm_map`` call in the script is billed there.
"""

from __future__ import annotations

from uwazi_admin_agent.adapters.pydantic_ai_runtime import PydanticAiLlmRuntime
from uwazi_admin_agent.adapters.script_llm_key_store import load_script_llm_key
from uwazi_admin_agent.domain.manifest import MigrationManifest
from uwazi_admin_agent.domain.script_llm import script_llm_env
from uwazi_admin_agent.ports.llm_runtime_port import LlmRuntimePort
from uwazi_agent.adapters.llm.factory import build_llm
from uwazi_agent.ports.llm_port import LlmPort


def script_llm_runtime(
    url: str,
    manifest: MigrationManifest,
    *,
    fallback_llm: LlmPort | None = None,
) -> LlmRuntimePort:
    """The runtime for this run's script LLM calls (custom when configured).

    ``fallback_llm`` lets a caller pass the port it already built for the
    application default instead of building a second one. A configured
    provider without a stored key raises: silently falling back to the default
    account would spend the tokens the operator explicitly meant to avoid.
    """
    config = manifest.script_llm
    if config is None or not config.is_configured():
        return PydanticAiLlmRuntime(fallback_llm or build_llm())
    api_key = load_script_llm_key(url, config)
    if not api_key:
        raise RuntimeError(
            f"No API key is stored for the task's custom LLM provider ({config.label()}). "
            "Re-enter the key in the task wizard or remove the custom provider."
        )
    llm = build_llm(provider=config.provider, env=script_llm_env(config, api_key))
    return PydanticAiLlmRuntime(llm)


__all__ = ["script_llm_runtime"]
