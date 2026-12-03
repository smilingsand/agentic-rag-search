"""Default production B Drop through the real CLI and socket-denying HTTP mock."""
import json
from pathlib import Path

from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.service import PublicationService
from test_default_production_cli import default_cli
from test_m2_a_publication import forbid_network


def _enable_mock_index_delete(parent):
    hook = parent / 'sitecustomize.py'
    script = hook.read_text(encoding='utf-8')
    needle = "    if not suffix:\n        data['observed']"
    assert needle in script
    script = script.replace(needle, "    if not suffix and method=='DELETE':\n        del state['indices'][name];state.setdefault('deletes',[]).append(name);save()\n        return httpx.Response(200,json={'acknowledged':True})\n" + needle, 1)
    hook.write_text(script, encoding='utf-8')


def test_default_b_v2_drop_scoped_and_c_survives(default_cli):
    parent, root, state_path, run = default_cli
    _enable_mock_index_delete(parent)
    assert run('new', '--kb', 'b')['status'] == 'created'
    assert run('new', '--kb', 'c')['status'] == 'created'
    site = parent / 'site'
    site.mkdir()
    page = site / 'index.html'
    page.write_text('<p>B content</p>', encoding='utf-8')
    assert run('insert', '--kb', 'b', '--source-root', str(site), '--file-type', '*.html', '--recursive')['status'] == 'activated'
    cfile = parent / 'keep.md'
    cfile.write_text('# isolated C retained', encoding='utf-8')
    assert run('insert', '--kb', 'c', '--file', str(cfile))['status'] == 'activated'
    registry, store = _production_targets(str(root))
    pub = PublicationService(registry, store)
    b_head, c_head = pub.get_head('b'), pub.get_head('c')
    with registry.connection() as db:
        assert db.execute("SELECT count(*) FROM b3_version_roots WHERE kb_id='b'").fetchone()[0] == 1
    before = json.loads(state_path.read_text(encoding='utf-8'))
    preview = run('drop', '--kb', 'b', '--dry-run')
    assert preview['dry_run'] and len(preview['generations']) == 1
    assert json.loads(state_path.read_text(encoding='utf-8'))['indices'].keys() == before['indices'].keys()
    assert pub.get_head('b') == b_head
    with registry.connection() as db:
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone() is None
    result = run('drop', '--kb', 'b', '--force')
    assert result['status'] == 'deleted', result
    replay = run('drop', '--kb', 'b', '--force')
    assert replay['status'] == 'deleted' and replay['task_id'] == result['task_id']
    after = json.loads(state_path.read_text(encoding='utf-8'))
    assert after['deletes'] == [preview['generations'][0]['name']]
    assert pub.get_head('c') == c_head
    assert run('query', '--kb', 'c', '--text', 'retained')['search']['total'] == 1
    assert not (root / store._kb('b')).exists()
    assert page.read_text(encoding='utf-8') == '<p>B content</p>'
    with registry.connection() as db:
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='b'").fetchone() is None
        assert db.execute("SELECT 1 FROM b1_source_roots WHERE kb_id='b'").fetchone() is None
        assert db.execute("SELECT 1 FROM b3_version_roots WHERE kb_id='b'").fetchone() is None
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_default_b_two_compacts_and_source_drops_keep_final_query(default_cli):
    parent, root, state_path, run = default_cli
    _enable_mock_index_delete(parent)
    site = parent / 'site'
    site.mkdir()
    page = site / 'index.html'
    page.write_text('<a href="details.html">details</a>', encoding='utf-8')
    details = site / 'details.html'
    details.write_text('<p>original benefit</p>', encoding='utf-8')
    cfile = parent / 'keep.md'
    cfile.write_text('# independent sibling', encoding='utf-8')
    for kb in ('source', 'c'):
        assert run('new', '--kb', kb)['status'] == 'created'
    assert run('insert', '--kb', 'source', '--source-root', str(site))['status'] == 'activated'
    assert run('insert', '--kb', 'c', '--file', str(cfile))['status'] == 'activated'
    registry, store = _production_targets(str(root))
    pub = PublicationService(registry, store)
    original = pub.get_head('source')
    c_head = pub.get_head('c')

    assert run('compact', '--source-kb', 'source', '--kb', 'copy')['status'] == 'activated'
    details.write_text('<p>updated benefit</p>', encoding='utf-8')
    assert run('update', '--kb', 'copy', '--source-root', str(site),
               '--file', str(details))['status'] == 'activated'
    copy_head = pub.get_head('copy')
    assert run('compact', '--source-kb', 'copy', '--kb', 'final')['status'] == 'activated'
    assert pub.get_head('source') == original and pub.get_head('copy') == copy_head
    manifests = {kb: pub.get_manifest(kb, pub.get_head(kb).active_publication_id)
                 for kb in ('source', 'copy', 'final')}
    assert len({manifest.source_root_id for manifest in manifests.values()}) == 3
    relation = manifests['final'].relations[0]
    target = next(e for e in manifests['final'].entries if e.document.source_locator == 'details.html')
    assert relation.status == 'resolved' and relation.target_locator == 'details.html'
    assert relation.target_document_id == target.document.document_id
    assert relation.target_version_id == target.version.ref.version_id
    with registry.connection() as db:
        roots = db.execute('SELECT root_path,root_device,root_inode FROM b1_source_roots').fetchall()
        assert len(roots) == 3 and len({tuple(row) for row in roots}) == 1
        assert Path(roots[0]['root_path']) == site.resolve()

    for kb in ('source', 'copy'):
        preview = run('drop', '--kb', kb, '--dry-run')
        assert preview['dry_run'] and preview['generations']
        assert run('drop', '--kb', kb, '--force')['status'] == 'deleted'
        assert run('query', '--kb', 'final', '--text', 'updated')['search']['total'] == 1
    assert run('drop', '--kb', 'final', '--force')['status'] == 'deleted'
    assert run('query', '--kb', 'final', '--text', 'updated', expected=2)
    assert pub.get_head('c') == c_head
    assert pub.get_manifest('c', c_head.active_publication_id).format == 'arp-publication-v1'
    assert run('query', '--kb', 'c', '--text', 'independent')['search']['total'] == 1
    assert details.read_text(encoding='utf-8') == '<p>updated benefit</p>'
    assert page.is_file()
    assert len(json.loads(state_path.read_text(encoding='utf-8'))['indices']) == 1
    with registry.connection() as db:
        assert not db.execute('SELECT 1 FROM b1_source_roots').fetchall()
        assert not db.execute('SELECT 1 FROM b3_version_roots').fetchall()
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def _drop_transport(http_state):
    import httpx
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
    return state, httpx.MockTransport(handler)


