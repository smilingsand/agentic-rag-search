"""Serializable chat protocol. Tool arguments are data, never executable code."""
import json
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .base import TokenUsage


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)


class ChatTokenUsage(TokenUsage):
    prompt_cache_hit_tokens: int | None = Field(default=None, ge=0, strict=True)
    prompt_cache_miss_tokens: int | None = Field(default=None, ge=0, strict=True)


class ToolCall(Model):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: str = Field(repr=False)
    parsed_arguments: dict | None = Field(default=None, repr=False)
    arguments_error: Literal['INVALID_JSON', 'NOT_OBJECT', 'SCHEMA_INVALID', 'UNKNOWN_TOOL'] | None = None


class Message(Model):
    role: Literal['system', 'user', 'assistant', 'tool']
    content: str | None = Field(default=None, repr=False)
    tool_calls: list[ToolCall] = Field(default_factory=list, repr=False)
    tool_call_id: str | None = None

    @model_validator(mode='after')
    def shape(self):
        if self.role == 'tool':
            if not self.tool_call_id or self.content is None or self.tool_calls:
                raise ValueError('Invalid tool message')
        elif self.tool_call_id is not None:
            raise ValueError('Tool ID requires tool role')
        if self.tool_calls and self.role != 'assistant':
            raise ValueError('Calls require assistant role')
        if self.content is None and not (self.role == 'assistant' and self.tool_calls):
            raise ValueError('Message needs content or assistant calls')
        return self

    def wire(self):
        value = dict(role=self.role, content=self.content)
        if self.tool_call_id:
            value['tool_call_id'] = self.tool_call_id
        if self.tool_calls:
            value['tool_calls'] = [dict(id=c.id, type='function',
                function=dict(name=c.name, arguments=c.arguments)) for c in self.tool_calls]
        return value


class FunctionTool(Model):
    name: str = Field(min_length=1, max_length=64, pattern=r'^[A-Za-z_][A-Za-z0-9_-]*$')
    description: str
    parameters: dict

    @model_validator(mode='after')
    def schema(self):
        from jsonschema import Draft202012Validator
        Draft202012Validator.check_schema(self.parameters)
        # Function arguments must be objects, not an arbitrary JSON scalar.
        if self.parameters.get('type') != 'object':
            raise ValueError('Function parameters require object schema')
        return self

    def wire(self):
        return dict(type='function', function=self.model_dump())


class ChatRequest(Model):
    messages: list[Message] = Field(min_length=1, repr=False)
    tools: list[FunctionTool] = Field(default_factory=list)
    tool_choice: Literal['auto', 'none', 'required'] | None = None
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_output_tokens: int | None = Field(default=None, strict=True, ge=1, le=100000)
    timeout_seconds: float | None = Field(default=None, gt=0, le=600, allow_inf_nan=False)
    response_format: Literal['json_object'] | None = None

    @model_validator(mode='after')
    def tool_names(self):
        if len({t.name for t in self.tools}) != len(self.tools):
            raise ValueError('Duplicate tool name')
        if self.tool_choice in {'auto', 'required'} and not self.tools:
            raise ValueError('Tool choice requires tools')
        return self


class ChatResponse(Model):
    content: str | None = Field(default=None, repr=False)
    tool_calls: list[ToolCall] = Field(default_factory=list, repr=False)
    finish_reason: str
    provider: str
    model: str
    response_model: str | None = None
    request_id: str | None = None
    usage: ChatTokenUsage | None = None
    elapsed_seconds: float
    retries: int = 0
    estimated_cost_usd: float | None = None


class LLMProvider(Protocol):
    def complete(self, request: ChatRequest) -> ChatResponse: ...
    def close(self) -> None: ...


def parse_arguments(raw: str):
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError
            result[k] = v
        return result
    try:
        value = json.loads(raw, object_pairs_hook=unique,
                           parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, TypeError, RecursionError):
        return None, 'INVALID_JSON'
    return (value, None) if isinstance(value, dict) else (None, 'NOT_OBJECT')
