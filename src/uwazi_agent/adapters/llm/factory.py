"""Build the configured LLM port from ``LLM_PROVIDER`` and its variables.

This is the ONE place the agent's backend is chosen. Every driver (CLI, REST,
admin runtime, admin web) calls :func:`build_llm` instead of constructing an
adapter directly, so switching ``LLM_PROVIDER`` switches the whole application.

Resolution (see :mod:`uwazi_agent.llm_catalog`) happens on the mapping passed
in — ``os.environ`` by default — and every failure names the variable to set.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from loguru import logger

from uwazi_agent.adapters.llm.ollama_adapter import OllamaAdapter
from uwazi_agent.adapters.llm.opencode_adapter import OpenCodeAdapter
from uwazi_agent.adapters.llm.openrouter_adapter import OpenRouterAdapter
from uwazi_agent.llm_catalog import (
    require_api_key,
    resolve_base_url,
    resolve_model,
    resolve_provider,
)
from uwazi_agent.ports.llm_port import LlmPort


def build_llm(
    provider: str | None = None,
    env: Mapping[str, str] | None = None,
) -> LlmPort:
    """Return the :class:`LlmPort` for the configured provider.

    ``provider`` overrides ``LLM_PROVIDER`` (tests and tools); ``env`` defaults
    to ``os.environ``. Raises :class:`RuntimeError` on an unknown provider or a
    missing API key — before any network client is built.
    """
    resolved_env = os.environ if env is None else env
    spec = resolve_provider(resolved_env, provider)
    model = resolve_model(spec, resolved_env)
    base_url = resolve_base_url(spec, resolved_env)
    api_key = require_api_key(spec, resolved_env)

    logger.info("LLM provider={} model={}", spec.name, model)

    if spec.name == "ollama":
        return OllamaAdapter(model=model, base_url=base_url, api_key=api_key)
    if spec.name == "opencode":
        return OpenCodeAdapter(model=model, base_url=base_url, api_key=api_key)
    if spec.name == "openrouter":
        return OpenRouterAdapter(model=model, base_url=base_url, api_key=api_key)
    # Unreachable: resolve_provider only returns names from PROVIDERS.
    raise AssertionError(f"Unhandled LLM provider {spec.name!r}")


__all__ = ["build_llm"]
