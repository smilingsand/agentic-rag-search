"""One-candidate mixed B/C Compact with isolated synthetic assets."""
import pytest
from agentic_rag.offline_rooted_compact import compact_rooted_b
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.publication.manifest import digest
from agentic_rag.query import QueryApplication
from agentic_rag.registry.version_roots import lookup
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from test_b3b2_compact_rooted import b_workflow
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


def publish(workflow, kb, changes, files=None, root=None):
    files = files or {}
    head = workflow.pub.get_head(kb)
    cs = workflow.prep.pending.register(kb, expected_head=head, changes=changes, source_root=root)
    workflow.prep.enable(kb, cs)
    for change in changes:
        ticket = workflow.prep.work_item(kb, cs, change['name'])
        if change['action'] != 'delete':
            ticket = workflow.prep.capture_source(ticket, files[change['name']])
        workflow.prep.parse_item(ticket)
    pin = workflow.prepare(kb, cs, build_candidate_spec(workflow.prep, kb, cs))
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'


def make_mixed(workflow, kb, root, folder):
    cfile = folder / 'flat.md'
    same = folder / 'same.md'
    old = folder / 'obsolete.md'
    cfile.write_bytes(b'# independent C\n[home](index.html)')
    same.write_bytes((root / 'nested/page.md').read_bytes())
    old.write_bytes(b'# to delete')
    files = {p.name:p for p in (cfile, same, old)}
    publish(workflow, kb, [{'action':'insert', 'name':p.name, 'source_sha256':digest(p.read_bytes()),
                            'processing_profile':'markdown'} for p in (cfile, same, old)], files)
    snapshot = current_snapshot(workflow.pub, kb)
    row = next(r for r in snapshot.documents if r['source_locator'] == 'index.html')
    source = root / 'index.html'
    source.write_bytes(b'<a href="nested/page.md">B</a><a href="flat.md">C</a><a href="gone.md">missing</a>')
    expected = {'version': {'kb_id':kb, 'document_id':row['document_id'], 'version_id':row['version_id']},
                'revision_id':row['revision_id']}
    publish(workflow, kb, [{'action':'update','name':'index.html','source_sha256':digest(source.read_bytes()),
                            'processing_profile':'html-text','expected':expected}], {'index.html':source}, root)
    snapshot = current_snapshot(workflow.pub, kb)
    row = next(r for r in snapshot.documents if r['source_locator'] == 'obsolete.md')
    expected = {'version': {'kb_id':kb, 'document_id':row['document_id'], 'version_id':row['version_id']},
                'revision_id':row['revision_id']}
    publish(workflow, kb, [{'action':'delete','name':'obsolete.md','expected':expected}])


def assert_mixed(workflow, source_kb, target_kb, result):
    assert result['status'] == 'activated', result
    assert result['source_root_id'] != result['target_root_id']
    source = workflow.pub.get_manifest(source_kb, workflow.pub.get_head(source_kb).active_publication_id)
    target = workflow.pub.get_manifest(target_kb, workflow.pub.get_head(target_kb).active_publication_id)
    assert target.format == 'arp-publication-v2'
    assert {e.document.source_locator for e in target.entries} == {'index.html','nested/page.md','flat.md','same.md'}
    assert {r.status for r in target.relations} == {'resolved','missing','unscoped','unscoped_target','unsafe'}
    src = {e.document.source_locator:e for e in source.entries}
    dst = {e.document.source_locator:e for e in target.entries}
    assert {name:e.version.source_sha256 for name,e in src.items()} == {name:e.version.source_sha256 for name,e in dst.items()}
    assert dst['same.md'].version.source_sha256 == dst['nested/page.md'].version.source_sha256
    assert dst['same.md'].version.ref.version_id != dst['nested/page.md'].version.ref.version_id
    assert {e.document.document_id for e in src.values()}.isdisjoint({e.document.document_id for e in dst.values()})
    with workflow.pub.registry.connection() as db:
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id=? AND state='committed'", (target_kb,)).fetchone()[0] == 1
        assert lookup(db, dst['flat.md'].version.ref) is None
        assert lookup(db, dst['same.md'].version.ref) is None
        for name in ('index.html','nested/page.md'):
            assert lookup(db, dst[name].version.ref) == result['target_root_id']
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    return target, dst


def test_mixed_compact_one_candidate_fake(b_workflow, tmp_path):
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    before = workflow.pub.get_head('c')
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    pinned = QueryApplication.open(sessions, kb_id='c')
    (root / 'nested/page.md').write_bytes(b'# edited outside publication')
    result = compact_rooted_b(workflow, 'c', 'copy')
    target, dst = assert_mixed(workflow, 'c', 'copy', result)
    assert workflow.pub.get_head('c') == before
    assert workflow.pub.get_head('copy').revision == 1
    assert pinned.status().state == 'active'
    original_page = next(r for r in current_snapshot(workflow.pub, 'c').documents if r['source_locator'] == 'nested/page.md')
    assert '# Original target' in pinned.execute({'action':'read','document_id':original_page['document_id']}).text
    query = QueryApplication.open(sessions, kb_id='copy')
    assert '# independent C' in query.execute({'action':'read','document_id':dst['flat.md'].document.document_id}).text
    query.close()
    pinned.close()


