"""Shared Compact entry and existing Pending receipt recovery, isolated only."""
import pytest
from agentic_rag.compact_pending import compact_workflow, resume_mixed_compact
from agentic_rag.registry import RegistryConflict
from test_b3b2_compact_mixed import make_mixed, assert_mixed, publish
from test_b3b2_compact_rooted import b_workflow
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


def test_mixed_compact_entry_replays_pending_receipt(b_workflow, tmp_path, monkeypatch):
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    before = workflow.pub.get_head('c')
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    old_query = QueryApplication.open(sessions, kb_id='c')
    create = workflow.backend.io.create
    def interrupt(*args, **kwargs):
        raise RuntimeError('before exclusive index create')
    monkeypatch.setattr(workflow.backend.io, 'create', interrupt)
    first = compact_workflow(workflow, 'c', 'copy', experimental_mixed=True)
    assert first['status'] == 'failed' and first['stage'] == 'build'
    assert workflow.pub.get_head('copy').active_publication_id is None
    assert workflow.pub.get_head('c') == before
    with workflow.pub.registry.connection() as db:
        record = db.execute('SELECT stage,pin_json,index_uuid FROM pending_publications WHERE kb_id=? AND change_set_id=?',
                            ('copy', first['change_set_id'])).fetchone()
        assert record['stage'] == 'building' and record['index_uuid'] is None and record['pin_json']
    monkeypatch.setattr(workflow.backend.io, 'create', create)
    receipt = resume_mixed_compact(workflow, 'copy', first['change_set_id'])
    assert receipt['status'] == 'activated'
    assert resume_mixed_compact(workflow, 'copy', first['change_set_id']) == receipt
    target = workflow.pub.get_manifest('copy', receipt['publication_id'])
    result = {'status':'activated', 'source_root_id':workflow.pub.get_manifest('c', before.active_publication_id).source_root_id,
              'target_root_id':target.source_root_id}
    _, documents = assert_mixed(workflow, 'c', 'copy', result)
    target_query = QueryApplication.open(sessions, kb_id='copy')
    assert '# independent C' in target_query.execute({'action':'read', 'document_id':documents['flat.md'].document.document_id}).text
    assert old_query.status().state == 'active'
    target_query.close()
    old_query.close()
    assert workflow.pub.get_head('c') == before


def test_entry_requires_explicit_mixed_and_rejects_other_receipts(b_workflow):
    workflow, _, _ = b_workflow
    head = workflow.pub.get_head('c')
    with pytest.raises(ValueError, match='Manifest v2'):
        compact_workflow(workflow, 'c', 'copy')
    result = compact_workflow(workflow, 'c', 'copy', experimental_mixed=True)
    assert result['status'] == 'activated', result
    assert resume_mixed_compact(workflow, 'copy', result['change_set_id'])['status'] == 'activated'
    with pytest.raises(RegistryConflict, match='No frozen Compact'):
        resume_mixed_compact(workflow, 'other', 'missing')
    assert workflow.pub.get_head('c') == head

