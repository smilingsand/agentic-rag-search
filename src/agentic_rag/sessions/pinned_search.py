"""Bounded BM25 over only the verified Session's exact physical index."""
import math
from agentic_rag.query_timing import stage, count

from agentic_rag.domain.contracts import KBScopeViolation
from agentic_rag.indexing.generation_documents import text_query
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.sessions.service import SessionService


def search_units(sessions, *, kb_id, session_id, token, query, top_k=5):
    if type(sessions) is not SessionService:
        raise KBScopeViolation('Trusted SessionService required')
    if not isinstance(query, str) or not query.strip() or len(query) > 1000:
        raise ValueError('Query must contain 1..1000 characters')
    if type(top_k) is not int or not 1 <= top_k <= 20:
        raise ValueError('top_k must be 1..20')
    snapshot = sessions._search_snapshot(kb_id, session_id, token=token)
    scope = (sessions.resolve_session(kb_id, session_id, token=token)
             if snapshot is None else snapshot[0])
    backend = sessions._publication._backend
    if type(backend) is not VerifiedOpenSearchBackend or backend.service is not sessions._publication:
        raise KBScopeViolation('Production verified backend required')
    manifest = (sessions._publication._get_manifest_graph(kb_id, scope.publication_id)
                if snapshot is None else snapshot[1])
    if (manifest.sha256 != scope.manifest_sha256 or manifest.generation.generation_id != scope.generation_id
            or manifest.generation.physical_index_name != scope.physical_index_name):
        raise KBScopeViolation('Manifest differs from pinned scope')
    allowed = {}
    for entry in manifest.entries:
        for unit in entry.units:
            ref = unit.ref
            key = 'u-' + digest(canonical(ref.model_dump(mode='json')))
            if key in allowed:
                raise KBScopeViolation('Duplicate Manifest Unit identity')
            allowed[key] = (entry, unit)
    client = M3AOpenSearch.reopen_sealed(service=sessions._publication, kb_id=kb_id,
        publication_id=scope.publication_id, generation_id=scope.generation_id,
        environment='production', namespace=scope.namespace, url=backend.url,
        cluster_uuid=backend.cluster_uuid, expected_manifest_sha256=scope.manifest_sha256,
        expected_index_uuid=backend.index_uuid, _query_only=True)
    try:
        count('backend_search_calls')
        with stage('backend_search_ms'):
            response = client.search_page(backend.index_uuid, {'size': top_k, 'track_total_hits': True,
                'query': text_query(query, manifest.definition.schema_version), '_source': ['kb_id', 'publication_id',
                'generation_id', 'document_id', 'version_id', 'revision_id', 'unit_id', 'asset_sha256']})
    finally:
        client.close()
    hit_data = response.get('hits', {})
    total, rows = hit_data.get('total'), hit_data.get('hits')
    if (not isinstance(total, dict) or total.get('relation') != 'eq' or type(total.get('value')) is not int
            or not isinstance(rows, list) or len(rows) != min(top_k, total['value'])
            or total['value'] < 0
            or total['value'] > len(allowed)):
        raise KBScopeViolation('Incomplete or inconsistent search result')
    results, seen = [], set()
    for row in rows:
        if not isinstance(row, dict) or row.get('_index') != scope.physical_index_name:
            raise KBScopeViolation('Search result index mismatch')
        key, source, score = row.get('_id'), row.get('_source'), row.get('_score')
        if key not in allowed or key in seen or not isinstance(source, dict) or type(score) not in (int, float) or not math.isfinite(score):
            raise KBScopeViolation('Search hit identity or score invalid')
        seen.add(key)
        entry, unit = allowed[key]
        ref = unit.ref
        expected = dict(kb_id=kb_id, publication_id=scope.publication_id,
            generation_id=scope.generation_id, document_id=entry.document.document_id,
            version_id=entry.version.ref.version_id, revision_id=entry.revision.revision_id,
            unit_id=ref.unit_id, asset_sha256=ref.content_asset.sha256)
        if any(source.get(k) != v for k, v in expected.items()):
            raise KBScopeViolation('Search hit differs from pinned Manifest')
        results.append({**expected, 'source_locator': entry.document.source_locator,
                        'source_sha256': entry.version.source_sha256, 'score': score})
    sessions._validate_search_scope(kb_id, scope, token=token)
    return {'kb_id': kb_id, 'publication_id': scope.publication_id,
            'generation_id': scope.generation_id, 'total': total['value'], 'hits': results}
