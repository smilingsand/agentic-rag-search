"""Storage-neutral outgoing-link snapshot, retaining A1 occurrence provenance."""
from typing import Literal
from pydantic import Field,field_validator,model_validator
from agentic_rag.classification.models import DocumentId,SourceHash
from .models import Model
from .paths import relative_asset


class LinkOccurrence(Model):
    source_document_id:DocumentId=Field(strict=True)
    target_document_id:DocumentId|None=Field(default=None,strict=True)
    source_file:str=Field(strict=True,min_length=1,max_length=1024)
    target_file:str|None=Field(default=None,strict=True,max_length=1024)
    raw_url:str=Field(strict=True,min_length=1,max_length=8192)
    anchor_text:str=Field(strict=True,max_length=2048)
    resolution_status:Literal['LOCAL_RESOLVED','LOCAL_UNRESOLVED','REMOTE_URL','OTHER_SCHEME','INVALID_URL']
    link_id:str=Field(strict=True,pattern=r'^link_[0-9a-f]{20}$')
    source_link_ordinal:int=Field(strict=True,ge=1)

    @field_validator('source_file','target_file')
    @classmethod
    def dataset_path(cls,value):
        if value is None:return value
        path=relative_asset(value)
        if len(path.parts)!=2 or path.parts[0] not in {'pages','documents'} or path.suffix not in {'.html','.pdf'}:
            raise ValueError('Invalid dataset path')
        return value

    @model_validator(mode='after')
    def target_consistency(self):
        if self.resolution_status=='LOCAL_RESOLVED':
            if self.target_file is None:raise ValueError('Resolved file required')
        elif self.target_file is not None or self.target_document_id is not None:
            raise ValueError('Only local resolved records may have targets')
        return self


class OutgoingLinkSnapshot(Model):
    source_document_id:DocumentId=Field(strict=True)
    registry_sha256:SourceHash
    occurrences:tuple[LinkOccurrence,...]

    @model_validator(mode='after')
    def ordered_source(self):
        if any(row.source_document_id!=self.source_document_id for row in self.occurrences):
            raise ValueError('Mixed sources')
        if [row.source_link_ordinal for row in self.occurrences]!=list(range(1,len(self.occurrences)+1)):
            raise ValueError('Source occurrence order must be contiguous')
        return self
