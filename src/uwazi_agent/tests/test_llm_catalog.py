"""Isolated unit tests for the LLM provider catalog (pure env resolution).

Per ``AGENTS.md``: no mocks, no network, no process environment. Every function
in :mod:`uwazi_agent.llm_catalog` takes the mapping to read, so these tests pass
literal dicts.
"""

from __future__ import annotations

import pytest

from uwazi_agent.llm_catalog import (
    DEFAULT_PROVIDER,
    PROVIDERS,
    active_model_name,
    cli_model_id,
    cli_model_ref,
    require_api_key,
    resolve_base_url,
    resolve_max_output_tokens,
    resolve_model,
    resolve_prices,
    resolve_provider,
)


def test_default_provider_is_ollama_when_unset() -> None:
    assert DEFAULT_PROVIDER == "ollama"
    assert resolve_provider({}).name == "ollama"


@pytest.mark.parametrize("raw", ["", "   ", "\t\n"])
def test_blank_provider_falls_back_to_ollama(raw: str) -> None:
    assert resolve_provider({"LLM_PROVIDER": raw}).name == "ollama"


def test_provider_selection_is_case_and_whitespace_insensitive() -> None:
    assert resolve_provider({"LLM_PROVIDER": "  OpenCode  "}).name == "opencode"


def test_explicit_provider_argument_wins_over_the_environment() -> None:
    assert resolve_provider({"LLM_PROVIDER": "ollama"}, provider="openrouter").name == "openrouter"


def test_unknown_provider_raises_with_the_supported_names() -> None:
    with pytest.raises(RuntimeError, match="Unknown LLM_PROVIDER 'nope'"):
        resolve_provider({"LLM_PROVIDER": "nope"})
    with pytest.raises(RuntimeError, match="ollama, opencode, openrouter"):
        resolve_provider({"LLM_PROVIDER": "nope"})


def test_model_defaults_per_provider() -> None:
    assert resolve_model(PROVIDERS["ollama"], {}) == "deepseek-v4.1-flash:1017-cloud"
    assert resolve_model(PROVIDERS["opencode"], {}) == "deepseek-v4.1-flash"


def test_model_precedence_provider_var_then_generic_override() -> None:
    spec = PROVIDERS["opencode"]
    assert resolve_model(spec, {"OPENCODE_MODEL": "kimi-k3"}) == "kimi-k3"
    assert resolve_model(spec, {"OPENCODE_MODEL": "kimi-k3", "LLM_MODEL": "glm-5.3"}) == "glm-5.3"
    assert resolve_model(spec, {"OPENCODE_MODEL": "  ", "LLM_MODEL": "glm-5.3"}) == "glm-5.3"


def test_openrouter_requires_an_explicit_model() -> None:
    with pytest.raises(RuntimeError, match="OPENROUTER_MODEL"):
        resolve_model(PROVIDERS["openrouter"], {})


def test_base_url_precedence_and_blank_fallback() -> None:
    spec = PROVIDERS["opencode"]
    default = "https://opencode.ai/inference/openai/v1"
    go = "https://opencode.ai/inference/go/openai/v1"
    assert resolve_base_url(spec, {}) == default
    assert resolve_base_url(spec, {"OPENCODE_BASE_URL": go}) == go
    assert resolve_base_url(spec, {"OPENCODE_BASE_URL": "   "}) == default


def test_api_key_is_required_and_names_the_variable() -> None:
    spec = PROVIDERS["opencode"]
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        require_api_key(spec, {"LLM_PROVIDER": "opencode"})
    with pytest.raises(RuntimeError, match="OPENCODE_API_KEY"):
        require_api_key(spec, {"OPENCODE_API_KEY": "   "})


def test_api_key_is_stripped_when_present() -> None:
    assert require_api_key(PROVIDERS["opencode"], {"OPENCODE_API_KEY": "  oc_sk_test  "}) == "oc_sk_test"


