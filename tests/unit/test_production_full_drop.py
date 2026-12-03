"""Production disposal against synthetic Registry and HTTP MockTransport only."""
import copy
import httpx
import pytest

from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.production_drop import execute, preview
from agentic_rag.registry import migrations
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state, prepare
from test_default_production_cli import default_cli


def test_full_drop_and_retry(production, http_state):
    parent, marker, pub, prep = production
    state, original = http_state
    def handler(request):
        if request.method == 'DELETE':
            name = request.url.path.strip('/')
            state['requests'].append(('DELETE', request.url.path))
            if name not in state['indices']:
                return httpx.Response(404, json={})
            del state['indices'][name]
            return httpx.Response(200, json={'acknowledged': True})
        return original.handle_request(request)
    transport = httpx.MockTransport(handler)
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep)
    try:
        pin = prepare(workflow, parent, 'doc.md', b'# synthetic document')
        workflow.build(pin); workflow.publish(pin)
        from agentic_rag.kb_lifecycle import create_kb
        create_kb(pub.registry, pub.store, kb_id='other', namespace=marker['namespace'])
        kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], url='http://127.0.0.1:9200', _transport=transport)
        with pytest.raises(ValueError, match='Confirmation'):
            preview(prep, 'demo', 'wrong', **kwargs)
        before = copy.deepcopy(state['indices'])
        plan = preview(prep, 'demo', 'demo', **kwargs)
        assert len(plan['generations']) == 1 and plan['files']
        assert state['indices'].keys() == before.keys()
        from agentic_rag.query import QueryApplication
        from agentic_rag.sessions import SessionService
        from agentic_rag.publication.index_validation import ProductionIndexEvidence
        with pub.registry.connection() as db:
            proof = ProductionIndexEvidence.model_validate_json(db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=?', ('demo',)).fetchone()[0])
        service = SessionService.for_verified_publication(pub.registry, pub.store, kb_id='demo', publication_id=proof.publication_id,
            generation_id=proof.generation_id, namespace=marker['namespace'], url=kwargs['url'], cluster_uuid=marker['cluster_uuid'],
            index_uuid=proof.index_uuid, manifest_sha256=proof.manifest_sha256)
        app = QueryApplication.open(service, kb_id='demo', ttl_seconds=600)
        blocked = execute(prep, 'demo', 'demo', **kwargs)
        assert blocked['status'] == 'blocked' and blocked['blockers']['active_sessions'] == 1
        with pytest.raises(Exception, match='admission is closed'):
            QueryApplication.open(service, kb_id='demo', ttl_seconds=600)
        app.close()
        def fault(stage):
            if stage == 'after_registry_commit':
                raise RuntimeError('synthetic interruption')
        partial = execute(prep, 'demo', 'demo', _fault=fault, **kwargs)
        assert partial['status'] == 'partial'
        with pub.registry.connection() as db:
            assert db.execute('SELECT count(*) FROM knowledge_bases WHERE kb_id=?', ('demo',)).fetchone()[0] == 0
            assert db.execute('SELECT count(*) FROM knowledge_bases WHERE kb_id=?', ('other',)).fetchone()[0] == 1
            assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            migrations.check_current(db)
        result = execute(prep, 'demo', 'demo', **kwargs)
        assert result['status'] == 'deleted' and not state['indices']
        assert not (pub.store.root / pub.store._kb('demo')).exists()
    finally:
        backend.close()


def test_default_cli_drop_preserves_compacted_kb(default_cli):
    import json
    from agentic_rag.kb_storage import _production_targets
    parent, root, state_path, run = default_cli
    script = parent / 'sitecustomize.py'
    text = script.read_text(encoding='utf-8')
    text = text.replace("    if data is None:return httpx.Response(404,json={})", "    if data is None:return httpx.Response(404,json={})\n    if not suffix and method=='DELETE':\n        del state['indices'][name];save();return httpx.Response(200,json={'acknowledged':True})")
    script.write_text(text, encoding='utf-8')
    assert run('new','--kb','old')['status'] == 'created'
    a, b = parent/'a.md', parent/'b.md'
    a.write_bytes(b'# current document'); b.write_bytes(b'# removed document')
    assert run('insert','--kb','old','--file',str(a),str(b))['status'] == 'activated'
    assert run('delete','--kb','old','--doc_name','b.md')['status'] == 'activated'
    assert run('compact','--source-kb','old','--kb','new')['status'] == 'activated'
    registry, store = _production_targets(str(root))
    with registry.connection() as db:
        before = [tuple(r) for r in db.execute("SELECT type,name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")]
    plan = run('drop','--kb','old','--dry-run')
    assert plan['status'] == 'preview' and len(plan['generations']) == 2
    assert run('drop','--kb','old','--confirm','wrong',expected=2)
    dropped = run('drop','--kb','old','--force')
    assert dropped['status'] == 'deleted'
    assert run('query','--kb','new','--text','current')['search']['total'] == 1
    assert run('query','--kb','old','--text','current',expected=2)
    assert not (store.root/store._kb('old')).exists()
    state = json.loads(state_path.read_text(encoding='utf-8'))
    assert len(state['indices']) == 1
    with registry.connection() as db:
        after = [tuple(r) for r in db.execute("SELECT type,name,sql FROM sqlite_master WHERE type='trigger' AND name NOT GLOB 'r2a8_drop_*' ORDER BY name")]
        assert after == before and not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute('SELECT count(*) FROM publications WHERE kb_id=?',('old',)).fetchone()[0] == 0
        migrations.check_current(db)


def test_unsettled_batch_blocks_and_closes_admission(production, http_state):
    from agentic_rag.publication.manifest import digest
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep)
    kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], url='http://127.0.0.1:9200', _transport=transport)
    try:
        pin = prepare(workflow, parent, 'base.md', b'# baseline')
        workflow.build(pin); workflow.publish(pin)
        before = pub.get_head('demo')
        prep.pending.register('demo', expected_head=before, changes=[dict(action='insert', name='pending.md', source_sha256=digest(b'# pending'), processing_profile='markdown')])
        result = execute(prep, 'demo', 'demo', **kwargs)
        assert result['status'] == 'blocked' and result['blockers']['unsettled_changesets'] == 1
        assert pub.get_head('demo') == before
        assert not any(method == 'DELETE' for method, _ in state['requests'])
        with pytest.raises(Exception, match='admission is closed'):
            prep.pending.register('demo', expected_head=before, changes=[dict(action='insert', name='new.md', source_sha256=digest(b'# new'), processing_profile='markdown')])
    finally:
        backend.close()


def test_unknown_index_and_schema_drift_fail_closed(production, http_state):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep)
    kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], url='http://127.0.0.1:9200', _transport=transport)
    try:
        pin = prepare(workflow, parent, 'base.md', b'# baseline')
        workflow.build(pin); workflow.publish(pin)
        head = pub.get_head('demo')
        name = pin.target.physical_index_name
        saved = state['indices'][name]['uuid']
        state['indices'][name]['uuid'] = 'foreign-index'
        with pytest.raises(ValueError, match='UUID'):
            preview(prep, 'demo', 'demo', **kwargs)
        state['indices'][name]['uuid'] = saved
        with pub.registry.connection() as db:
            db.execute('CREATE TABLE unexpected_synthetic_table (id INTEGER)'); db.commit()
        with pytest.raises(ValueError, match='schema'):
            execute(prep, 'demo', 'demo', **kwargs)
        assert pub.get_head('demo') == head
        assert not any(method == 'DELETE' for method, _ in state['requests'])
    finally:
        backend.close()

