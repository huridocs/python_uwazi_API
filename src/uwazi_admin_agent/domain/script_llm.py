"""The optional LLM provider a generated script's own calls use.

A task normally runs its ``llm_complete`` / ``llm_map`` helpers on the
application's configured provider (``LLM_PROVIDER``). The wizard may instead
name a provider, model and API key for those calls, so a script's per-entity
work is billed to that account and never to the default one.

The API key is deliberately ``exclude`` from serialization: the configuration
travels on the run manifest, which is a plain JSON document on disk and is
returned to the browser. The key itself lives in a separate, owner-only file
(see ``adapters.script_llm_key_store``) and is re-attached in memory when a
runtime is built.
"""

from __future__ import annotations

from hashlib import sha256

from pydantic import BaseModel, ConfigDict, Field

from uwazi_agent.llm_catalog import PROVIDERS, ProviderSpec

# The providers the wizard offers. Their names match ``llm_catalog.PROVIDERS``
# so building the port is the same ``build_llm`` call the application uses.
OLLAMA_CLOUD = "ollama"
OPENCODE_GO = "opencode"
SCRIPT_LLM_PROVIDERS: tuple[str, ...] = (OLLAMA_CLOUD, OPENCODE_GO)

SCRIPT_LLM_PROVIDER_LABELS: dict[str, str] = {
    OLLAMA_CLOUD: "Ollama Cloud",
    OPENCODE_GO: "OpenCode Go",
}

# The endpoint behind each offered provider. Ollama Cloud serves the
# OpenAI-compatible API the Ollama adapter speaks; OpenCode's "Go" plan is the
# subscription gateway (the same API as pay-as-you-go, different base URL).
SCRIPT_LLM_BASE_URLS: dict[str, str] = {
    OLLAMA_CLOUD: "https://ollama.com/v1",
    OPENCODE_GO: "https://opencode.ai/inference/go/openai/v1",
}


class ScriptLlmConfig(BaseModel):
    """Provider + model for the generated script's LLM calls.

    ``api_key`` is in-memory only: it is excluded from every dump, so saving
    the run manifest never writes it. ``is_configured`` decides whether the
    custom runtime is used at all; an empty model means "use the default".
    """

    model_config = ConfigDict(frozen=True)

    provider: str = Field(default=OLLAMA_CLOUD, description="Provider key (ollama / opencode).")
    model: str = Field(default="", description="Model id at that provider.")
    base_url: str = Field(default="", description="Override the provider's endpoint; blank = its default.")
    api_key: str = Field(default="", exclude=True, repr=False, description="API key, kept out of serialization.")

    def is_configured(self) -> bool:
        """Whether the operator asked for a custom provider (a model was named) (pure)."""
        return bool(self.model.strip())

    def resolved_base_url(self) -> str:
        """The endpoint to call: the explicit override, else the provider's default (pure)."""
        explicit = self.base_url.strip()
        if explicit:
            return explicit
        return SCRIPT_LLM_BASE_URLS.get(self.provider, "")

    def provider_spec(self) -> ProviderSpec:
        """The shared catalog entry for this provider (raises on an unknown one)."""
        try:
            return PROVIDERS[self.provider]
        except KeyError as exc:
            raise ValueError(f"Unknown script LLM provider {self.provider!r}") from exc

    def label(self) -> str:
        """``<provider label>/<model>`` for display (pure)."""
        name = SCRIPT_LLM_PROVIDER_LABELS.get(self.provider, self.provider)
        return f"{name}/{self.model}" if self.model else name

    def with_api_key(self, api_key: str) -> ScriptLlmConfig:
        """A copy carrying ``api_key`` in memory (never serialized) (pure)."""
        return self.model_copy(update={"api_key": api_key.strip()})


def script_llm_env(config: ScriptLlmConfig, api_key: str | None = None) -> dict[str, str]:
    """The environment mapping ``build_llm`` resolves this provider from (pure).

    Only this provider's variables are present: the default provider's model
    and key can never leak into a custom call through ``os.environ``.
    """
    spec = config.provider_spec()
    key = config.api_key if api_key is None else api_key
    return {
        spec.api_key_env: key.strip(),
        spec.model_env: config.model.strip(),
        spec.base_url_env: config.resolved_base_url(),
    }


def script_llm_key_filename(config: ScriptLlmConfig) -> str:
    """The owner-only key file's name for one provider/model pair (pure).

    The model id never appears verbatim (it may hold path separators); a short
    digest keeps two models of the same provider in different files.
    """
    digest = sha256(f"{config.provider}\0{config.model.strip()}".encode()).hexdigest()[:16]
    return f"{config.provider}-{digest}.key"


__all__ = [
    "OLLAMA_CLOUD",
    "OPENCODE_GO",
    "SCRIPT_LLM_BASE_URLS",
    "SCRIPT_LLM_PROVIDERS",
    "SCRIPT_LLM_PROVIDER_LABELS",
    "ScriptLlmConfig",
    "script_llm_env",
    "script_llm_key_filename",
]
