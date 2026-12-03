"""Isolated opt-in B1 root binding, with unchanged Registry history."""
import hashlib

import pytest

from agentic_rag.registry import migrations
from agentic_rag.registry.source_roots import bind, verify
from agentic_rag.registry.migrations import RegistrySchemaError
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


def test_binding_persists_and_rejects_relocation(wf, platform, tmp_path):
    root = tmp_path / 'source'
    other = tmp_path / 'other'
    root.mkdir()
    other.mkdir()
    with platform.registry.connection() as db:
        before = [tuple(row) for row in db.execute('SELECT * FROM schema_migrations ORDER BY version')]
        db.execute('BEGIN IMMEDIATE')
        identity = bind(db, 'c', root)
        assert identity.startswith('root-')
        db.commit()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        assert bind(db, 'c', root) == identity
        with pytest.raises(RegistrySchemaError, match='relocation'):
            bind(db, 'c', other)
        verify(db)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert [tuple(row) for row in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == before
        migrations.check_current(db)
        db.rollback()


def test_tampered_extension_rejected(wf, platform, tmp_path):
    root = tmp_path / 'source'
    root.mkdir()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'c', root)
        db.commit()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DROP TRIGGER b1_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            bind(db, 'c', root)
        db.rollback()
    with platform.registry.connection() as db:
        verify(db)


def test_extension_rolls_back_with_caller(wf, platform, tmp_path):
    root = tmp_path / 'source'
    root.mkdir()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'c', root)
        db.rollback()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_source_roots'").fetchone()


def test_same_path_replaced_directory_rejected(wf, platform, tmp_path):
    root = tmp_path / 'source'
    root.mkdir()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'c', root)
        db.commit()
    root.rename(tmp_path / 'original')
    root.mkdir()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(RegistrySchemaError, match='relocation'):
            bind(db, 'c', root)
        db.rollback()


def test_production_binding_revision_and_schema_drift_fail_closed(production):
    from agentic_rag.registry.source_roots import PRODUCTION_CHECKSUM
    parent, marker, pub, prep = production
    root = parent / 'source'
    root.mkdir()
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        identity = bind(db, 'demo', root, production_scope=(pub, prep.pending._production_scope))
        assert identity.startswith('root-')
        assert tuple(db.execute('SELECT revision,checksum FROM b1_root_schema').fetchone()) == (2, PRODUCTION_CHECKSUM)
        migrations.check_current(db)
        db.commit()
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DROP TRIGGER b1_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            bind(db, 'demo', root, production_scope=(pub, prep.pending._production_scope))
        db.rollback()
    with pub.registry.connection() as db:
        verify(db)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_production_drop_rejects_root_trigger_drift_before_admission(production):
    from agentic_rag.production_drop import _schema_check
    from agentic_rag.registry import production_drop_gate
    parent, marker, pub, prep = production
    root = parent / 'source'
    root.mkdir()
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'demo', root, production_scope=(pub, prep.pending._production_scope))
        production_drop_gate.install(db)
        _schema_check(db)
        db.execute('DROP TRIGGER b1_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            _schema_check(db)
        assert not db.execute('SELECT 1 FROM r2a8_drop_tasks').fetchone()
        db.rollback()


def test_production_nested_partial_index_preserves_head(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    parent, marker, pub, prep = production
    state, transport = http_state
    root = parent / 'source'
    (root / 'hr').mkdir(parents=True)
    file = root / 'hr' / 'a.md'
    file.write_text('# old', encoding='utf-8')
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep)
    try:
        selection = [DirectoryInput(file, 'hr/a.md')]
        assert execute_batch(workflow, kb_id='demo', action='insert', selection=selection, source_root=root)['status'] == 'activated'
        before = pub.get_head('demo')
        from agentic_rag.publication.index_validation import ProductionIndexEvidence
        from agentic_rag.registry.pending import current_snapshot
        from agentic_rag.query import QueryApplication
        from agentic_rag.sessions import SessionService
        with pub.registry.connection() as db:
            evidence = ProductionIndexEvidence.model_validate_json(db.execute(
                'SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                ('demo', before.active_publication_id)).fetchone()[0])
        session = SessionService.for_verified_publication(pub.registry, pub.store, kb_id='demo',
            publication_id=evidence.publication_id, generation_id=evidence.generation_id,
            namespace=marker['namespace'], url='http://127.0.0.1:9200', cluster_uuid=marker['cluster_uuid'],
            index_uuid=evidence.index_uuid, manifest_sha256=evidence.manifest_sha256)
        app = QueryApplication.open(session, kb_id='demo', ttl_seconds=600)
        try:
            doc = current_snapshot(pub, 'demo').documents[0]['document_id']
            read = app.read_tool.read(doc)
            assert read.evidence.document_reference.source_path == 'hr/a.md'
            assert read.evidence.document_reference.source_sha256 == hashlib.sha256(file.read_bytes()).hexdigest()
            assert read.start_line == 1 and app.find_tool.find(doc, 'old').matches
        finally:
            app.close()
        file.write_text('# changed', encoding='utf-8')
        state['partial'] = True
        result = execute_batch(workflow, kb_id='demo', action='update', selection=selection, source_root=root)
        assert result['status'] == 'failed' and result['stage'] == 'build'
        assert pub.get_head('demo') == before
    finally:
        backend.close()


def test_production_c_drop_keeps_other_kb_root_binding(production, http_state):
    import httpx
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.kb_lifecycle import create_kb
    from agentic_rag.production_drop import execute
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from test_r2a8_production_pending import prepare
    parent, marker, pub, prep = production
    state, original = http_state
    create_kb(pub.registry, pub.store, kb_id='other', namespace=marker['namespace'])
    root = parent / 'other-source'
    root.mkdir()
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        identity = bind(db, 'other', root, production_scope=(pub, prep.pending._production_scope))
        db.commit()
    def handler(request):
        if request.method == 'DELETE':
            name = request.url.path.strip('/')
            if name not in state['indices']:
                return httpx.Response(404, json={})
            del state['indices'][name]
            return httpx.Response(200, json={'acknowledged': True})
        return original.handle_request(request)
    transport = httpx.MockTransport(handler)
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep)
    try:
        pin = prepare(workflow, parent, 'c.md', b'# original C')
        workflow.build(pin)
        assert workflow.publish(pin).status == 'activated'
        result = execute(prep, 'demo', 'demo', namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'],
                         url='http://127.0.0.1:9200', _transport=transport)
        assert result['status'] == 'deleted'
        with pub.registry.connection() as db:
            verify(db)
            assert db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', ('other',)).fetchone()[0] == identity
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', ('other',)).fetchone()
    finally:
        backend.close()