from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state, prepare


def test_production_v2_drop_postcommit_retry(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.production_drop import execute, preview
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    parent, marker, pub, prep = production
    state, transport = _drop_transport(http_state)
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        root = parent / 'site'
        root.mkdir()
        page = root / 'index.html'
        page.write_text('<p>synthetic</p>', encoding='utf-8')
        workflow = PendingPublicationWorkflow(prep, production_relations=True)
        assert execute_batch(workflow, kb_id='demo', action='insert', selection=[DirectoryInput(page, 'index.html')], source_root=root)['status'] == 'activated'
        kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'],
                      url='http://127.0.0.1:9200', _transport=transport)
        assert preview(prep, 'demo', 'demo', **kwargs)['generations']
        from agentic_rag.publication.index_validation import ProductionIndexEvidence
        from agentic_rag.sessions import SessionService
        from agentic_rag.query import QueryApplication
        with pub.registry.connection() as db:
            proof = ProductionIndexEvidence.model_validate_json(db.execute(
                'SELECT evidence_json FROM publication_validations WHERE kb_id=?', ('demo',)).fetchone()[0])
        sessions = SessionService.for_verified_publication(pub.registry, pub.store, kb_id='demo',
            publication_id=proof.publication_id, generation_id=proof.generation_id,
            namespace=marker['namespace'], url=kwargs['url'], cluster_uuid=marker['cluster_uuid'],
            index_uuid=proof.index_uuid, manifest_sha256=proof.manifest_sha256)
        app = QueryApplication.open(sessions, kb_id='demo', ttl_seconds=600)
        blocked = execute(prep, 'demo', 'demo', **kwargs)
        assert blocked['status'] == 'blocked' and blocked['blockers']['active_sessions'] == 1
        assert not any(method == 'DELETE' for method, _ in state['requests'])
        app.close()
        def fault(stage):
            if stage == 'after_registry_commit':
                raise RuntimeError('synthetic crash')
        partial = execute(prep, 'demo', 'demo', _fault=fault, **kwargs)
        assert partial['status'] == 'partial' and state['indices']
        resumed = execute(prep, 'demo', 'demo', **kwargs)
        assert resumed['status'] == 'deleted' and resumed['task_id'] == partial['task_id']
        replay = execute(prep, 'demo', 'demo', **kwargs)
        assert replay == resumed and not state['indices']
        assert page.read_text(encoding='utf-8') == '<p>synthetic</p>'
        with pub.registry.connection() as db:
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert db.execute("SELECT 1 FROM b3_version_roots WHERE kb_id='demo'").fetchone() is None
    finally:
        backend.close()


