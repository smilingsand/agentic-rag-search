"""Provider-independent Search -> authoritative Repository references."""
from pydantic import ValidationError
from agentic_rag.query_timing import stage

from agentic_rag.repository.base import DocumentRepository
from agentic_rag.repository.errors import RepositoryError
from agentic_rag.repository.models import DocumentReference
from agentic_rag.retrieval.providers import RetrievalProvider,RetrievalResult,validate_request
from .errors import SearchToolError
from .models import ClassificationPreview,SearchDocumentHit,SearchDocumentsResponse


class SearchDocumentsTool:
    def __init__(self,provider:RetrievalProvider,repository:DocumentRepository,*,include_summary=False):
        self.provider=provider
        self.repository=repository
        self.include_summary=include_summary

    def search(self,query,top_k=None,*,strategy=None)->SearchDocumentsResponse:
        return self.execute(dict(query=query,top_k=top_k,strategy=strategy))

    def execute(self,payload)->SearchDocumentsResponse:
        request=validate_request(payload,self.provider.limits,self.provider.supported_strategies)
        try:
            with stage('provider_ms'):
                raw=self.provider.search(request.query,request.top_k,strategy=request.strategy)
        except SearchToolError:raise
        except Exception:
            raise SearchToolError('RETRIEVAL_UNAVAILABLE',reason='backend_failure') from None
        try:
            # Even a typed provider can return an unvalidated model_copy instance.
            result=RetrievalResult.model_validate(raw.model_dump(warnings=False) if isinstance(raw,RetrievalResult) else raw)
            if result.query!=request.query or result.top_k!=request.top_k:raise ValueError
        except (ValueError,TypeError):
            raise SearchToolError('SEARCH_RESPONSE_INVALID') from None
        hits=[]
        with stage('reference_validation_ms'):
            for hit in result.hits:
                try:
                    record=self.repository.get_document(hit.document_id)
                    ref=DocumentReference.model_validate(record.document_reference.model_dump())
                except RepositoryError as exc:
                    if exc.code=='DOCUMENT_NOT_FOUND':
                        raise SearchToolError('INDEX_REPOSITORY_MISMATCH',document_id=hit.document_id,reason='repository_missing') from None
                    raise SearchToolError('DOCUMENT_LOOKUP_FAILED',document_id=hit.document_id,reason='repository_failure') from None
                except Exception:
                    raise SearchToolError('DOCUMENT_LOOKUP_FAILED',document_id=hit.document_id,reason='repository_failure') from None
                if ref.document_id!=hit.document_id:
                    raise SearchToolError('INDEX_REPOSITORY_MISMATCH',document_id=hit.document_id,reason='reference_identity')
                if (hit.document_reference is not None and hit.document_reference!=ref
                        or ref.published is not None and hit.document_reference is None):
                    raise SearchToolError('INDEX_REPOSITORY_MISMATCH',document_id=hit.document_id,reason='reference_identity')
                if hit.source_sha256 is not None and hit.source_sha256.lower()!=ref.source_sha256.lower():
                    raise SearchToolError('INDEX_REPOSITORY_MISMATCH',document_id=hit.document_id,reason='source_version')
                preview=None
                if self.include_summary and record.classification_status=='available' and record.classification_metadata is not None:
                    metadata=record.classification_metadata
                    preview=ClassificationPreview(summary=metadata.summary[:300],review_status=metadata.review.status)
                hits.append(SearchDocumentHit(document_id=hit.document_id,rank=hit.rank,score=hit.score,
                    score_type=result.score_type,retrieval_method=result.retrieval_method,document_reference=ref,
                    indexed_source_version='metadata_matched' if hit.source_sha256 else 'not_available',classification_preview=preview))
        from .document_utils import validate_access
        validate_access(self.repository)
        return SearchDocumentsResponse(query=result.query,top_k=result.top_k,total=result.total,
            retrieval_method=result.retrieval_method,score_type=result.score_type,effective_mode=result.effective_mode,
            enabled_fields=result.enabled_fields,results=hits)
