"""Application-owned Agent limits and serializable run/trace contracts."""
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator
import yaml

from agentic_rag import config as platform_config
from agentic_rag.config import checked_local_path
from agentic_rag.llm.chat import ChatTokenUsage
from agentic_rag.tools.document_models import DocumentToolLimits


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)


class RetrievalStrategySettings(Model):
    enabled: bool = Field(default=False, strict=True)
    query_guidance_enabled: bool = Field(default=True, strict=True)
    repeated_query_detection: bool = Field(default=True, strict=True)
    repeated_read_detection: bool = Field(default=True, strict=True)
    per_run_tool_result_reuse: bool = Field(default=True, strict=True)
    compact_search_presentation: bool = Field(default=True, strict=True)
    record_search_queries: bool = Field(default=False, strict=True)
    max_cached_results: int = Field(default=16, strict=True, ge=0, le=1000)
    max_cached_result_chars: int = Field(default=120000, strict=True, ge=0, le=2000000)


class EvidenceSettings(Model):
    enabled: bool = Field(default=False, strict=True)
    # None preserves the pre-A5.4 Agent max_output_tokens for old configurations.
    research_max_output_tokens: int | None = Field(default=None, strict=True, ge=1, le=100000)
    finalization_max_output_tokens: int = Field(default=4096, strict=True, ge=1, le=100000)
    max_requirements: int = Field(default=8, strict=True, ge=1, le=32)
    max_items: int = Field(default=64, strict=True, ge=1, le=256)
    max_excerpt_chars: int = Field(default=12000, strict=True, ge=1, le=100000)
    max_total_excerpt_chars: int = Field(default=64000, strict=True, ge=1, le=2000000)
    max_claims: int = Field(default=16, strict=True, ge=1, le=64)
    max_structured_chars: int = Field(default=24000, strict=True, ge=256, le=100000)


class BudgetAllowance(Model):
    max_llm_rounds: int = Field(strict=True, ge=1, le=100)
    max_llm_attempts: int = Field(strict=True, ge=1, le=1000)
    max_tool_calls: int = Field(strict=True, ge=0, le=1000)
    max_total_tokens: int = Field(strict=True, ge=1)
    max_run_total_tokens: int = Field(strict=True, ge=1)


class BudgetPackagesSettings(Model):
    enabled: bool = Field(default=False, strict=True)
    answer_reserve_tokens: int = Field(default=0, strict=True, ge=0)
    closing_completion_tokens: int = Field(default=512, strict=True, ge=1)
    min_remaining_seconds: float = Field(default=30, ge=0, allow_inf_nan=False)
    packages: tuple[BudgetAllowance, ...] = ()


class AgentDocumentLimits(DocumentToolLimits):
    # Configuration may tighten the established server-side safety bounds.
    max_lines_per_call: int = Field(default=100, strict=True, ge=1, le=100)
    max_chars_per_call: int = Field(default=12000, strict=True, ge=1, le=12000)
    max_headings_per_call: int = Field(default=50, strict=True, ge=1, le=50)
    max_matches_per_call: int = Field(default=20, strict=True, ge=1, le=20)
    default_context_lines: int = Field(default=3, strict=True, ge=0, le=10)
    max_context_lines: int = Field(default=10, strict=True, ge=0, le=10)
    max_query_characters: int = Field(default=500, strict=True, ge=1, le=500)


