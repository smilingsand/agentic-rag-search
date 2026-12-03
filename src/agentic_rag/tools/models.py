"""Narrow search outputs: candidate documents, never verified evidence."""
from typing import Literal
from pydantic import Field,model_validator

from agentic_rag.repository.identity import DocumentId
from agentic_rag.repository.models import DocumentReference
from agentic_rag.retrieval.providers import Model,SearchRequest


class ClassificationPreview(Model):
    summary:str=Field(max_length=300)
    review_status:Literal['pending','approved','rejected']
    is_evidence:Literal[False]=False


class SearchDocumentHit(Model):
    document_id:DocumentId
    rank:int=Field(strict=True,ge=1)
    score:float=Field(strict=True,allow_inf_nan=False)
    score_type:str
    retrieval_method:str
    document_reference:DocumentReference
    indexed_source_version:Literal['metadata_matched','not_available']
    physical_integrity:Literal['not_checked']='not_checked'
    classification_preview:ClassificationPreview|None=None

    @model_validator(mode='after')
    def same_id(self):
        if self.document_reference.document_id!=self.document_id:raise ValueError('Reference identity differs')
        return self


class SearchDocumentsResponse(Model):
    query:str
    top_k:int
    total:int
    retrieval_method:str
    score_type:str
    effective_mode:str
    enabled_fields:list[str]
    results:list[SearchDocumentHit]
    result_kind:Literal['candidate_documents']='candidate_documents'
