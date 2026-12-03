"""Existing SearchDocumentsTool provider backed by M3's checked pinned Search."""
from agentic_rag.domain.contracts import KBScopeViolation
from agentic_rag.repository.published import PublishedDocumentRepository
from agentic_rag.sessions.pinned_search import search_units
from agentic_rag.query_timing import stage
from .providers import RetrievalHit, RetrievalResult, SearchLimits, validate_request


class SessionBoundProvider:
    limits = SearchLimits(default_top_k=5, max_top_k=20, max_query_characters=1000)
    supported_strategies = frozenset({'bm25'})

    def __init__(self, repository):
        if type(repository) is not PublishedDocumentRepository:
            raise KBScopeViolation('Trusted published repository required')
        self.repository = repository

    def search(self, query, top_k=None, *, strategy=None):
        req = validate_request(dict(query=query,top_k=top_k,strategy=strategy),self.limits,self.supported_strategies)
        repo = self.repository
        repo.validate_access()
        result = search_units(repo._sessions, kb_id=repo._kb_id, session_id=repo._session_id,
                              token=repo._token, query=req.query, top_k=req.top_k)
        hits = []
        scope = repo._scope
        if any(result.get(k) != getattr(scope,k) for k in ('kb_id','publication_id','generation_id')):
            raise KBScopeViolation('Search view differs')
        with stage('reference_validation_ms'):
            for rank, row in enumerate(result['hits'],1):
                ref = repo.get_document(row['document_id']).document_reference
                unit = ref.published.unit
                expected = dict(kb_id=scope.kb_id,publication_id=scope.publication_id,generation_id=scope.generation_id,
                    document_id=ref.document_id,version_id=unit.version.version_id,revision_id=unit.content_revision_id,
                    unit_id=unit.unit_id,asset_sha256=unit.content_asset.sha256,source_sha256=ref.source_sha256)
                if any(row.get(k) != v for k,v in expected.items()):
                    raise KBScopeViolation('Search Unit differs from repository')
                hits.append(RetrievalHit(document_id=ref.document_id,rank=rank,score=row['score'],
                    source_sha256=ref.source_sha256,document_reference=ref))
        repo.validate_access()
        return RetrievalResult(query=req.query,top_k=req.top_k,total=result['total'],hits=hits,
            retrieval_method='bm25',score_type='bm25',effective_mode='basic',enabled_fields=['text'])
