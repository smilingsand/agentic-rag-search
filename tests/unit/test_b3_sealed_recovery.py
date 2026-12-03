"""Read-only recovery of sealed UUID-pinned candidates, synthetic only."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor

import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.publication.index_validation import IndexNotVerified
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.pending import PendingService
from test_b3_atomic_v2 import stage
from test_b3_candidate_links import ready
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf
from test_r2a8_production_pending import http_state
from test_r2a8_production_registry import production


def test_fake_sealed_recovery_rechecks_then_publishes(wf, tmp_path, monkeypatch):
    import agentic_rag.registry.candidate_links as links
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.seal
    def interrupted(*args):
        original(*args)
        raise RuntimeError('after seal')
    monkeypatch.setattr(workflow.backend.io, 'seal', interrupted)
    with pytest.raises(RuntimeError, match='after seal'):
        workflow.build(pin)
    monkeypatch.setattr(workflow.backend.io, 'seal', original)
    with workflow.pub.registry.connection() as db:
        row = db.execute('SELECT stage,index_uuid FROM pending_publications WHERE change_set_id=?', (cs,)).fetchone()
        assert row['stage'] == 'created' and row['index_uuid']
    before = deepcopy(workflow.backend.io.indices)
    compute = links.candidate_relations_locked
    def incomplete(*args):
        root, rows = compute(*args)
        return root, rows[:-1]
    monkeypatch.setattr(links, 'candidate_relations_locked', incomplete)
    with pytest.raises(RegistryConflict, match='relation selection changed'):
        workflow.recover_sealed_build(pin)
    assert workflow.backend.io.indices == before and workflow.pub.get_head('c').revision == 0
    monkeypatch.setattr(links, 'candidate_relations_locked', compute)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(workflow.recover_sealed_build, (pin, pin))) == [None, None]
    workflow.recover_sealed_build(pin)
    assert workflow.backend.io.indices == before and workflow.pub.get_head('c').revision == 0
    receipt = workflow.publish(pin)
    assert receipt.status == 'activated'
    assert workflow.recover_sealed_build(pin) == receipt


def test_fake_unsealed_partial_and_uuid_mismatch_refused(wf, tmp_path, monkeypatch):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.write
    def partial(target, uuid, docs):
        key = next(iter(docs))
        original(target, uuid, {key: docs[key]})
        raise RuntimeError('partial write')
    monkeypatch.setattr(workflow.backend.io, 'write', partial)
    with pytest.raises(RuntimeError, match='partial write'):
        workflow.build(pin)
    before = deepcopy(workflow.backend.io.indices)
    with pytest.raises(IndexNotVerified):
        workflow.recover_sealed_build(pin)
    assert workflow.backend.io.indices == before and workflow.pub.get_head('c').revision == 0
    data = workflow.backend.io.indices[pin.target.physical_index_name]
    data['sealed'] = True
    data['uuid'] = 'different-uuid'
    before = deepcopy(workflow.backend.io.indices)
    with pytest.raises(IndexNotVerified):
        workflow.recover_sealed_build(pin)
    assert workflow.backend.io.indices == before and workflow.pub.get_head('c').revision == 0


def test_sealed_recovery_refuses_changed_head(wf, tmp_path, monkeypatch):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    root = tmp_path / 'site'
    cs, _, _ = stage(workflow.prep, 'c', root)
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.seal
    def interrupted(*args):
        original(*args)
        raise RuntimeError('after seal')
    monkeypatch.setattr(workflow.backend.io, 'seal', interrupted)
    with pytest.raises(RuntimeError, match='after seal'):
        workflow.build(pin)
    monkeypatch.setattr(workflow.backend.io, 'seal', original)
    source = root / 'winner.md'
    source.write_text('# winner', encoding='utf-8')
    cs2 = workflow.prep.pending.register('c', expected_head=workflow.pub.get_head('c'), source_root=root, changes=[{
        'action': 'insert', 'name': source.name, 'source_sha256': digest(source.read_bytes()),
        'processing_profile': 'markdown'}])
    workflow.prep.enable('c', cs2)
    ready(workflow.prep, cs2, source.name, source)
    winner = workflow.prepare('c', cs2, build_candidate_spec(workflow.prep, 'c', cs2))
    workflow.build(winner)
    assert workflow.publish(winner).status == 'activated'
    before = deepcopy(workflow.backend.io.indices)
    with pytest.raises(RegistryConflict, match='Build base changed'):
        workflow.recover_sealed_build(pin)
    assert workflow.backend.io.indices == before
    assert workflow.pub.get_head('c').active_publication_id == winner.target.publication_id


def test_production_mock_reopens_sealed_uuid_and_recovers(production, http_state, monkeypatch):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
    cs, _, _ = stage(prep, 'demo', parent / 'site')
    pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
    original = backend.seal
    def interrupted(*args):
        original(*args)
        raise RuntimeError('after seal')
    monkeypatch.setattr(backend, 'seal', interrupted)
    with pytest.raises(RuntimeError, match='after seal'):
        workflow.build(pin)
    with pub.registry.connection() as db:
        row = db.execute('SELECT stage,index_uuid FROM pending_publications WHERE change_set_id=?', (cs,)).fetchone()
        assert row['stage'] == 'created' and row['index_uuid'] == state['indices'][pin.target.physical_index_name]['uuid']
    before = deepcopy(state['indices'])
    backend.close()
    reopened = PublicationService(pub.registry, pub.store)
    pending = PendingService.for_isolated_production(reopened, ttl_us=3_600_000_000,
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True)
    prep2 = PendingCPreparation(pending)
    backend2 = ProductionPendingBackend(prep2, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow2 = PendingPublicationWorkflow(prep2, experimental_relations=True)
        state['wrong_uuid'] = True
        with pytest.raises((ValueError, RuntimeError, IndexNotVerified)):
            workflow2.recover_sealed_build(pin)
        assert reopened.get_head('demo').revision == 0
        state['wrong_uuid'] = False
        state['tamper'] = True
        with pytest.raises((ValueError, RuntimeError, IndexNotVerified)):
            workflow2.recover_sealed_build(pin)
        assert reopened.get_head('demo').revision == 0
        state['tamper'] = False
        workflow2.recover_sealed_build(pin)
        workflow2.recover_sealed_build(pin)
        assert reopened.get_head('demo').revision == 0
        # Mock read counters are not persisted index content.
        for name in before:
            assert state['indices'][name]['docs'] == before[name]['docs']
            assert state['indices'][name]['uuid'] == before[name]['uuid']
            assert state['indices'][name]['blocked'] == before[name]['blocked']
        assert not any(method == 'DELETE' for method, _ in state['requests'])
        receipt = workflow2.publish(pin)
        assert receipt.status == 'activated'
        assert workflow2.recover_sealed_build(pin) == receipt
    finally:
        backend2.close()
