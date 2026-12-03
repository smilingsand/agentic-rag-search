"""Narrow isolated proof of root-preserving B copy into a fresh KB."""
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.offline_rooted_compact import compact_rooted_b
from agentic_rag.compact_pending import compact_workflow
from agentic_rag.domain.contracts import KnowledgeBase
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import Registry
from agentic_rag.registry.pending import PendingService, current_snapshot
from test_m2_a_publication import forbid_network
from test_r2a3_pending_publication import MemoryIndex, wf
from test_m2_a_publication import platform
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


@pytest.fixture
def b_workflow(tmp_path_factory):
    root = tmp_path_factory.mktemp('q')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root)
    registry.initialize()
    backend = OfflineGenerationVerifier(store, MemoryIndex())
    pub = PublicationService.for_offline_tests(registry, store, backend)
    with registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='c', name='Original', status='active', config_revision='1'))
        repo.create_knowledge_base(KnowledgeBase(kb_id='other', name='Other', status='active', config_revision='1'))
    workflow = PendingPublicationWorkflow(PendingCPreparation(PendingService(pub, ttl_us=3_600_000_000)), experimental_relations=True)
    source_root = root / 'site'
    (source_root / 'nested').mkdir(parents=True)
    files = {'index.html': b'<a href="nested/page.md#top">next</a><a href="missing.md">missing</a>',
             'nested/page.md': b'# Original target\n[home](../index.html)'}
    for name, data in files.items():
        (source_root / name).write_bytes(data)
    changes = [{'action':'insert', 'name':name, 'source_sha256':digest(data),
                'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name, data in files.items()]
    cs = workflow.prep.pending.register('c', expected_head=pub.get_head('c'), changes=changes, source_root=source_root)
    workflow.prep.enable('c', cs)
    for name in files:
        ticket = workflow.prep.work_item('c', cs, name)
        workflow.prep.parse_item(workflow.prep.capture_source(ticket, source_root / name))
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'
    return workflow, source_root, files


def test_rooted_copy_rebuilds_v2_with_distinct_target_root(b_workflow):
    from agentic_rag.registry.version_roots import lookup
    from agentic_rag.sessions import SessionService
    from agentic_rag.query import QueryApplication
    workflow, root, originals = b_workflow
    before = workflow.pub.get_head('c')
    original = workflow.pub.get_manifest('c', before.active_publication_id)
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    pinned = QueryApplication.open(sessions, kb_id='c')
    # Copy verified immutable assets, not the subsequently edited input tree.
    (root / 'nested/page.md').write_bytes(b'# edited original input')
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'activated', result
    assert result['source_root_id'] != result['target_root_id']
    assert workflow.pub.get_head('c') == before
    after = current_snapshot(workflow.pub, 'copy')
    target = workflow.pub.get_manifest('copy', after.head.active_publication_id)
    assert target.format == 'arp-publication-v2'
    assert {e.document.source_locator:e.version.source_sha256 for e in target.entries} == {k:digest(v) for k,v in originals.items()}
    assert {r.status for r in target.relations} == {'resolved', 'missing'}
    assert {r.target_document_id for r in target.relations if r.status == 'resolved'}.isdisjoint({e.document.document_id for e in original.entries})
    with workflow.pub.registry.connection() as db:
        for entry in target.entries:
            assert lookup(db, entry.version.ref) == result['target_root_id']
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    assert pinned.status().state == 'active'
    assert workflow.pub.get_head('other').active_publication_id is None
    from agentic_rag.kb_lifecycle import rename_kb, resolve_kb_name
    registry, store = workflow.pub.registry, workflow.pub.store
    assert resolve_kb_name(registry, store, 'Original', mode='offline-test') == 'c'
    rename_kb(registry, store, kb_id='copy', name='Original', mode='offline-test')
    with pytest.raises(ValueError, match='ambiguous'):
        resolve_kb_name(registry, store, 'Original', mode='offline-test')
    rename_kb(registry, store, kb_id='c', name='Retired', mode='offline-test')
    assert resolve_kb_name(registry, store, 'Original', mode='offline-test') == 'copy'
    with pytest.raises(ValueError, match='Manifest v2'):
        compact_workflow(workflow, 'c', 'stillguarded')
    pinned.close()


def test_rooted_copy_failure_keeps_source_and_retry_needs_new_target(b_workflow, monkeypatch):
    workflow, _, _ = b_workflow
    head = workflow.pub.get_head('c')
    original = workflow.backend.io.write
    def fail(*args, **kwargs):
        raise RuntimeError('synthetic index interruption')
    monkeypatch.setattr(workflow.backend.io, 'write', fail)
    failed = compact_rooted_b(workflow, 'c', 'bad')
    assert failed['status'] == 'failed' and failed['stage'] == 'build'
    assert workflow.pub.get_head('c') == head
    assert workflow.pub.get_head('bad').active_publication_id is None
    monkeypatch.setattr(workflow.backend.io, 'write', original)
    with pytest.raises(ValueError, match='new KB'):
        compact_rooted_b(workflow, 'c', 'bad')
    retried = compact_rooted_b(workflow, 'c', 'retry')
    assert retried['status'] == 'activated', retried
    assert workflow.pub.get_head('c') == head


def test_public_compact_still_rejects_mixed_v2(wf, tmp_path, capsys):
    from tests.support.legacy_kb_admin import main
    from test_b3_atomic_v2 import stage
    flat = tmp_path / 'flat.md'
    flat.write_text('# independent C', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--file', str(flat)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'
    before = workflow.pub.get_head('c')
    with pytest.raises(ValueError, match='Manifest v2'):
        compact_workflow(workflow, 'c', 'copy')
    assert workflow.pub.get_head('c') == before
    with workflow.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='copy'").fetchone()


def test_rooted_copy_http_mock(production, http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from test_b3_atomic_v2 import stage
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        cs, _, _ = stage(prep, 'demo', parent / 'site')
        pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
        workflow.build(pin)
        assert workflow.publish(pin).status == 'activated'
        before = pub.get_head('demo')
        original_uuid = backend.index_uuid
        def verifier(kb_id, publication_id):
            manifest = pub.get_manifest(kb_id, publication_id)
            evidence = backend.inspect(manifest, pin.target, sealed=True, uuid=original_uuid)
            return manifest, None, evidence
        result = compact_rooted_b(workflow, 'demo', 'copy', source_verifier=verifier)
        assert result['status'] == 'activated', result
        assert result['target_root_id'] != result['source_root_id']
        assert pub.get_head('demo') == before
        manifest = pub.get_manifest('copy', pub.get_head('copy').active_publication_id)
        assert manifest.format == 'arp-publication-v2'
        assert {r.status for r in manifest.relations} == {'resolved','missing'}
    finally:
        backend.close()


def test_relation_mismatch_refuses_before_target_head(b_workflow, monkeypatch):
    import agentic_rag.offline_rooted_compact as experiment
    workflow, _, _ = b_workflow
    before = workflow.pub.get_head('c')
    actual = experiment.relation_signature
    def changed(manifest):
        rows = actual(manifest)
        return rows[:-1] if manifest.kb_id == 'copy' else rows
    monkeypatch.setattr(experiment, 'relation_signature', changed)
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'failed'
    assert 'candidate differs' in result['error']
    assert workflow.pub.get_head('copy').active_publication_id is None
    assert workflow.pub.get_head('c') == before
