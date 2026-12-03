"""Default production B/v2 Compact preview with a network-denying mock."""
import json

from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.service import PublicationService
from test_default_production_cli import default_cli
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


def test_default_b_compact_preview_execution_and_update(default_cli):
    parent, root, state_path, run = default_cli
    hook = parent / 'sitecustomize.py'
    hook.write_text(hook.read_text(encoding='utf-8') + """
from agentic_rag.ingestion.parsers import DoclingParser, ParseResult
from agentic_rag.publication.manifest import canonical, digest
def synthetic_pdf(self, source):
    options = self.profile_options(source.extension)
    content = b'# synthetic PDF content'
    return ParseResult(content, source.sha256, digest(content), 'docling', '2.148.0', digest(canonical(options)), effective_options=tuple(sorted(options.items())))
DoclingParser.parse = synthetic_pdf
""", encoding='utf-8')
    assert run('new', '--kb', 'source')['status'] == 'created'
    site = parent / 'site'
    (site / 'pages').mkdir(parents=True)
    (site / 'documents').mkdir()
    (site / 'pages' / 'page.html').write_text('<a href="../documents/info.pdf">PDF</a>', encoding='utf-8')
    (site / 'documents' / 'info.pdf').write_bytes(b'synthetic PDF')
    (site / 'pages' / 'other.html').write_text('<p>second page</p>', encoding='utf-8')
    assert run('insert', '--kb', 'source', '--source-root', str(site), '--file-type', '*.html', '*.pdf', '--recursive')['status'] == 'activated'
    cfile = parent / 'standalone.md'
    cfile.write_text('# independent C document', encoding='utf-8')
    assert run('insert', '--kb', 'source', '--file', str(cfile))['status'] == 'activated'
    registry, store = _production_targets(str(root))
    pub = PublicationService(registry, store)
    old_head = pub.get_head('source')
    before = json.loads(state_path.read_text(encoding='utf-8'))['indices'].keys()
    result = run('compact', '--source-kb', 'source', '--kb', 'target', '--kb-name', 'Sample', '--dry-run')
    plan = result['compact']
    assert result['dry_run'] and plan['execution_supported'] is True
    assert plan['source_publication_id'] == old_head.active_publication_id
    assert {d['name'] for d in plan['documents']} == {'pages/page.html', 'pages/other.html', 'documents/info.pdf', 'standalone.md'}
    assert {d['name'] for d in plan['documents'] if not d['root_scoped']} == {'standalone.md'}
    assert plan['relation_count'] == 1
    assert not (root / store._kb('target')).exists()
    assert set(json.loads(state_path.read_text(encoding='utf-8'))['indices']) == set(before)
    with registry.connection() as db:
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='target'").fetchone() is None
    assert pub.get_head('source') == old_head
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state['partial'] = True
    state_path.write_text(json.dumps(state), encoding='utf-8')
    failed = run('compact', '--source-kb', 'source', '--kb', 'failed', expected=1)
    assert failed['status'] == 'failed' and failed['stage'] == 'build'
    assert pub.get_head('source') == old_head and pub.get_head('failed').active_publication_id is None
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state['partial'] = False
    state_path.write_text(json.dumps(state), encoding='utf-8')
    compacted = run('compact', '--source-kb', 'source', '--kb', 'target', '--kb-name', 'Sample')
    assert compacted['status'] == 'activated', compacted
    assert pub.get_head('source') == old_head
    target = pub.get_manifest('target', pub.get_head('target').active_publication_id)
    source = pub.get_manifest('source', old_head.active_publication_id)
    assert target.format == 'arp-publication-v2' and target.source_root_id != source.source_root_id
    from agentic_rag.registry.version_roots import lookup
    with registry.connection() as db:
        for entry in target.entries:
            expected = None if entry.document.source_locator == 'standalone.md' else target.source_root_id
            assert lookup(db, entry.version.ref) == expected
    assert {e.document.document_id for e in target.entries}.isdisjoint({e.document.document_id for e in source.entries})
    assert next(r for r in target.relations if r.target_locator == 'documents/info.pdf').status == 'resolved'
    assert {e.document.source_locator:e.derived_assets[0].ref.sha256 for e in target.entries} == {
        e.document.source_locator:e.derived_assets[0].ref.sha256 for e in source.entries}
    assert run('query', '--kb', 'target', '--text', 'second')['search']['total'] == 1
    page = site / 'pages' / 'page.html'
    page.write_text('<a href="../documents/info.pdf">updated PDF</a>', encoding='utf-8')
    updated = run('update', '--kb', 'target', '--source-root', str(site), '--file', str(page))
    assert updated['status'] == 'activated', updated
    assert pub.get_head('source') == old_head
    assert next(r for r in pub.get_manifest('target', pub.get_head('target').active_publication_id).relations
                if r.target_locator == 'documents/info.pdf').status == 'resolved'