def test_production_legacy_v1_external_root_drop(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.production_drop import execute, preview
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    parent, marker, pub, prep = production
    _, transport = _drop_transport(http_state)
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        from agentic_rag.indexing.pending_candidate import build_candidate_spec
        from agentic_rag.publication.manifest import digest
        workflow = PendingPublicationWorkflow(prep)
        site = parent / 'legacy-site'
        (site / 'pages').mkdir(parents=True)
        page = site / 'pages' / 'legacy.html'
        content = b'<p>historical root-bound HTML</p>'
        page.write_bytes(content)
        cs = prep.pending.register('demo', expected_head=pub.get_head('demo'), source_root=site, changes=[{
            'action': 'insert', 'name': 'pages/legacy.html', 'source_sha256': digest(content),
            'processing_profile': 'html-text'}])
        prep.enable('demo', cs)
        pin = prep.work_item('demo', cs, 'pages/legacy.html')
        prep.parse_item(prep.capture_source(pin, page))
        # Reconstruct the pre-fix historical writer only in this isolated fixture.
        # The current production publication guard remains unchanged.
        from unittest.mock import patch
        with patch.object(workflow, '_require_relation_safe_pending', lambda *_: None):
            pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
            workflow.build(pin)
            assert workflow.publish(pin).status == 'activated'
        manifest = pub.get_manifest('demo', pub.get_head('demo').active_publication_id)
        assert manifest.format == 'arp-publication-v1'
        assert manifest.entries[0].document.source_locator == 'pages/legacy.html'
        with pub.registry.connection() as db:
            assert db.execute("SELECT 1 FROM sqlite_master WHERE name='b3_version_roots'").fetchone() is None
        kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'],
                      url='http://127.0.0.1:9200', _transport=transport)
        assert preview(prep, 'demo', 'demo', **kwargs)['generations']
        assert execute(prep, 'demo', 'demo', **kwargs)['status'] == 'deleted'
        assert site.is_dir()
    finally:
        backend.close()


def test_default_b_drop_rejects_unknown_b3_schema_before_task(production, http_state):
    import pytest
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.production_drop import execute, preview
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    parent, marker, pub, prep = production
    state, transport = _drop_transport(http_state)
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        root = parent / 'site'
        root.mkdir()
        page = root / 'index.html'
        page.write_text('<p>synthetic</p>', encoding='utf-8')
        workflow = PendingPublicationWorkflow(prep, production_relations=True)
        assert execute_batch(workflow, kb_id='demo', action='insert', selection=[DirectoryInput(page, 'index.html')], source_root=root)['status'] == 'activated'
        head = pub.get_head('demo')
        with pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("CREATE TRIGGER b3_version_root_evil AFTER INSERT ON b3_version_roots BEGIN SELECT 1; END")
            db.commit()
        kwargs = dict(namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'],
                      url='http://127.0.0.1:9200', _transport=transport)
        with pytest.raises(Exception, match='definitions'):
            preview(prep, 'demo', 'demo', **kwargs)
        with pytest.raises(Exception, match='definitions'):
            execute(prep, 'demo', 'demo', **kwargs)
        assert pub.get_head('demo') == head
        assert not any(method == 'DELETE' for method, _ in state['requests'])
        with pub.registry.connection() as db:
            assert db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone() is None
    finally:
        backend.close()
