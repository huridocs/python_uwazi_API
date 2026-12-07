from abc import ABC, abstractmethod

from pydantic_ai.models import Model


class LlmPort(ABC):
    """Provider-agnostic LLM port.

    Implementations (Ollama, OpenCode, OpenRouter, ...) create a pydantic-ai
    Model. ``uwazi_agent.adapters.llm.factory.build_llm`` picks the one named by
    ``LLM_PROVIDER``. The use case is responsible for building the Agent and
    running it.
    """

    @abstractmethod
    def get_model(self) -> Model:
        """Return the pydantic-ai Model to use in the Agent."""
        pass
