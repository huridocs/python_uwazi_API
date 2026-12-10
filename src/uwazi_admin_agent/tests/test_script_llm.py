"""Pure tests for the custom script-LLM configuration (no I/O, no network)."""

from __future__ import annotations

from uwazi_admin_agent.domain.script_llm import (
    OLLAMA_CLOUD,
    OPENCODE_GO,
    ScriptLlmConfig,
    script_llm_env,
    script_llm_key_filename,
)


def test_config_is_configured_only_when_a_model_is_named() -> None:
    assert ScriptLlmConfig().is_configured() is False
    assert ScriptLlmConfig(model="   ").is_configured() is False
    assert ScriptLlmConfig(model="deepseek-v4.1-flash").is_configured() is True


def test_api_key_is_never_serialized() -> None:
    config = ScriptLlmConfig(provider=OPENCODE_GO, model="m", api_key="oc_sk_secret")

    dumped = config.model_dump()
    assert "api_key" not in dumped
    assert "oc_sk_secret" not in config.model_dump_json()


def test_ollama_cloud_env_names_only_its_own_variables() -> None:
    config = ScriptLlmConfig(provider=OLLAMA_CLOUD, model="gpt-oss:120b-cloud", api_key="k")

    assert script_llm_env(config) == {
        "OLLAMA_API_KEY": "k",
        "OLLAMA_MODEL": "gpt-oss:120b-cloud",
        "OLLAMA_BASE_URL": "https://ollama.com/v1",
    }


def test_opencode_go_env_uses_the_go_gateway() -> None:
    config = ScriptLlmConfig(provider=OPENCODE_GO, model="deepseek-v4.1-flash")

    env = script_llm_env(config, "oc_sk_key")
    assert env["OPENCODE_API_KEY"] == "oc_sk_key"
    assert env["OPENCODE_MODEL"] == "deepseek-v4.1-flash"
    assert env["OPENCODE_BASE_URL"] == "https://opencode.ai/inference/go/openai/v1"
    assert "OLLAMA_API_KEY" not in env


def test_explicit_base_url_wins_over_the_provider_default() -> None:
    config = ScriptLlmConfig(provider=OLLAMA_CLOUD, model="m", base_url="http://proxy.test/v1")

    assert config.resolved_base_url() == "http://proxy.test/v1"


def test_key_filename_is_stable_and_hides_the_model_id() -> None:
    first = ScriptLlmConfig(provider=OPENCODE_GO, model="vendor/model:free")
    same = ScriptLlmConfig(provider=OPENCODE_GO, model="vendor/model:free")
    other = ScriptLlmConfig(provider=OPENCODE_GO, model="vendor/other")

    assert script_llm_key_filename(first) == script_llm_key_filename(same)
    assert script_llm_key_filename(first) != script_llm_key_filename(other)
    assert "/" not in script_llm_key_filename(first)
    assert "vendor" not in script_llm_key_filename(first)
