"""TOML configuration shares the project's root and .env conventions."""

import ipaddress
import os
from pathlib import Path
import tomllib
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, StringConstraints, ValidationError, field_validator, model_validator

from agentic_rag import config as platform_config
from agentic_rag.config import Settings, checked_local_path, runtime_environment
from .errors import LLMError

Label = Annotated[str, StringConstraints(min_length=1, max_length=200, pattern=r'^[A-Za-z0-9_./: -]+$')]


def is_loopback(host: str) -> bool:
    if host.lower() == 'localhost':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)


class APIConfig(ConfigModel):
    provider: Label
    base_url: str = Field(repr=False)
    model: Label
    api_key: SecretStr = Field(default_factory=lambda: SecretStr(''), repr=False)
    timeout_seconds: float = Field(default=60, gt=0, le=600, allow_inf_nan=False)
    max_retries: Literal[0] = 0
    allow_unauthenticated: Literal[False] = False
    max_tokens_parameter: Literal['max_tokens', 'max_completion_tokens'] = 'max_tokens'

    @field_validator('api_key', mode='before')
    @classmethod
    def strip_empty_key(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode='after')
    def safe_endpoint(self):
        try:
            url = urlsplit(self.base_url)
            if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
                    or url.password is not None or url.query or url.fragment or url.port == 0):
                raise ValueError
            if url.scheme == 'http' and not is_loopback(url.hostname):
                raise ValueError
            if self.allow_unauthenticated and not is_loopback(url.hostname):
                raise ValueError
            if self.api_key.get_secret_value() and self.api_key.get_secret_value() in self.base_url:
                raise ValueError
        except ValueError:
            raise ValueError('Endpoint must be HTTPS or literal loopback HTTP, without URL credentials/query/fragment; unauthenticated requires loopback') from None
        return self


class GenerationConfig(ConfigModel):
    temperature: float | None = Field(default=None, ge=0, le=2, allow_inf_nan=False)
    max_output_tokens: int = Field(default=3000, ge=1, le=100000, strict=True)
    response_format: Literal['none', 'json_object', 'json_schema'] = 'none'
    max_markdown_characters: int = Field(default=100000, ge=1, le=2000000, strict=True)


class CaptureConfig(ConfigModel):
    capture_requests: bool = Field(default=False,strict=True)
    capture_responses: bool = Field(default=False,strict=True)
    capture_validation_errors: bool = Field(default=False,strict=True)

    @property
    def requested(self):return any(self.model_dump().values())


class LLMConfig(ConfigModel):
    enabled: bool = Field(default=False, strict=True)
    debug: CaptureConfig = Field(default_factory=CaptureConfig)
    _project_root: Path | None = PrivateAttr(default=None)
    mode: Literal['api'] = 'api'
    adapter: Literal['openai_compatible'] = 'openai_compatible'
    api: APIConfig | None = None
    classification: GenerationConfig = Field(default_factory=GenerationConfig)

    def require_supported(self):
        if self.mode != 'api' or self.adapter != 'openai_compatible':
            raise LLMError('ADAPTER_UNSUPPORTED')
        if self.api is None:
            raise LLMError('CONFIG_INVALID')

    def execution_key(self) -> str:
        self.require_supported()
        try:
            self.api.safe_endpoint()
        except ValueError:
            raise LLMError('CONFIG_INVALID') from None
        if not self.enabled:
            raise LLMError('DISABLED')
        if 'REPLACE' in self.api.model.upper():
            raise LLMError('MODEL_PLACEHOLDER')
        key = self.api.api_key.get_secret_value()
        if not key and not self.api.allow_unauthenticated:
            raise LLMError('KEY_MISSING')
        return key

    def metadata(self) -> dict:
        values = dict(mode=self.mode, adapter=self.adapter, provider=self.api.provider if self.api else None,
                      model=self.api.model if self.api else None)
        return self.redact(values)

    def redact(self, value):
        secret = self.api.api_key.get_secret_value() if self.api else ''
        if isinstance(value, dict):
            return {key: self.redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, str) and secret:
            return value.replace(secret, '[REDACTED]')
        return value


def load_llm_config(path: str | Path | None = None, *, settings: Settings | None = None) -> LLMConfig:
    root = settings.project_root if settings is not None else platform_config.configuration_root()
    candidate = Path(path) if path is not None else Path('configs/llm.config.toml')
    try:
        candidate = checked_local_path(root, candidate)
        data = tomllib.loads(candidate.read_text(encoding='utf-8-sig'))
        # Do not mutate os.environ and never interpolate .env values.
        environment = runtime_environment(root=root)
        if isinstance(data.get('api'),dict) and 'api_key' in data['api']:
            raise LLMError('CONFIG_INVALID')
        config = LLMConfig.model_validate(data)
        if config.api is not None:
            config.api.api_key = SecretStr(resolve_api_key(config.api, environment))
            config.api.safe_endpoint()
        config.require_supported()
        config._project_root=root
        return config
    except FileNotFoundError:
        raise LLMError('CONFIG_MISSING') from None
    except (OSError, ValueError, ValidationError):
        raise LLMError('CONFIG_INVALID') from None


def resolve_api_key(api: APIConfig, environ=None) -> str:
    """Exactly LLM_API_KEY, process environment over project .env."""
    env = os.environ if environ is None else environ
    value = env.get('LLM_API_KEY', '')
    return value.strip() if isinstance(value, str) else ''
