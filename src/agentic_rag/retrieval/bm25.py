"""A3.1 baseline: match body only, without boosts or query rewriting."""

from agentic_rag.config import Settings
from agentic_rag.indexing.document_index import IndexingError
from agentic_rag.indexing.opensearch import OpenSearchClient, safe_index
from .models import SearchHit, SearchResult

RESULT_FIELDS = ['document_id', 'title', 'source_type', 'source_path', 'markdown_path']


def search_request(query: str, top_k: int = 5):
    if not isinstance(query, str) or not query.strip():
        raise IndexingError('QUERY_REQUIRED')
    if type(top_k) is not int or not 1 <= top_k <= 100:
        raise IndexingError('TOP_K_MUST_BE_1_TO_100')
    return {'size': top_k, 'query': {'match': {'body': query}}, '_source': RESULT_FIELDS,
            'track_total_hits': True}


def parse_response(response, *, query, top_k, index):
    OpenSearchClient.complete_search(response)
    try:
        hits = []
        for item in response['hits']['hits']:
            source = item['_source']
            if item['_id'] != source['document_id'] or item['_index'] != index:
                raise ValueError
            hits.append(SearchHit(**{key: source[key] for key in RESULT_FIELDS}, score=item['_score']))
        total = response['hits']['total']['value']
        if (type(total) is not int or total < len(hits) or len(hits) > top_k
                or response['hits']['total']['relation'] != 'eq'):
            raise ValueError
        return SearchResult(query=query, index=index, top_k=top_k, total=total, hits=hits)
    except (ValueError, KeyError, TypeError):
        raise IndexingError('SEARCH_RESPONSE_INVALID') from None


def search(settings: Settings, query: str, top_k: int = 5, *, index=None, client_factory=OpenSearchClient):
    body = search_request(query, top_k)
    name = safe_index(settings.opensearch_document_index if index is None else index)
    with client_factory(settings, index=name) as client:
        client.verify_instance()
        if not client.validate_index():
            raise IndexingError('INDEX_NOT_FOUND')
        response = client.request('POST', '/' + name + '/_search', body=body)
    return parse_response(response, query=query, top_k=top_k, index=name)
