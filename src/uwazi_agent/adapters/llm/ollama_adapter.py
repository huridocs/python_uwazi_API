from pydantic_ai.models import Model
from pydantic_ai.models.ollama import OllamaModel
from pydantic_ai.providers.ollama import OllamaProvider

from uwazi_agent.ports.llm_port import LlmPort


class OllamaAdapter(LlmPort):
    """Ollama's hosted OpenAI-compatible API (``https://ollama.com/v1``).

    The values are injected by
    :func:`uwazi_agent.adapters.llm.factory.build_llm` from ``LLM_PROVIDER``
    and the per-provider environment variables; the adapter itself never reads
    the environment, so it stays usable in isolated tests.
    """

    def __init__(self, model: str, base_url: str, api_key: str) -> None:
        self.model_name = model
        self.base_url = base_url
        self.api_key = api_key

    def get_model(self) -> Model:
        provider = OllamaProvider(base_url=self.base_url, api_key=self.api_key)
        return OllamaModel(self.model_name, provider=provider)
