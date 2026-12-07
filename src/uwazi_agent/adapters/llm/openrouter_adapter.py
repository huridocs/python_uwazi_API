from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from uwazi_agent.ports.llm_port import LlmPort


class OpenRouterAdapter(LlmPort):
    """OpenRouter's OpenAI-compatible API (``https://openrouter.ai/api/v1``).

    Works like
    :class:`~uwazi_agent.adapters.llm.opencode_adapter.OpenCodeAdapter`: the
    factory resolves the model/base URL/key from the environment and passes
    them in, so the adapter never reads it.
    """

    def __init__(self, model: str, base_url: str, api_key: str) -> None:
        self.model_name = model
        self.base_url = base_url
        self.api_key = api_key

    def get_model(self) -> Model:
        provider = OpenAIProvider(base_url=self.base_url, api_key=self.api_key)
        return OpenAIChatModel(self.model_name, provider=provider)
