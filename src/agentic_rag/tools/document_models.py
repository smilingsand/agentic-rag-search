"""Strict Read/Find schemas and a single trusted output policy."""
from typing import Literal
from pydantic import Field,InstanceOf,field_validator,model_validator,model_serializer

from agentic_rag.classification.models import SourceHash
from agentic_rag.repository.identity import DocumentId
from agentic_rag.repository.models import Model,DocumentReference,EvidenceReference


class DocumentToolLimits(Model):
    max_lines_per_call:int=Field(default=100,strict=True,ge=1,le=1000)
    max_chars_per_call:int=Field(default=12000,strict=True,ge=1,le=100000)
    max_headings_per_call:int=Field(default=50,strict=True,ge=1,le=500)
    max_matches_per_call:int=Field(default=20,strict=True,ge=1,le=100)
    default_context_lines:int=Field(default=3,strict=True,ge=0,le=50)
    max_context_lines:int=Field(default=10,strict=True,ge=0,le=50)
    max_query_characters:int=Field(default=500,strict=True,ge=1,le=2000)

    @model_validator(mode='after')
    def context_default(self):
        if self.default_context_lines>self.max_context_lines:raise ValueError('Context default exceeds maximum')
        return self


class ReadRequest(Model):
    document_id:DocumentId=Field(strict=True)
    mode:Literal['overview','lines','full','section']='lines'
    start_line:int|None=Field(default=None,strict=True,ge=1)
    stop_line:int|None=Field(default=None,strict=True,ge=1)
    max_lines:int|None=Field(default=None,strict=True,ge=1)
    heading_offset:int|None=Field(default=None,strict=True,ge=0)
    max_headings:int|None=Field(default=None,strict=True,ge=1)
    heading_query:str|None=Field(default=None,strict=True,min_length=1,max_length=200,pattern=r"\S")
    section_id:str|None=Field(default=None,strict=True,min_length=1,max_length=100)
    expected_sha256:SourceHash|None=None
    expected_reference:DocumentReference|None=None

    @model_serializer(mode='wrap')
    def serialize_request(self, handler):
        data=handler(self)
        if self.heading_query is None:data.pop('heading_query',None)
        return data

    @model_validator(mode='after')
    def mode_arguments(self):
        if self.mode!='lines' and any(v is not None for v in (self.start_line,self.stop_line,self.max_lines)):
            raise ValueError('Line parameters require lines mode')
        if self.mode!='overview' and any(v is not None for v in (self.heading_offset,self.max_headings,self.heading_query)):
            raise ValueError('Heading parameters require overview mode')
        if (self.mode=='section')!=(self.section_id is not None):raise ValueError('Section ID only for section mode')
        if self.stop_line is not None and self.stop_line<(self.start_line or 1):raise ValueError('Reversed interval')
        return self


class SectionReference(Model):
    section_id:str
    artifact_sha256:SourceHash
    start_line:int=Field(strict=True,ge=1)
    end_line:int=Field(strict=True,ge=1)
    level:int=Field(strict=True,ge=1,le=6)
    title:str


class ReadResponse(Model):
    document_reference:DocumentReference
    artifact_sha256:SourceHash
    mode:Literal['overview','lines','full','section']
    total_lines:int=Field(ge=0)
    total_chars:int=Field(ge=0)
    text:str|None=None
    start_line:int|None=None
    end_line:int|None=None
    output_chars:int=Field(ge=0)
    has_more:bool
    next_start_line:int|None=None
    continuation:ReadRequest|None=None
    headings:list[SectionReference]=Field(default_factory=list)
    total_headings:int|None=None
    has_sections:bool|None=None
    heading_query:str|None=None
    match_kind:Literal['normalized_title_tokens']|None=None
    matched_total:int|None=None
    title_language_hint:Literal['zh','en','mixed','unknown']|None=None
    title_samples:list[str]=Field(default_factory=list)
    chapter_index:list[SectionReference]=Field(default_factory=list)
    chapter_total:int=0
    chapter_offsets:list[int]=Field(default_factory=list)
    chapter_index_offset:int=0
    section:SectionReference|None=None
    section_complete:bool|None=None
    # Already validated by the A4.1 evidence factory; do not rerun its
    # private provenance validator without its verification context.
    evidence:InstanceOf[EvidenceReference]|None=None
    location_basis:Literal['derived_markdown_lines']='derived_markdown_lines'

    @model_serializer(mode='wrap')
    def serialize_response(self, handler):
        data=handler(self)
        if self.heading_query is None:
            for key in ('heading_query','match_kind','matched_total'):data.pop(key,None)
        if self.title_language_hint is None:
            data.pop('title_language_hint',None);data.pop('title_samples',None)
        return data


class FindCursor(Model):
    document_id:DocumentId=Field(strict=True)
    artifact_sha256:SourceHash
    query:str=Field(strict=True,min_length=1,max_length=2000)
    case_sensitive:bool=Field(strict=True)
    match_offset:int=Field(strict=True,ge=0)
    expected_reference:DocumentReference|None=None


class FindRequest(Model):
    document_id:DocumentId=Field(strict=True)
    query:str=Field(strict=True,min_length=1,max_length=2000)
    case_sensitive:bool=Field(default=False,strict=True)
    max_matches:int|None=Field(default=None,strict=True,ge=1)
    context_lines:int|None=Field(default=None,strict=True,ge=0)
    cursor:FindCursor|None=None
    expected_reference:DocumentReference|None=None

    @field_validator('query')
    @classmethod
    def single_line_literal(cls,value):
        if not value.strip() or any(c in value for c in '\x00\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029'):
            raise ValueError('Nonblank single-line literal required')
        return value


class FindMatch(Model):
    start_line:int
    end_line:int
    start_column:int
    end_column:int
    matched_text:str
    context_start_line:int
    context_end_line:int
    context_text:str


class FindResponse(Model):
    document_reference:DocumentReference
    artifact_sha256:SourceHash
    query:str
    case_sensitive:bool
    total_lines:int
    matches:list[FindMatch]
    has_more:bool
    next_cursor:FindCursor|None=None
    output_chars:int
    output_context_lines:int
    column_basis:Literal['1_based_inclusive_python_unicode']='1_based_inclusive_python_unicode'
    matching:Literal['single_line_literal_nonoverlapping']='single_line_literal_nonoverlapping'
    location_basis:Literal['derived_markdown_lines']='derived_markdown_lines'
