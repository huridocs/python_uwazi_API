"""Provider catalog and environment resolution for the agent's LLM backend.

The agents talk to their model through
:class:`~uwazi_agent.ports.llm_port.LlmPort`. Which provider backs that port is
an operator choice, selected with ``LLM_PROVIDER`` in the environment (``.env``
or the container environment): ``ollama`` is the default, ``opencode`` switches
to the OpenCode Console gateway, and ``openrouter`` talks to OpenRouter
directly.

Every function here is pure: it reads the mapping it is given (the edge passes
``os.environ``) and returns resolved values. That keeps the selection rules
unit-testable without touching the process environment.

Precedence, per setting:

- provider: explicit argument > ``LLM_PROVIDER`` > ``ollama``
- model: ``LLM_MODEL`` > the provider's own ``*_MODEL`` variable > catalog default
- base URL: the provider's own ``*_BASE_URL`` variable > catalog default
- prices: ``LLM_PRICE_*`` > the catalog price of the provider's DEFAULT model
  (a different model stays unpriced unless the operator supplies rates)
- output budget: ``LLM_MAX_OUTPUT_TOKENS`` > catalog default
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

DEFAULT_PROVIDER = "ollama"


@dataclass(frozen=True)
class ProviderSpec:
    """One selectable LLM provider and the defaults it ships with."""

    name: str
    default_model: str
    default_base_url: str
    api_key_env: str
    model_env: str
    base_url_env: str
    default_input_per_mtok: float
    default_output_per_mtok: float
    default_max_output_tokens: int
    cli_namespace: str


# ``opencode`` model ids/prices come from the public catalog at
# https://opencode.ai/inference/v1/models (deepseek-v4.1-flash:
# $0.12 / $0.48 per 1M tokens).
#
# ``openrouter`` has no default model: the caller must name one (OpenRouter's
# ids are vendor-qualified and change often), and it has no catalog price, so
# the dollar cap stays unconfigured until the operator sets ``LLM_PRICE_*``.
PROVIDERS: dict[str, ProviderSpec] = {
    "ollama": ProviderSpec(
        name="ollama",
        default_model="deepseek-v4.1-flash:1017-cloud",
        default_base_url="https://ollama.com/v1",
        api_key_env="OLLAMA_API_KEY",
        model_env="OLLAMA_MODEL",
        base_url_env="OLLAMA_BASE_URL",
        default_input_per_mtok=0.14,
        default_output_per_mtok=0.55,
        default_max_output_tokens=262144,
        cli_namespace="ollama-cloud",
    ),
    "opencode": ProviderSpec(
        name="opencode",
        default_model="deepseek-v4.1-flash",
        default_base_url="https://opencode.ai/inference/openai/v1",
        api_key_env="OPENCODE_API_KEY",
        model_env="OPENCODE_MODEL",
        base_url_env="OPENCODE_BASE_URL",
        default_input_per_mtok=0.12,
        default_output_per_mtok=0.48,
        default_max_output_tokens=262144,
        cli_namespace="opencode",
    ),
    "openrouter": ProviderSpec(
        name="openrouter",
        default_model="",
        default_base_url="https://openrouter.ai/api/v1",
        api_key_env="OPENROUTER_API_KEY",
        model_env="OPENROUTER_MODEL",
        base_url_env="OPENROUTER_BASE_URL",
        default_input_per_mtok=0.0,
        default_output_per_mtok=0.0,
        default_max_output_tokens=262144,
        cli_namespace="openrouter",
    ),
}

PROVIDER_NAMES: tuple[str, ...] = tuple(sorted(PROVIDERS))


def _clean(value: object) -> str:
    """An env value as a stripped string (blank for anything unset/blank)."""
    return value.strip() if isinstance(value, str) else ""


def _first(*values: object) -> str:
    """The first non-blank value, or ``""`` when all of them are blank."""
    for value in values:
        cleaned = _clean(value)
        if cleaned:
            return cleaned
    return ""


def resolve_provider(env: Mapping[str, str], provider: str | None = None) -> ProviderSpec:
    """The provider to use: argument > ``LLM_PROVIDER`` > ``ollama``.

    An unknown name raises instead of silently falling back to ollama: a typo
    must not quietly move the operator's data to another backend.
    """
    raw = _first(provider, env.get("LLM_PROVIDER"), DEFAULT_PROVIDER)
    spec = PROVIDERS.get(raw.lower())
    if spec is None:
        supported = ", ".join(PROVIDER_NAMES)
        raise RuntimeError(f"Unknown LLM_PROVIDER {raw!r}. Supported providers: {supported}.")
    return spec


def resolve_model(spec: ProviderSpec, env: Mapping[str, str]) -> str:
    """The model id for ``spec`` (``LLM_MODEL`` first, then the provider's var)."""
    model = _first(env.get("LLM_MODEL"), env.get(spec.model_env), spec.default_model)
    if not model:
        raise RuntimeError(
            f"LLM_PROVIDER={spec.name} needs a model: set LLM_MODEL or {spec.model_env}."
        )
    return model


def resolve_base_url(spec: ProviderSpec, env: Mapping[str, str]) -> str:
    """The provider's API base URL (its own var first, then the catalog default)."""
    return _first(env.get(spec.base_url_env), spec.default_base_url)


def require_api_key(spec: ProviderSpec, env: Mapping[str, str]) -> str:
    """The provider's API key, raising with the exact variable name when missing."""
    key = _first(env.get(spec.api_key_env))
    if not key:
        raise RuntimeError(
            f"{spec.api_key_env} must be set when LLM_PROVIDER={spec.name}."
        )
    return key


def _rate(env_name: str, raw: object, default: float) -> float:
    """One side of the price, from the environment or the model's default."""
    text = _clean(raw)
    if not text:
        return default
    try:
        value = float(text)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a number, got {text!r}") from exc
    if value < 0:
        raise ValueError(f"{env_name} must be >= 0, got {text!r}")
    return value


def resolve_prices(spec: ProviderSpec, model: str, env: Mapping[str, str]) -> tuple[float, float]:
    """``(input, output)`` cost per 1M tokens for the active model.

    Only the provider's DEFAULT model carries a catalog price. Any other model
    returns ``(0.0, 0.0)`` — "pricing unconfigured" — unless the operator sets
    ``LLM_PRICE_*``: a dollar cap computed from another model's rate is worse
    than no cap at all.
    """
    priced_model = bool(spec.default_model) and model == spec.default_model
    default_in = spec.default_input_per_mtok if priced_model else 0.0
    default_out = spec.default_output_per_mtok if priced_model else 0.0
    return (
        _rate("LLM_PRICE_INPUT_PER_MTOK", env.get("LLM_PRICE_INPUT_PER_MTOK"), default_in),
        _rate("LLM_PRICE_OUTPUT_PER_MTOK", env.get("LLM_PRICE_OUTPUT_PER_MTOK"), default_out),
    )


def resolve_max_output_tokens(spec: ProviderSpec, env: Mapping[str, str]) -> int:
    """Per-call output-token ceiling (``LLM_MAX_OUTPUT_TOKENS`` overrides)."""
    raw = _first(env.get("LLM_MAX_OUTPUT_TOKENS"))
    if not raw:
        return spec.default_max_output_tokens
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"LLM_MAX_OUTPUT_TOKENS must be a positive integer, got {raw!r}") from exc
    if value < 1:
        raise ValueError(f"LLM_MAX_OUTPUT_TOKENS must be a positive integer, got {raw!r}")
    return value


def cli_model_id(spec: ProviderSpec, model: str) -> str:
    """The model id as the ``opencode`` CLI expects it.

    Ollama's hosted ids can carry an API-side ``:cloud`` tag that the CLI does
    not take; the shipped ``-cloud`` suffix is part of the id and stays.
    """
    if spec.name == "ollama":
        return model.replace(":cloud", "")
    return model


def cli_model_ref(spec: ProviderSpec, model: str) -> str:
    """A provider-qualified model reference for ``opencode run -m``."""
    return f"{spec.cli_namespace}/{cli_model_id(spec, model)}"


def active_model_name(env: Mapping[str, str]) -> str:
    """``<provider>/<model>``, the label the operator sees in the UI."""
    spec = resolve_provider(env)
    return f"{spec.name}/{resolve_model(spec, env)}"


__all__ = [
    "DEFAULT_PROVIDER",
    "PROVIDERS",
    "PROVIDER_NAMES",
    "ProviderSpec",
    "active_model_name",
    "cli_model_id",
    "cli_model_ref",
    "require_api_key",
    "resolve_base_url",
    "resolve_max_output_tokens",
    "resolve_model",
    "resolve_prices",
    "resolve_provider",
]
