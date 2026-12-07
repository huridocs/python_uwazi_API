from pathlib import Path

from uwazi_agent.llm_catalog import DEFAULT_PROVIDER, PROVIDERS

# The model/provider defaults live in ``llm_catalog`` (see ``LLM_PROVIDER``
# there). ``MODEL`` stays the OLLAMA default for backwards compatibility; the
# active model is ``llm_catalog.active_model_name(os.environ)``.
MODEL = PROVIDERS[DEFAULT_PROVIDER].default_model
ENTITIES_LIMIT_FOR_LLM_MODEL = 5
PYTHON_SCRIPT_OUTPUT_CHARACTERS_LIMIT = 2500
REQUEST_LIMIT = 20
OLLAMA_BASE_URL = PROVIDERS["ollama"].default_base_url

UWAZI_REPOSITORY_PATH = Path("/home/app/uwazi")

PUBLISH_CHUNK_SIZE = 50
PUBLISH_RETRY_ON_429 = True
