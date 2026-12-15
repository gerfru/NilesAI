"""Real Ollama agent with isolated, empty stores for local evaluations."""

from unittest.mock import AsyncMock

from niles.agent.core import NilesAgent
from niles.config import Settings


def make_eval_agent(url: str) -> NilesAgent:
    settings = Settings(
        _env_file=None,
        EVOLUTION_POSTGRES_PASSWORD="eval",  # pragma: allowlist secret
        EVOLUTION_API_KEY="eval",  # pragma: allowlist secret
        niles_api_key="eval",  # pragma: allowlist secret
        credential_encryption_optional=True,
        llm_base_url=url,
        vikunja_api_url="http://vikunja:3456/api/v1",
    )
    memory = AsyncMock()
    memory.list_all.return_value = []
    history = AsyncMock()
    history.get_recent.return_value = []
    return NilesAgent(config=settings, contacts=AsyncMock(), whatsapp=AsyncMock(), memory=memory, history=history)
