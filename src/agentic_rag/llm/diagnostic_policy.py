"""Internal diagnostics policy, independent of model activation/configuration."""
from typing import Literal
from pydantic import BaseModel,ConfigDict,Field,field_validator,model_validator
from agentic_rag.debug_run import DEBUG_ROOT

class TracePolicy(BaseModel):
    """Internal bounded writer policy; never accepted in model TOML."""
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    enabled: bool = Field(default=False, strict=True)
    local_development: bool = Field(default=False, strict=True)
    capture_requests: bool = Field(default=False, strict=True)
    capture_responses: bool = Field(default=False, strict=True)
    capture_validation_errors: bool = Field(default=False, strict=True)
    output_dir: str = DEBUG_ROOT
    max_file_size_mb: int = Field(default=10, gt=0, strict=True)
    max_total_size_mb: int = Field(default=200, gt=0, strict=True)
    redact_secrets: Literal[True] = True

    @field_validator('output_dir')
    @classmethod
    def local_directory(cls, value):
        if value.replace('\\','/') != DEBUG_ROOT:
            raise ValueError('Debug directory must use the fixed invocation layout')
        return DEBUG_ROOT

    @model_validator(mode='after')
    def local_consent(self):
        if self.enabled and not self.local_development:
            raise ValueError('Debug requires explicit local_development confirmation')
        return self

