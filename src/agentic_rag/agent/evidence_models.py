"""Bounded A5.4 contracts. Semantic judgments remain model assessments."""
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import Field, InstanceOf, model_validator

from agentic_rag.repository.models import EvidenceReference
from .models import Model

Text = Annotated[str, Field(strict=True, min_length=1, max_length=1200, pattern=r'\S')]
RequirementId = Annotated[str, Field(strict=True, pattern=r'^req_[A-Za-z0-9_]{1,32}$')]
EvidenceId = Annotated[str, Field(strict=True, pattern=r'^ev_[a-f0-9]{12}_[1-9][0-9]*$')]


class Support(StrEnum):
    pending = 'pending'
    supported = 'supported'
    partially_supported = 'partially_supported'
    unsupported = 'unsupported'
    potential_conflict = 'potential_conflict'


class EvidenceRequirement(Model):
    requirement_id: RequirementId
    description: Text
    importance: Literal['required', 'optional'] = 'required'
    question_start: int = Field(strict=True, ge=0)
    question_end: int = Field(strict=True, ge=1)


class Assessment(Model):
    requirement_id: RequirementId
    semantic_support: Support
    evidence_ids: list[EvidenceId] = Field(default_factory=list, max_length=64)
    missing_information: str = Field(default='', max_length=1200, strict=True)
    conditions: str = Field(default='', max_length=1200, strict=True)
    rationale: Text
    next_action: Literal['answer', 'search', 'find', 'read', 'follow', 'disclose_gap'] = 'answer'


class Conflict(Model):
    conflict_id: str = Field(pattern=r'^conf_[A-Za-z0-9_]{1,32}$', strict=True)
    requirement_ids: list[RequirementId] = Field(min_length=1, max_length=32)
    evidence_ids: list[EvidenceId] = Field(min_length=2, max_length=64)
    kind: Literal['direct_contradiction','different_scope','different_time','different_eligibility',
                  'default_exception','source_difference','insufficient_information']
    resolution: Literal['potential_conflict','compatible','no_established_conflict']
    left_scope: Text
    right_scope: Text
    conditions: Text
    rationale: Text


class AnswerClaim(Model):
    claim_id: str = Field(pattern=r'^claim_[A-Za-z0-9_]{1,32}$', strict=True)
    statement: Text
    kind: Literal['fact', 'inference', 'uncertainty'] = 'fact'
    requirement_ids: list[RequirementId] = Field(min_length=1, max_length=32)
    evidence_ids: list[EvidenceId] = Field(default_factory=list, max_length=64)
    semantic_support: Support


class EvidenceOutput(Model):
    requirements: list[EvidenceRequirement] = Field(default_factory=list, max_length=32)
    assessments: list[Assessment] = Field(default_factory=list, max_length=32)
    conflicts: list[Conflict] = Field(default_factory=list, max_length=16)
    claims: list[AnswerClaim] = Field(default_factory=list, max_length=64)

    @model_validator(mode='after')
    def unique_ids(self):
        for rows, field in [(self.requirements,'requirement_id'),(self.assessments,'requirement_id'),
                            (self.conflicts,'conflict_id'),(self.claims,'claim_id')]:
            ids=[getattr(r,field) for r in rows]
            if len(ids)!=len(set(ids)): raise ValueError('Duplicate structured ID')
        for row in [*self.assessments,*self.conflicts,*self.claims]:
            for field in ['evidence_ids','requirement_ids']:
                ids=getattr(row,field,[])
                if len(ids)!=len(set(ids)): raise ValueError('Duplicate link ID')
        return self


class EvidenceItem(Model):
    evidence_id: EvidenceId
    reference: InstanceOf[EvidenceReference] = Field(repr=False)
    source_kind: Literal['read_reference', 'find_context']
    source_tool_call_id: str
    observed_call_ids: tuple[str, ...]
    # Run/repository ownership is additionally held in the private ledger binding.
    run_id: str


class EvidenceError(Exception):
    def __init__(self, code):
        self.code=code
        super().__init__(code)