class AgentSettings(Model):
    budget_packages: BudgetPackagesSettings = Field(default_factory=BudgetPackagesSettings)
    document_limits: AgentDocumentLimits = Field(default_factory=AgentDocumentLimits)
    research_priority_guidance: bool = Field(default=False, strict=True)
    max_llm_rounds: int = Field(default=10, strict=True, ge=1, le=100)
    max_tool_calls: int = Field(default=16, strict=True, ge=0, le=1000)
    max_llm_attempts: int = Field(default=12, strict=True, ge=1, le=1000)
    allow_finalization: bool = Field(default=False, strict=True)
    max_finalization_requests: int = Field(default=1, strict=True, ge=0, le=1)
    max_lite_repair_attempts: int = Field(default=0, strict=True, ge=0, le=1)
    max_wall_time_seconds: float = Field(default=120, gt=0, le=3600, allow_inf_nan=False)
    max_tool_result_chars: int = Field(default=12000, strict=True, ge=1024, le=100000)
    max_answer_chars: int = Field(default=8000, strict=True, ge=1, le=100000)
    max_question_chars: int = Field(default=4000, strict=True, ge=1, le=100000)
    max_context_chars: int = Field(default=120000, strict=True, ge=1024, le=2000000)
    max_output_tokens: int = Field(default=1024, strict=True, ge=1, le=100000)
    presentation_max_output_tokens: int = Field(default=2048, strict=True, ge=1, le=100000)
    presentation_max_input_chars: int = Field(default=64000, strict=True, ge=1, le=2000000)
    presentation_timeout_seconds: float = Field(default=30, gt=0, le=600, allow_inf_nan=False)
    # Historical name: cumulative Research usage, including its closing call.
    max_total_tokens: int | None = Field(default=None, strict=True, ge=1)
    # Cumulative Research + Presentation usage for one run.
    max_run_total_tokens: int | None = Field(default=None, strict=True, ge=1)
    max_identical_tool_calls: int = Field(default=2, strict=True, ge=1, le=100)
    trace_enabled: bool = Field(default=True, strict=True)
    retrieval_strategy: RetrievalStrategySettings = Field(default_factory=RetrievalStrategySettings)
    evidence: EvidenceSettings = Field(default_factory=EvidenceSettings)

    @model_validator(mode="after")
    def check_run_budget(self):
        if (self.max_total_tokens is not None and self.max_run_total_tokens is not None
                and self.max_total_tokens > self.max_run_total_tokens):
            raise ValueError("Research budget exceeds overall run budget")
        policy = self.budget_packages
        if policy.enabled:
            if self.max_total_tokens is None or self.max_run_total_tokens is None or not policy.packages:
                raise ValueError("Enabled budget packages require finite token caps and at least one package")
            names = BudgetAllowance.model_fields
            previous = {name: getattr(self, name) for name in names}
            for allowance in (previous, *(p.model_dump() for p in policy.packages)):
                if allowance['max_llm_attempts'] < allowance['max_llm_rounds']:
                    raise ValueError("Budget attempts must cover rounds")
                if allowance['max_run_total_tokens'] < allowance['max_total_tokens'] + policy.answer_reserve_tokens:
                    raise ValueError("Run budget must cover Research plus answer reserve")
            for package in policy.packages:
                current = package.model_dump()
                if any(current[k] <= previous[k] for k in names):
                    raise ValueError("Each package allowance must strictly increase every resource")
                previous = current
        return self


class AgentConfig(Model):
    version: Literal['a5.2-v1'] = 'a5.2-v1'
    agent: AgentSettings = Field(default_factory=AgentSettings)


def load_agent_settings(path='configs/agent.yaml', *, settings=None):
    root = settings.project_root if settings is not None else platform_config.configuration_root()
    candidate = Path(path)
    candidate=checked_local_path(root,candidate)
    try:
        data=yaml.safe_load(candidate.read_text(encoding='utf-8-sig'))
        values=data.get('agent',{}) if isinstance(data,dict) else {}
        if not isinstance(values,dict) or set(values)&{'trace_enabled','live_execution_enabled','retrieval_strategy'}:
            raise ValueError('Policy fields are not configurable in the platform profile')
        evidence=values.get('evidence',{})
        if not isinstance(evidence,dict) or set(evidence)&{'enabled','evidence_output_mode'}:
            raise ValueError('Evidence policy is application-owned')
        return AgentConfig.model_validate(data).agent
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f'AGENT_CONFIG_INVALID: {exc}') from None


class ToolResult(Model):
    _read_delivery: dict | None = PrivateAttr(default=None)
    _delivery_unredacted: bool = PrivateAttr(default=False)
    call_id: str
    name: str
    status: Literal['success', 'error', 'rejected']
    executed: bool = False
    validation_status: str
    payload_json: str = Field(repr=False)
    elapsed_seconds: float = 0
    error_code: str | None = None
    summary: dict = Field(default_factory=dict)
    original_payload_chars: int | None = None
    output_limited: bool = False
    reused: bool = False
    reused_from_call_id: str | None = None
    presentation_chars_saved: int = 0

    def trace_summary(self):
        return self.model_dump(exclude={'payload_json'})


class AgentRunResult(Model):
    run_id: str
    status: Literal['completed', 'completed_with_tool_errors', 'failed', 'budget_exhausted']
    answer: str | None = Field(default=None, repr=False)
    answer_verified: Literal[False] = False
    stop_reason: str
    executed_tool_calls: int = 0
    requested_tool_calls: int = 0
    llm_rounds: int = 0
    llm_attempts: int = 0
    research_llm_rounds: int = 0
    finalization_requests: int = 0
    finalized_from: str | None = None
    token_usage: ChatTokenUsage = Field(default_factory=ChatTokenUsage)
    usage_complete: bool = True
    known_total_tokens: int = 0
    estimated_cost_usd: None = None
    elapsed_seconds: float
    trace_id: str
    trace_path: str | None = None
    errors: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    trace: list[dict] = Field(default_factory=list)
    retrieval_statistics: dict = Field(default_factory=dict)
    evidence_report: dict = Field(default_factory=dict)
    answer_validation_status: Literal['not_assessed','reference_validated','semantically_assessed',
        'partially_supported','unsupported','invalid'] = 'not_assessed'
