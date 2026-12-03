"""Verified production scope for version-root provenance; synthetic only."""
import pytest

from agentic_rag.registry import version_roots, migrations
from agentic_rag.registry.source_roots import bind
from agentic_rag.registry.migrations import RegistrySchemaError
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state, prepare


def test_production_version_roots_require_exact_scope_and_preserve_stamps(production):
    parent, marker, pub, prep = production
    source = parent / 'site'
    source.mkdir()
    scope = prep.pending._production_scope
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'demo', source, production_scope=(pub, scope))
        before = [tuple(row) for row in db.execute('SELECT * FROM schema_migrations ORDER BY version')]
        with pytest.raises(RegistrySchemaError, match='verified production scope'):
            version_roots.install(db, pub)
        with pytest.raises((ValueError, RegistrySchemaError)):
            version_roots.install(db, pub, production_scope=(marker['namespace'], 'wrong-cluster'))
        assert not version_roots._definitions(db)
        version_roots.install(db, pub, production_scope=scope)
        version_roots.install(db, pub, production_scope=scope)
        assert [tuple(row) for row in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == before
        assert tuple(db.execute('SELECT revision,checksum FROM b3_version_root_schema').fetchone()) == (1, version_roots.CHECKSUM)
        migrations.check_current(db)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        db.rollback()
        assert not version_roots._definitions(db)


def test_production_drop_schema_scopes_global_b3_extension(production):
    # Verify preflight only; no Drop is started and no assets are deleted.
    from agentic_rag.kb_lifecycle import create_kb
    from agentic_rag.production_drop import DropError, _schema_check
    from agentic_rag.registry import production_drop_gate
    parent, marker, pub, prep = production
    create_kb(pub.registry, pub.store, kb_id='other', namespace=marker['namespace'])
    source = parent / 'site'
    source.mkdir()
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'demo', source, production_scope=(pub, prep.pending._production_scope))
        production_drop_gate.install(db)
        _schema_check(db, kb_id='demo')
        version_roots.install(db, pub, production_scope=prep.pending._production_scope)
        _schema_check(db, kb_id='other')
        _schema_check(db, kb_id='demo')
        db.execute('SAVEPOINT corrupt_b3')
        db.execute('DROP TRIGGER b3_version_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            _schema_check(db, kb_id='other')
        db.execute('ROLLBACK TO corrupt_b3')
        db.execute('RELEASE corrupt_b3')
        _schema_check(db, kb_id='other')
        stamp_trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='b3_version_root_stamp_update'").fetchone()[0]
        db.execute('SAVEPOINT corrupt_stamp')
        db.execute('DROP TRIGGER b3_version_root_stamp_update')
        db.execute("UPDATE b3_version_root_schema SET checksum='tampered'")
        db.execute(stamp_trigger)
        with pytest.raises(RegistrySchemaError, match='stamp'):
            _schema_check(db, kb_id='other')
        db.execute('ROLLBACK TO corrupt_stamp')
        db.execute('RELEASE corrupt_stamp')
        _schema_check(db, kb_id='other')
        assert db.execute('SELECT count(*) FROM r2a8_drop_tasks').fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='other'").fetchone()[0] == 1
        db.rollback()


def test_version_roots_with_verified_default_root_binding(production, monkeypatch):
    # Simulate the default root with a fresh synthetic directory, never kb/.
    from agentic_rag import storage_paths
    parent, marker, pub, prep = production
    monkeypatch.setattr(storage_paths, 'DEFAULT_ROOT', pub.store.root)
    source = parent / 'site'
    source.mkdir()
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        scope = prep.pending._production_scope
        bind(db, 'demo', source, production_scope=(pub, scope))
        version_roots.install(db, pub, production_scope=scope)
        version_roots.verify(db)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        db.rollback()


def test_c_drop_with_other_kb_version_roots_and_b_rejection(production, http_state):
    import copy
    import httpx
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.kb_lifecycle import create_kb
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.production_drop import DropError, execute
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    parent, marker, pub, prep = production
    state, original = http_state
    def handle(request):
        if request.method == 'DELETE':
            name = request.url.path.strip('/')
            state['requests'].append(('DELETE', request.url.path))
            if name not in state['indices']:
                return httpx.Response(404, json={})
            del state['indices'][name]
            return httpx.Response(200, json={'acknowledged': True})
        return original.handle_request(request)
    transport = httpx.MockTransport(handle)
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        c = PendingPublicationWorkflow(prep)
        pin = prepare(c, parent, 'c.md', b'# isolated C')
        c.build(pin)
        assert c.publish(pin).status == 'activated'
        create_kb(pub.registry, pub.store, kb_id='b', namespace=marker['namespace'])
        root = parent / 'site'
        root.mkdir()
        page = root / 'index.html'
        page.write_text('<p>B source</p>', encoding='utf-8')
        b = PendingPublicationWorkflow(prep, experimental_relations=True)
        result = execute_batch(b, kb_id='b', action='insert', selection=[DirectoryInput(page, 'index.html')], source_root=root)
        assert result['status'] == 'activated', result
        b_head = pub.get_head('b')
        with pub.registry.connection() as db:
            roots_before = [tuple(row) for row in db.execute('SELECT * FROM b3_version_roots ORDER BY kb_id,document_id,version_id')]
        assert roots_before
        # Synthetic corruption is rolled back; production code never disables triggers.
        from agentic_rag.registry import production_drop_gate
        from agentic_rag.production_drop import _schema_check
        with pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            production_drop_gate.install(db)
            sql = db.execute("SELECT sql FROM sqlite_master WHERE name='b3_version_root_update'").fetchone()[0]
            db.execute('DROP TRIGGER b3_version_root_update')
            db.execute("UPDATE b3_version_roots SET source_sha256=? WHERE kb_id='b'", ('0' * 64,))
            db.execute(sql)
            with pytest.raises(DropError, match='Invalid global version-root ownership'):
                _schema_check(db, kb_id='demo')
            db.rollback()
        kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], url='http://127.0.0.1:9200', _transport=transport)
        indices_before = copy.deepcopy(state['indices'])
        from agentic_rag.production_drop import preview
        assert preview(prep, 'b', 'b', **kwargs)['generations']
        assert state['indices'].keys() == indices_before.keys()
        for name, before in indices_before.items():
            assert {k: v for k, v in state['indices'][name].items() if k != 'descriptions'} == {
                k: v for k, v in before.items() if k != 'descriptions'}
        assert not any(method == 'DELETE' for method, _ in state['requests'])
        dropped = execute(prep, 'demo', 'demo', **kwargs)
        assert dropped['status'] == 'deleted'
        assert pub.get_head('b') == b_head
        with pub.registry.connection() as db:
            assert [tuple(row) for row in db.execute('SELECT * FROM b3_version_roots ORDER BY kb_id,document_id,version_id')] == roots_before
            version_roots.verify(db)
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert page.read_text(encoding='utf-8') == '<p>B source</p>'
    finally:
        backend.close()