def test_mixed_compact_entry_http_mock_receipt(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        root = parent / 'site'
        (root / 'nested').mkdir(parents=True)
        pages = {'index.html':b'<a href="nested/page.md">page</a>', 'nested/page.md':b'# Original target\n[home](../index.html)'}
        for name, data in pages.items():
            (root / name).write_bytes(data)
        changes = [{'action':'insert','name':name,'source_sha256':digest(data),
                    'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()]
        publish(workflow, 'demo', changes, {name:root/name for name in pages}, root)
        make_mixed(workflow, 'demo', root, parent)
        before = pub.get_head('demo')
        source = pub.get_manifest('demo', before.active_publication_id)
        pin = backend.target(source, marker['namespace'])
        uuid = backend.index_uuid
        def verify(kb_id, publication_id):
            manifest = pub.get_manifest(kb_id, publication_id)
            proof = backend.inspect(manifest, pin, sealed=True, uuid=uuid)
            return manifest, None, proof
        result = compact_workflow(workflow, 'demo', 'copy', source_verifier=verify, experimental_mixed=True)
        assert result['status'] == 'activated', result
        replay = resume_mixed_compact(workflow, 'copy', result['change_set_id'])
        assert replay['status'] == 'activated' and replay['publication_id'] == result['publication_id']
        assert resume_mixed_compact(workflow, 'copy', result['change_set_id']) == replay
        assert_mixed(workflow, 'demo', 'copy', result)
        assert pub.get_head('demo') == before
    finally:
        backend.close()


def test_mixed_receipt_refuses_ambiguous_existing_index(b_workflow, tmp_path, monkeypatch):
    from copy import deepcopy
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    source_head = workflow.pub.get_head('c')
    create = workflow.backend.io.create
    def created_then_interrupt(*args, **kwargs):
        create(*args, **kwargs)
        raise RuntimeError('created before UUID persisted')
    monkeypatch.setattr(workflow.backend.io, 'create', created_then_interrupt)
    failed = compact_workflow(workflow, 'c', 'copy', experimental_mixed=True)
    assert failed['status'] == 'failed' and failed['stage'] == 'build'
    with workflow.pub.registry.connection() as db:
        row = db.execute('SELECT stage,index_uuid FROM pending_publications WHERE kb_id=? AND change_set_id=?',
                         ('copy', failed['change_set_id'])).fetchone()
        assert row['stage'] == 'building' and row['index_uuid'] is None
    before = deepcopy(workflow.backend.io.indices)
    monkeypatch.setattr(workflow.backend.io, 'create', create)
    with pytest.raises((RegistryConflict, AssertionError, ValueError)):
        resume_mixed_compact(workflow, 'copy', failed['change_set_id'])
    assert workflow.backend.io.indices == before
    assert workflow.pub.get_head('copy').active_publication_id is None
    assert workflow.pub.get_head('c') == source_head


def test_mixed_receipt_recovers_only_uuid_pinned_sealed_index(b_workflow, tmp_path, monkeypatch):
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    before = workflow.pub.get_head('c')
    seal = workflow.backend.io.seal
    def sealed_then_interrupt(*args, **kwargs):
        seal(*args, **kwargs)
        raise RuntimeError('interrupted after seal')
    monkeypatch.setattr(workflow.backend.io, 'seal', sealed_then_interrupt)
    failed = compact_workflow(workflow, 'c', 'copy', experimental_mixed=True)
    assert failed['status'] == 'failed' and failed['stage'] == 'build'
    with workflow.pub.registry.connection() as db:
        row = db.execute('SELECT stage,index_uuid FROM pending_publications WHERE kb_id=? AND change_set_id=?',
                         ('copy', failed['change_set_id'])).fetchone()
        assert row['stage'] == 'created' and row['index_uuid']
    assert workflow.pub.get_head('copy').active_publication_id is None
    monkeypatch.setattr(workflow.backend.io, 'seal', seal)
    receipt = resume_mixed_compact(workflow, 'copy', failed['change_set_id'])
    assert receipt['status'] == 'activated'
    assert resume_mixed_compact(workflow, 'copy', failed['change_set_id']) == receipt
    assert workflow.pub.get_head('c') == before


def test_mixed_receipt_refuses_source_head_change(b_workflow, tmp_path, monkeypatch):
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.pending import current_snapshot
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    original = workflow.pub.get_head('c')
    create = workflow.backend.io.create
    def interrupt(*args, **kwargs):
        raise RuntimeError('before create')
    monkeypatch.setattr(workflow.backend.io, 'create', interrupt)
    failed = compact_workflow(workflow, 'c', 'copy', experimental_mixed=True)
    assert failed['status'] == 'failed' and failed['stage'] == 'build'
    monkeypatch.setattr(workflow.backend.io, 'create', create)
    row = next(r for r in current_snapshot(workflow.pub, 'c').documents if r['source_locator'] == 'index.html')
    path = root / 'index.html'
    path.write_bytes(b'<p>newer source</p>')
    expected = {'version':{'kb_id':'c','document_id':row['document_id'],'version_id':row['version_id']},
                'revision_id':row['revision_id']}
    publish(workflow, 'c', [{'action':'update','name':'index.html','source_sha256':digest(path.read_bytes()),
                             'processing_profile':'html-text','expected':expected}], {'index.html':path}, root)
    assert workflow.pub.get_head('c').revision == original.revision + 1
    with pytest.raises(RegistryConflict, match='source HEAD changed'):
        resume_mixed_compact(workflow, 'copy', failed['change_set_id'])
    assert workflow.pub.get_head('copy').active_publication_id is None
