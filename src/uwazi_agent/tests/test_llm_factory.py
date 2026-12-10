"""Isolated unit tests for the LLM provider factory (construction only).

Building an adapter and its pydantic-ai model is lazy — no request is sent — so
these tests exercise the selection rules with literal env dicts: no network, no
process environment, no mocks.
"""

from __future__ import annotations

import pytest
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.models.openai import OpenAIChatModel

from uwazi_agent.adapters.llm.factory import build_llm
from uwazi_agent.adapters.llm.ollama_adapter import OllamaAdapter
from uwazi_agent.adapters.llm.opencode_adapter import OpenCodeAdapter
from uwazi_agent.adapters.llm.openrouter_adapter import OpenRouterAdapter


def test_defaults_to_ollama() -> None:
    llm = build_llm(env={"OLLAMA_API_KEY": "test-key"})

    assert isinstance(llm, OllamaAdapter)
    assert llm.model_name == "deepseek-v4.1-flash:1017-cloud"
    assert llm.base_url == "https://ollama.com/v1"
    assert llm.api_key == "test-key"


def test_ollama_get_model_is_lazy_and_typed() -> None:
    llm = build_llm(env={"OLLAMA_API_KEY": "test-key"})

    assert isinstance(llm.get_model(), OllamaModel)


def test_opencode_is_selected_with_its_own_defaults() -> None:
    llm = build_llm(env={"LLM_PROVIDER": "opencode", "OPENCODE_API_KEY": "oc_sk_test"})

    assert isinstance(llm, OpenCodeAdapter)
    assert llm.model_name == "deepseek-v4.1-flash"
    assert llm.base_url == "https://opencode.ai/inference/openai/v1"
    assert isinstance(llm.get_model(), OpenAIChatModel)


def test_opencode_honors_model_and_go_base_url_overrides() -> None:
    llm = build_llm(
        env={
            "LLM_PROVIDER": "opencode",
            "OPENCODE_API_KEY": "oc_sk_test",
            "OPENCODE_MODEL": "claude-sonnet-4-5",
            "OPENCODE_BASE_URL": "https://opencode.ai/inference/go/openai/v1",
        }
    )

    assert llm.model_name == "claude-sonnet-4-5"
    assert llm.base_url == "https://opencode.ai/inference/go/openai/v1"


def test_generic_model_override_wins_over_the_provider_variable() -> None:
    llm = build_llm(
        env={
            "LLM_PROVIDER": "opencode",
            "OPENCODE_API_KEY": "oc_sk_test",
            "OPENCODE_MODEL": "kimi-k3",
            "LLM_MODEL": "glm-5.3",
        }
    )

    assert llm.model_name == "glm-5.3"


def test_openrouter_needs_a_model_and_a_key() -> None:
    with pytest.raises(RuntimeError, match="OPENROUTER_MODEL"):
        build_llm(env={"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key"})

    llm = build_llm(env={"LLM_PROVIDER": "openrouter", "OPENROUTER_API_KEY": "test-key", "OPENROUTER_MODEL": "vendor/model"})
    assert isinstance(llm, OpenRouterAdapter)
    assert llm.base_url == "https://openrouter.ai/api/v1"


def test_missing_key_raises_before_any_adapter_exists() -> None:
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        build_llm(env={"LLM_PROVIDER": "opencode"})


def test_unknown_provider_raises() -> None:
    with pytest.raises(RuntimeError, match="Supported providers"):
        build_llm(env={"LLM_PROVIDER": "nope", "OPENCODE_API_KEY": "oc_sk_test"})


def test_explicit_provider_argument_overrides_the_environment() -> None:
    llm = build_llm(provider="opencode", env={"LLM_PROVIDER": "ollama", "OPENCODE_API_KEY": "oc_sk_test"})

    assert isinstance(llm, OpenCodeAdapter)


def test_opencode_requests_carry_a_session_header() -> None:
    """The gateway answers 400 MissingSessionID without x-opencode-session."""
    llm = build_llm(env={"LLM_PROVIDER": "opencode", "OPENCODE_API_KEY": "oc_sk_test"})

    model = llm.get_model()

    assert llm.session_id
    assert model.client.default_headers["x-opencode-session"] == llm.session_id
