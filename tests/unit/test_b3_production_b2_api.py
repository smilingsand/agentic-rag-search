"""Production B2 API uses verified production evidence; network is mocked."""
import httpx
import pytest

from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


def test_production_b2_api_verified_head_and_snapshot(production, http_state, monkeypatch):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.registry.link_snapshots import analyze_production, verify, PRODUCTION_CHECKSUM
    from test_b3b2_compact_mixed import publish

    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200',
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'],
        enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        root = parent / 'site'
        (root / 'nested').mkdir(parents=True)
        pages = {'index.html': b'<a href="nested/a.md">page</a>',
                 'nested/a.md': b'# synthetic page'}
        for name, data in pages.items():
            (root / name).write_bytes(data)
        publish(workflow, 'demo', [dict(action='insert', name=name, source_sha256=digest(data),
            processing_profile='html-text' if name.endswith('.html') else 'markdown')
            for name, data in pages.items()], {name:root / name for name in pages}, root)
        head = pub.get_head('demo')
        manifest = pub.get_manifest('demo', head.active_publication_id)
        result = analyze_production(pub, 'demo', backend)
        assert result['manifest_sha256'] == manifest.sha256
        assert result['root_id'] == manifest.source_root_id
        assert result['links'] == [r.model_dump(mode='json') for r in manifest.relations]
        assert analyze_production(pub, 'demo', backend) == result
        assert pub.get_head('demo') == head
        with pub.registry.connection() as db:
            verify(db)
            assert tuple(db.execute('SELECT revision, checksum FROM b2_link_schema').fetchone()) == (2, PRODUCTION_CHECKSUM)
            assert db.execute('SELECT count(*) FROM b2_link_snapshots WHERE kb_id=?', ('demo',)).fetchone()[0] == 1
            assert not db.execute('PRAGMA foreign_key_check').fetchall()

        # No socket is opened: this proves the production API reaches index
        # verification without requiring a MockTransport-specific switch.
        def stopped(*args, **kwargs):
            raise RuntimeError('production index verification reached')
        monkeypatch.setattr(backend, 'transport', None)
        monkeypatch.setattr(backend, 'inspect', stopped)
        with pytest.raises(RuntimeError, match='production index verification reached'):
            analyze_production(pub, 'demo', backend)
        with pub.registry.connection() as db:
            assert db.execute('SELECT count(*) FROM b2_link_snapshots WHERE kb_id=?', ('demo',)).fetchone()[0] == 1
    finally:
        backend.close()


def test_production_b2_api_rejects_unbound_backend():
    from agentic_rag.registry.link_snapshots import analyze_production
    from agentic_rag.registry.migrations import RegistrySchemaError
    with pytest.raises(RegistrySchemaError, match='bound authorized production backend'):
        analyze_production(None, 'demo', object())
