"""Backend-independent provider contract. No HTTP, DSL or index dependency."""
from pathlib import PureWindowsPath
import re
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator, model_validator

from agentic_rag.classification.models import SourceHash
from agentic_rag.repository.identity import DocumentId
from agentic_rag.repository.models import DocumentReference
from agentic_rag.tools.errors import SearchToolError


class Model(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True,hide_input_in_errors=True)


class SearchLimits(Model):
    default_top_k:int=Field(strict=True,ge=1,le=100)
    max_top_k:int=Field(default=100,strict=True,ge=1,le=100)
    max_query_characters:int=Field(default=2000,strict=True,ge=1,le=2000)

    @model_validator(mode='after')
    def valid_default(self):
        if self.default_top_k>self.max_top_k:raise ValueError('Default exceeds maximum')
        return self


class SearchRequest(Model):
    query:str=Field(strict=True,min_length=1,max_length=2000)
    top_k:int|None=Field(default=None,strict=True,ge=1,le=100)
    strategy:str|None=Field(default=None,strict=True,min_length=1,max_length=32)

    @field_validator('query')
    @classmethod
    def nonblank_text(cls,value):
        if not value.strip() or '\x00' in value:raise ValueError('Nonblank text required')
        return value


def validate_request(payload,limits,supported_strategies):
    if isinstance(payload,SearchRequest):payload=payload.model_dump(warnings=False)
    if isinstance(payload,dict) and 'provider' in payload:
        raise SearchToolError('UNSUPPORTED_RETRIEVAL_PROVIDER')
    try:request=SearchRequest.model_validate(payload)
    except ValidationError as exc:
        fields={e['loc'][0] for e in exc.errors() if e['loc']}
        code=('INVALID_TOP_K' if 'top_k' in fields else 'INVALID_SEARCH_QUERY' if 'query' in fields else
              'UNSUPPORTED_RETRIEVAL_STRATEGY' if 'strategy' in fields else 'INVALID_SEARCH_REQUEST')
        raise SearchToolError(code) from None
    text=request.query
    stripped=text.strip()
    pathlike=(PureWindowsPath(stripped).drive or stripped.startswith(('/','\\','../','./','..\\','.\\'))
        or re.match(r'^(source-web|source-pdf|output|configs|src|tests)[/\\]',stripped,re.I)
        or '\\' in stripped
        or re.search(r'/[^/]+\.(md|pdf|html?|json|ya?ml|toml|txt|ini|env|csv|zip)$',stripped,re.I)
        or stripped in {'.env','.env.local'})
    if not stripped or len(text)>limits.max_query_characters or '\x00' in text or pathlike:
        raise SearchToolError('INVALID_SEARCH_QUERY')
    if request.strategy is not None and request.strategy not in supported_strategies:
        raise SearchToolError('UNSUPPORTED_RETRIEVAL_STRATEGY')
    top_k=limits.default_top_k if request.top_k is None else request.top_k
    if top_k>limits.max_top_k:raise SearchToolError('INVALID_TOP_K')
    # Preserve query bytes/spacing for exact A3 compatibility. Trimming is only validation.
    return SearchRequest(query=text,top_k=top_k,strategy=request.strategy)


class RetrievalHit(Model):
    document_id:DocumentId
    rank:int=Field(strict=True,ge=1)
    score:float=Field(strict=True,allow_inf_nan=False)
    source_sha256:SourceHash|None=None
    document_reference:DocumentReference|None=None

    @model_validator(mode='after')
    def bound_identity(self):
        if self.document_reference is None or self.document_reference.published is None:
            # Preserve the legacy provider contract. Generic IDs require the
            # complete published identity, checked against the Repository later.
            from agentic_rag.classification.models import DocumentId as LegacyId
            TypeAdapter(LegacyId).validate_python(self.document_id)
        elif self.document_reference.document_id!=self.document_id:
            raise ValueError('Provider reference identity differs')
        return self


class RetrievalResult(Model):
    query:str=Field(strict=True,min_length=1)
    top_k:int=Field(strict=True,ge=1,le=100)
    total:int=Field(strict=True,ge=0)
    retrieval_method:str=Field(min_length=1,max_length=80)
    score_type:str=Field(min_length=1,max_length=80)
    effective_mode:str=Field(min_length=1,max_length=32)
    enabled_fields:list[str]=Field(default_factory=list)
    hits:list[RetrievalHit]

    @model_validator(mode='after')
    def coherent(self):
        if (len(self.hits)>self.top_k or self.total<len(self.hits)
                or len({h.document_id for h in self.hits})!=len(self.hits)
                or [h.rank for h in self.hits]!=list(range(1,len(self.hits)+1))):
            raise ValueError('Invalid hit count, identity or ranking sequence')
        return self


@runtime_checkable
class RetrievalProvider(Protocol):
    limits:SearchLimits
    supported_strategies:frozenset[str]
    def search(self,query:str,top_k:int|None=None,*,strategy:str|None=None)->RetrievalResult: ...
