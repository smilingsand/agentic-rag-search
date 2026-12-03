"""Thin caller wrappers over the existing shared factory and HTTP adapter."""
from . import factory
from .chat import ChatRequest, ChatResponse
from .config import LLMConfig


class DeepSeekAdapter:
    """OpenAI-compatible chat protocol; connection settings stay application-owned."""
    def __init__(self, config: LLMConfig, **kwargs):
        self.client = factory.create_llm_client(config, **kwargs)

    def complete(self, request: ChatRequest) -> ChatResponse:
        return self.client.complete_chat(request)

    def close(self):
        self.client.close()


class MockProvider:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    def complete(self, request: ChatRequest) -> ChatResponse:
        self.requests.append(request)
        return next(self.responses)

    def close(self):
        pass
