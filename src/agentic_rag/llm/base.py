"""Portable synchronous LLM interface; no classification imports."""

from dataclasses import dataclass, field
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field


class TokenUsage(BaseModel):
    model_config = ConfigDict(extra='ignore')
    prompt_tokens: int | None = Field(default=None, ge=0, strict=True)
    completion_tokens: int | None = Field(default=None, ge=0, strict=True)
    total_tokens: int | None = Field(default=None, ge=0, strict=True)


@dataclass(frozen=True)
class LLMRequest:
    system_prompt: str = field(repr=False)
    user_prompt: str = field(repr=False)
    model: str
    timeout_seconds: float
    temperature: float | None = None
    max_output_tokens: int | None = None
    response_format: Literal['none', 'json_object', 'json_schema'] = 'none'
    response_schema: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class LLMResponse:
    content: str = field(repr=False)
    provider: str
    model: str
    elapsed_seconds: float
    retries: int = 0
    usage: TokenUsage | None = None


class LLMClient(Protocol):
    def complete(self, request: LLMRequest) -> LLMResponse: ...
    def close(self) -> None: ...
