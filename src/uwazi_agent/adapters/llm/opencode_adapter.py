from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from uwazi_agent.ports.llm_port import LlmPort


class OpenCodeAdapter(LlmPort):
    """OpenCode Console's OpenAI-compatible gateway.

    Base URL ``https://opencode.ai/inference/openai/v1`` (pay-as-you-go) or
    ``https://opencode.ai/inference/go/openai/v1`` (a Go subscription); the
    key is a Console API key (``oc_sk_...``) and ``model`` is an OpenCode model
    id such as ``deepseek-v4.1-flash``.

    Every paid/Go text model is served through this API; Console translates the
    request to the model's native protocol. Free-tier models are NOT usable
    here — Console answers HTTP 403 for them outside the ``opencode`` CLI.
    """

    def __init__(self, model: str, base_url: str, api_key: str) -> None:
        self.model_name = model
        self.base_url = base_url
        self.api_key = api_key

    def get_model(self) -> Model:
        provider = OpenAIProvider(base_url=self.base_url, api_key=self.api_key)
        return OpenAIChatModel(self.model_name, provider=provider)
