"""Small public search response; full document bodies stay in the index."""

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field
from agentic_rag.classification.models import DocumentId


class SearchHit(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)
    document_id: DocumentId
    title: str
    score: float = Field(ge=0)
    source_type: Literal['html', 'pdf']
    source_path: str
    markdown_path: str


class SearchResult(BaseModel):
    query: str
    index: str
    top_k: int
    total: int
    hits: list[SearchHit]