def test_v1_root_compact_rejected_before_target_creation(production, http_state):
    import pytest
    from agentic_rag.compact_pending import compact_workflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from test_r2a8_production_pending import prepare
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep)
        pin = prepare(workflow, parent, 'legacy.md', b'# old C v1')
        workflow.build(pin)
        assert workflow.publish(pin).status == 'activated'
        head = pub.get_head('demo')
        manifest = pub.get_manifest('demo', head.active_publication_id)
        site = parent / 'legacy-site'
        site.mkdir()
        payload = b'<p>synthetic</p>'
        (site / 'page.html').write_bytes(payload)
        prep.pending.register('demo', expected_head=head, source_root=site, changes=[
            {'action': 'insert', 'name': 'page.html', 'source_sha256': digest(payload), 'processing_profile': 'html-text'}])
        with pytest.raises(ValueError, match='root-bound v1'):
            compact_workflow(workflow, 'demo', 'target', dry_run=True,
                             source_verifier=lambda *_: (manifest, None, None))
        assert pub.get_head('demo') == head
        with pub.registry.connection() as db:
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='target'").fetchone() is None
    finally:
        backend.close()


def test_production_compact_refuses_source_head_change_before_cas(production, http_state, monkeypatch):
    from agentic_rag.compact_pending import compact_workflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        root = parent / 'site'
        root.mkdir()
        source = root / 'index.html'
        source.write_text('<p>source</p>', encoding='utf-8')
        workflow = PendingPublicationWorkflow(prep, production_relations=True)
        assert execute_batch(workflow, kb_id='demo', action='insert',
                             selection=[DirectoryInput(source, 'index.html')], source_root=root)['status'] == 'activated'
        old = pub.get_head('demo')
        manifest = pub.get_manifest('demo', old.active_publication_id)
        source_target = backend.target(manifest, marker['namespace'])
        source_uuid = backend.index_uuid
        def verifier(kb_id, publication_id):
            selected = pub.get_manifest(kb_id, publication_id)
            proof = backend.inspect(selected, source_target, sealed=True, uuid=source_uuid)
            return selected, None, proof
        original_publish = PendingPublicationWorkflow.publish
        def race(self, pin, **kwargs):
            if pin.target.kb_id == 'copy':
                other = root / 'new.md'
                other.write_text('# later source', encoding='utf-8')
                change = execute_batch(self, kb_id='demo', action='insert',
                    selection=[DirectoryInput(other, 'new.md')], source_root=root)
                assert change['status'] == 'activated'
            return original_publish(self, pin, **kwargs)
        monkeypatch.setattr(PendingPublicationWorkflow, 'publish', race)
        result = compact_workflow(workflow, 'demo', 'copy', source_verifier=verifier)
        assert result['status'] == 'failed' and result['stage'] == 'publish', result
        assert 'source HEAD changed' in result['error']
        assert pub.get_head('copy').active_publication_id is None
        assert pub.get_head('demo').revision == old.revision + 1
    finally:
        backend.close()


def test_production_compact_rejects_wrong_root(production, http_state):
    import pytest
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.kb_lifecycle import create_kb
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        root = parent / 'site'
        root.mkdir()
        source = root / 'index.html'
        source.write_text('<p>source</p>', encoding='utf-8')
        workflow = PendingPublicationWorkflow(prep, production_relations=True)
        assert execute_batch(workflow, kb_id='demo', action='insert',
            selection=[DirectoryInput(source, 'index.html')], source_root=root)['status'] == 'activated'
        head = pub.get_head('demo')
        manifest = pub.get_manifest('demo', head.active_publication_id)
        create_kb(pub.registry, pub.store, kb_id='copy', namespace=marker['namespace'])
        other = parent / 'wrong'
        other.mkdir()
        from agentic_rag.registry import RegistryConflict
        with pytest.raises(RegistryConflict, match='root physical identity differs'):
            prep.pending._register_production_compact('copy', expected_head=pub.get_head('copy'),
                source_root=other, unscoped_names=[], source_head=head, manifest_sha256=manifest.sha256,
                changes=[{'action':'insert', 'name':'index.html', 'source_sha256':digest(source.read_bytes()),
                          'processing_profile':'html-text'}])
        assert pub.get_head('demo') == head and pub.get_head('copy').active_publication_id is None
        with pub.registry.connection() as db:
            assert db.execute("SELECT 1 FROM b1_source_roots WHERE kb_id='copy'").fetchone() is None
    finally:
        backend.close()
