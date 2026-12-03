"""Strict navigation requests and bounded occurrence-preserving responses."""
from typing import Literal
from pydantic import Field,model_validator
from agentic_rag.classification.models import DocumentId,SourceHash
from agentic_rag.repository.models import Model,DocumentReference
from agentic_rag.repository.link_models import LinkOccurrence


class FollowLinksLimits(Model):
    default_max_links:int=Field(default=20,strict=True,ge=1,le=100)
    max_links_per_call:int=Field(default=100,strict=True,ge=1,le=100)
    max_response_chars:int=Field(default=20000,strict=True,ge=1,le=200000)
    max_occurrences_per_target:int=Field(default=5,strict=True,ge=1,le=20)
    max_anchor_texts_per_target:int=Field(default=5,strict=True,ge=1,le=20)

    @model_validator(mode='after')
    def default_within_limit(self):
        if self.default_max_links>self.max_links_per_call:raise ValueError('Default exceeds link limit')
        return self


class FollowLinksCursor(Model):
    document_id:DocumentId=Field(strict=True)
    registry_sha256:SourceHash
    link_scope:Literal['resolved','unresolved','all']
    target_offset:int=Field(strict=True,ge=0)


class FollowLinksRequest(Model):
    document_id:DocumentId=Field(strict=True)
    link_scope:Literal['resolved','unresolved','all']='resolved'
    max_links:int|None=Field(default=None,strict=True,ge=1,le=100)
    cursor:FollowLinksCursor|None=None


class LinkReference(Model):
    source_document_id:DocumentId
    target_document_id:DocumentId|None
    target_document_reference:DocumentReference|None
    resolution_status:str
    navigable:bool
    raw_url:str
    anchor_texts:list[str]
    total_anchor_texts:int
    anchor_texts_has_more:bool
    occurrence_count:int
    occurrences:list[LinkOccurrence]
    occurrences_has_more:bool
    association_kind:Literal['registered_link_not_evidence']='registered_link_not_evidence'


class FollowLinksResponse(Model):
    document_reference:DocumentReference
    registry_sha256:SourceHash
    link_scope:Literal['resolved','unresolved','all']
    total_source_occurrences:int
    filtered_occurrences:int
    total_navigation_targets:int
    links:list[LinkReference]
    has_more:bool
    next_cursor:FollowLinksCursor|None=None
    result_kind:Literal['document_link_navigation']='document_link_navigation'
    physical_integrity:Literal['not_checked']='not_checked'