def test_mixed_compact_http_mock(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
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
        manifest = pub.get_manifest('demo', before.active_publication_id)
        pin_target = backend.target(manifest, marker['namespace'])
        index_uuid = backend.index_uuid
        def verifier(kb_id, publication_id):
            selected = pub.get_manifest(kb_id, publication_id)
            proof = backend.inspect(selected, pin_target, sealed=True, uuid=index_uuid)
            return selected, None, proof
        result = compact_rooted_b(workflow, 'demo', 'copy', source_verifier=verifier)
        assert_mixed(workflow, 'demo', 'copy', result)
        assert pub.get_head('demo') == before
        assert pub.get_head('copy').revision == 1
    finally:
        backend.close()


def test_unscoped_cannot_be_claimed_without_matching_compact_source(b_workflow, tmp_path):
    from agentic_rag.registry import RegistryConflict
    workflow, root, files = b_workflow
    target = 'other'
    source_head = workflow.pub.get_head('c')
    source = workflow.pub.get_manifest('c', source_head.active_publication_id)
    changes = [{'action':'insert','name':name,'source_sha256':digest(data),
                'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in files.items()]
    target_root = workflow.pub.store.root / workflow.pub.store._kb(target) / 'compact_source'
    workflow.pub.store._directory(target_root)
    with pytest.raises(RegistryConflict, match='Invalid experimental unscoped'):
        workflow.prep.pending.register(target, expected_head=workflow.pub.get_head(target),
            changes=changes, source_root=target_root, unscoped_names=['index.html'])
    other_root = tmp_path / 'wrong-root'
    other_root.mkdir()
    with pytest.raises(RegistryConflict, match='target root is not target-owned'):
        workflow.prep.pending._register_mixed_compact(target, expected_head=workflow.pub.get_head(target),
            changes=changes, source_root=other_root, unscoped_names=['index.html'], source_head=source_head,
            manifest_sha256=source.sha256)
    with pytest.raises(RegistryConflict, match='unscoped selection differs'):
        workflow.prep.pending._register_mixed_compact(target, expected_head=workflow.pub.get_head(target),
            changes=changes, source_root=target_root, unscoped_names=['index.html'], source_head=source_head,
            manifest_sha256=source.sha256)
    with pytest.raises(RegistryConflict, match='source HEAD changed'):
        workflow.prep.pending._register_mixed_compact(target, expected_head=workflow.pub.get_head(target),
            changes=changes, source_root=target_root, unscoped_names=['index.html'],
            source_head=source_head.model_copy(update={'revision': source_head.revision + 1}),
            manifest_sha256=source.sha256)
    with pytest.raises(RegistryConflict, match='Manifest or root differs'):
        workflow.prep.pending._register_mixed_compact(target, expected_head=workflow.pub.get_head(target),
            changes=changes, source_root=target_root, unscoped_names=['index.html'], source_head=source_head,
            manifest_sha256='0' * 64)
    assert workflow.pub.get_head('c') == source_head
    assert workflow.pub.get_head(target).active_publication_id is None
    with workflow.pub.registry.connection() as db:
        assert db.execute('SELECT 1 FROM b1_source_roots WHERE kb_id=?', (target,)).fetchone() is None


def test_mixed_source_asset_change_before_cas_keeps_head(b_workflow, tmp_path, monkeypatch):
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    before = workflow.pub.get_head('c')
    original_build = workflow.build
    original_read = workflow.pub.store.read_asset_with_kind
    def build_then_damage(pin):
        original_build(pin)
        def changed(kb_id, ref):
            data, kind = original_read(kb_id, ref)
            if kb_id == 'c' and kind == 'source':
                return b'changed after candidate build', kind
            return data, kind
        monkeypatch.setattr(workflow.pub.store, 'read_asset_with_kind', changed)
    monkeypatch.setattr(workflow, 'build', build_then_damage)
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'failed' and result['stage'] == 'publish'
    assert 'source bytes differ' in result['error']
    assert workflow.pub.get_head('c') == before
    assert workflow.pub.get_head('copy').active_publication_id is None


def test_mixed_registration_refuses_nonmock_production_backend(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.registry import RegistryConflict
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        backend.transport = None
        with pytest.raises(RegistryConflict, match='MockTransport'):
            prep.pending._register_mixed_compact('demo', expected_head=pub.get_head('demo'), changes=[],
                source_root=parent, unscoped_names=['x.md'], source_head=pub.get_head('demo'), manifest_sha256='0'*64)
        assert pub.get_head('demo').active_publication_id is None
    finally:
        backend.close()


def test_mixed_source_head_race_refuses_target_cas(b_workflow, tmp_path, monkeypatch):
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    before = workflow.pub.get_head('c')
    old_manifest = workflow.pub.get_manifest('c', before.active_publication_id)
    original_build = workflow.build
    def build_then_advance(pin):
        original_build(pin)
        if pin.target.kb_id != 'copy':
            return
        row = next(r for r in current_snapshot(workflow.pub, 'c').documents if r['source_locator'] == 'nested/page.md')
        path = root / 'nested/page.md'
        path.write_bytes(b'# concurrent source update')
        expected = {'version':{'kb_id':'c', 'document_id':row['document_id'], 'version_id':row['version_id']},
                    'revision_id':row['revision_id']}
        publish(workflow, 'c', [{'action':'update', 'name':'nested/page.md', 'source_sha256':digest(path.read_bytes()),
                                'processing_profile':'markdown', 'expected':expected}], {'nested/page.md':path}, root)
    monkeypatch.setattr(workflow, 'build', build_then_advance)
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'failed' and result['stage'] == 'publish'
    assert 'source HEAD changed' in result['error']
    assert workflow.pub.get_head('copy').active_publication_id is None
    assert workflow.pub.get_head('c').revision == before.revision + 1
    assert workflow.pub.get_manifest('c', old_manifest.publication_id) == old_manifest
