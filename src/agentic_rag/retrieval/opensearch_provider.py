"""Thin adapter: A3 alone owns DSL, scoring, index and connection controls."""
from pydantic import ValidationError

from agentic_rag.tools.errors import SearchToolError
from .providers import RetrievalHit, RetrievalResult, SearchLimits, validate_request


class OpenSearchBM25Provider:
    def __init__(self,settings,*,config_path='src/agentic_rag/_legacy_data/retrieval.yaml',max_top_k=100,max_query_characters=2000,
                 context=None,client_factory=None):
        from .multifield import load_context,ReadOnlySearchClient
        try:
            self.context=context or load_context(settings,config_path)
            self.limits=SearchLimits(default_top_k=self.context.config.top_k,max_top_k=max_top_k,
                                     max_query_characters=max_query_characters)
            self.supported_strategies=frozenset(self.context.config.strategies)
        except Exception:
            raise SearchToolError('SEARCH_CONFIGURATION_INVALID') from None
        self.settings=settings
        self._client_factory=client_factory or ReadOnlySearchClient

    def search(self,query,top_k=None,*,strategy=None):
        request=validate_request(dict(query=query,top_k=top_k,strategy=strategy),self.limits,self.supported_strategies)
        from agentic_rag.indexing.document_index import IndexingError
        from .multifield import search_strategy
        try:
            raw=search_strategy(self.settings,request.query,request.top_k,strategy=request.strategy,
                                context=self.context,client_factory=self._client_factory)
        except IndexingError as exc:
            code=str(exc)
            if code=='OPENSEARCH_TIMEOUT':raise SearchToolError('RETRIEVAL_TIMEOUT') from None
            if code in {'SEARCH_RESPONSE_INVALID','OPENSEARCH_RESPONSE_INVALID','ENTITY_CATALOG_INVALID'}:
                raise SearchToolError('SEARCH_RESPONSE_INVALID') from None
            reasons={'OPENSEARCH_CONNECTION_FAILED':'connection_failed','INSTANCE_UUID_MISMATCH':'cluster_identity',
                'INSTANCE_NODE_MISMATCH':'cluster_identity','INSTANCE_NOT_OPENSEARCH':'cluster_identity',
                'INDEX_NOT_FOUND':'missing_index','INDEX_OR_DOCUMENT_NOT_FOUND':'missing_index',
                'INDEX_MAPPING_VERSION_MISMATCH':'incompatible_index','INDEX_SETTINGS_MISMATCH':'incompatible_index',
                'INDEX_ALIAS_OR_TARGET_MISMATCH':'incompatible_index','SEARCH_INCOMPLETE':'incomplete_search'}
            raise SearchToolError('RETRIEVAL_UNAVAILABLE',reason=reasons.get(code,'backend_failure')) from None
        except Exception:
            raise SearchToolError('RETRIEVAL_UNAVAILABLE',reason='backend_failure') from None
        try:
            fields=self.context.config.resolve_fields(request.strategy)
            enabled=[name for name,value in fields.model_dump().items() if value['enabled']]
            tagged=bool(raw['matched_tags'])
            method=('opensearch_bm25' if fields.is_body_baseline else
                    'opensearch_multifield_bm25_soft_tags' if tagged else 'opensearch_multifield_bm25')
            result=RetrievalResult(query=raw['query'],top_k=raw['top_k'],total=raw['total'],
                retrieval_method=method,score_type='opensearch_relevance',effective_mode=raw['strategy'],enabled_fields=enabled,
                hits=[RetrievalHit(document_id=h['document_id'],rank=h['rank'],score=h['score'],
                                   source_sha256=h.get('source_sha256')) for h in raw['hits']])
            if result.query!=request.query or result.top_k!=request.top_k:raise ValueError
            return result
        except (ValueError,KeyError,TypeError):
            raise SearchToolError('SEARCH_RESPONSE_INVALID') from None
