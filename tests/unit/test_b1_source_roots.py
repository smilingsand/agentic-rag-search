"""Isolated opt-in B1 root binding, with unchanged Registry history."""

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
        _schema_check(db, kb_id='demo')
        db.execute('DROP TRIGGER b1_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            _schema_check(db, kb_id='demo')
        assert not db.execute('SELECT 1 FROM r2a8_drop_tasks').fetchone()
        db.rollback()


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