def test_default_model_is_priced_per_provider() -> None:
    ollama = PROVIDERS["ollama"]
    opencode = PROVIDERS["opencode"]
    assert resolve_prices(ollama, ollama.default_model, {}) == (0.14, 0.55)
    assert resolve_prices(opencode, opencode.default_model, {}) == (0.12, 0.48)


def test_a_non_default_model_is_unpriced_until_the_operator_sets_rates() -> None:
    opencode = PROVIDERS["opencode"]
    assert resolve_prices(opencode, "claude-sonnet-4-5", {}) == (0.0, 0.0)
    assert resolve_prices(
        opencode,
        "claude-sonnet-4-5",
        {"LLM_PRICE_INPUT_PER_MTOK": "3", "LLM_PRICE_OUTPUT_PER_MTOK": "15"},
    ) == (3.0, 15.0)


def test_price_override_applies_per_side() -> None:
    opencode = PROVIDERS["opencode"]
    assert resolve_prices(opencode, "claude-sonnet-4-5", {"LLM_PRICE_INPUT_PER_MTOK": "3"}) == (3.0, 0.0)
    assert resolve_prices(opencode, opencode.default_model, {"LLM_PRICE_OUTPUT_PER_MTOK": "0"}) == (0.12, 0.0)


def test_invalid_price_raises_naming_the_variable() -> None:
    spec = PROVIDERS["ollama"]
    with pytest.raises(ValueError, match="LLM_PRICE_INPUT_PER_MTOK"):
        resolve_prices(spec, spec.default_model, {"LLM_PRICE_INPUT_PER_MTOK": "cheap"})
    with pytest.raises(ValueError, match="LLM_PRICE_OUTPUT_PER_MTOK"):
        resolve_prices(spec, spec.default_model, {"LLM_PRICE_OUTPUT_PER_MTOK": "-1"})


def test_max_output_tokens_defaults_and_override() -> None:
    assert resolve_max_output_tokens(PROVIDERS["ollama"], {}) == 262144
    assert resolve_max_output_tokens(PROVIDERS["opencode"], {}) == 262144
    assert resolve_max_output_tokens(PROVIDERS["opencode"], {"LLM_MAX_OUTPUT_TOKENS": " 65536 "}) == 65536


@pytest.mark.parametrize("raw", ["0", "-5", "many", "1.5"])
def test_invalid_max_output_tokens_raises(raw: str) -> None:
    with pytest.raises(ValueError, match="LLM_MAX_OUTPUT_TOKENS"):
        resolve_max_output_tokens(PROVIDERS["opencode"], {"LLM_MAX_OUTPUT_TOKENS": raw})


def test_cli_model_refs() -> None:
    # The shipped ollama id carries a ``-cloud`` suffix (not ``:cloud``), so it
    # reaches the CLI unchanged — the exact reference the tool has always used.
    assert cli_model_id(PROVIDERS["ollama"], "deepseek-v4.1-flash:1017-cloud") == "deepseek-v4.1-flash:1017-cloud"
    assert cli_model_id(PROVIDERS["ollama"], "some-model:cloud") == "some-model"
    assert cli_model_id(PROVIDERS["opencode"], "deepseek-v4.1-flash") == "deepseek-v4.1-flash"
    assert (
        cli_model_ref(PROVIDERS["ollama"], "deepseek-v4.1-flash:1017-cloud")
        == "ollama-cloud/deepseek-v4.1-flash:1017-cloud"
    )
    assert cli_model_ref(PROVIDERS["opencode"], "deepseek-v4.1-flash") == "opencode/deepseek-v4.1-flash"
    assert cli_model_ref(PROVIDERS["openrouter"], "vendor/model") == "openrouter/vendor/model"


def test_active_model_name_labels_provider_and_model() -> None:
    assert active_model_name({}) == "ollama/deepseek-v4.1-flash:1017-cloud"
    assert active_model_name({"LLM_PROVIDER": "opencode"}) == "opencode/deepseek-v4.1-flash"
    assert active_model_name({"LLM_PROVIDER": "opencode", "OPENCODE_MODEL": "kimi-k3"}) == "opencode/kimi-k3"
