"""Explicit adapter selection; never route to an unrequested provider."""

from .adapters.openai_compatible import OpenAICompatibleClient
from .config import LLMConfig


def create_llm_client(config: LLMConfig, **kwargs):
    config.require_supported()
    return OpenAICompatibleClient(config, **kwargs)
