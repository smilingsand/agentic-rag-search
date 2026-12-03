"""B3-A bounded recovery: exclusive create only, synthetic backends."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.indexing.generation_http import M3AHTTPError
from agentic_rag.ingestion.pending_c import PendingCPreparation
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


def test_repeated_recovery_after_uncreated_index(wf, tmp_path, monkeypatch):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.create
    def fail(*args):
        raise RuntimeError('create interrupted')
    monkeypatch.setattr(workflow.backend.io, 'create', fail)
    with pytest.raises(RuntimeError, match='interrupted'):
        workflow.build(pin)
    with pytest.raises(RuntimeError, match='interrupted'):
        workflow.recover_uncreated_build(pin)
    assert workflow.pub.get_head('c').revision == 0
    monkeypatch.setattr(workflow.backend.io, 'create', original)
    workflow.recover_uncreated_build(pin)
    workflow.recover_uncreated_build(pin)
    assert workflow.pub.get_head('c').revision == 0
    receipt = workflow.publish(pin)
    assert receipt.status == 'activated'
    assert workflow.pub.get_head('c').revision == 1
    assert workflow.recover_uncreated_build(pin) == receipt


def test_existing_ambiguous_index_never_adopted_or_deleted(wf, tmp_path, monkeypatch):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.create
    def lost_response(*args):
        original(*args)
        raise RuntimeError('lost create response')
    monkeypatch.setattr(workflow.backend.io, 'create', lost_response)
    with pytest.raises(RuntimeError, match='lost create response'):
        workflow.build(pin)
    monkeypatch.setattr(workflow.backend.io, 'create', original)
    index = workflow.backend.io.indices[pin.target.physical_index_name]
    with pytest.raises(AssertionError):
        workflow.recover_uncreated_build(pin)
    assert workflow.backend.io.indices[pin.target.physical_index_name] == index
    assert workflow.pub.get_head('c').revision == 0
    with workflow.pub.registry.connection() as db:
        row = db.execute('SELECT stage,index_uuid FROM pending_publications WHERE change_set_id=?', (cs,)).fetchone()
        assert tuple(row) == ('building', None)


def test_recovery_racing_original_worker_uses_exclusive_create(wf, tmp_path, monkeypatch):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.create
    entered, release = Event(), Event()
    calls = []
    def delayed(*args):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(30)
        return original(*args)
    monkeypatch.setattr(workflow.backend.io, 'create', delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(workflow.build, pin)
        try:
            assert entered.wait(30)
            workflow.recover_uncreated_build(pin)
        finally:
            release.set()
        with pytest.raises(AssertionError):
            future.result(timeout=30)
    assert len(workflow.backend.io.indices) == 1
    assert workflow.pub.get_head('c').revision == 0
    assert workflow.publish(pin).status == 'activated'


def test_production_http_mock_recovery_before_create(production, http_state, monkeypatch):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        cs, _, _ = stage(prep, 'demo', parent / 'site')
        pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
        original = backend.create
        def fail(*args):
            raise RuntimeError('before network create')
        monkeypatch.setattr(backend, 'create', fail)
        with pytest.raises(RuntimeError, match='before network create'):
            workflow.build(pin)
        assert not state['indices'] and pub.get_head('demo').revision == 0
        monkeypatch.setattr(backend, 'create', original)
        workflow.recover_uncreated_build(pin)
        workflow.recover_uncreated_build(pin)
        assert pub.get_head('demo').revision == 0
        receipt = workflow.publish(pin)
        assert receipt.status == 'activated'
        assert workflow.recover_uncreated_build(pin) == receipt
    finally:
        backend.close()


def test_changed_head_blocks_recovery_before_index_creation(wf, tmp_path, monkeypatch):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    root = tmp_path / 'site'
    cs, _, _ = stage(workflow.prep, 'c', root)
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.backend.io.create
    def interrupt(*args):
        raise RuntimeError('before create')
    monkeypatch.setattr(workflow.backend.io, 'create', interrupt)
    with pytest.raises(RuntimeError, match='before create'):
        workflow.build(pin)
    monkeypatch.setattr(workflow.backend.io, 'create', original)
    extra = root / 'other.md'
    extra.write_text('# other candidate', encoding='utf-8')
    other = workflow.prep.pending.register('c', expected_head=workflow.pub.get_head('c'), source_root=root, changes=[{
        'action': 'insert', 'name': extra.name, 'source_sha256': digest(extra.read_bytes()), 'processing_profile': 'markdown'}])
    workflow.prep.enable('c', other)
    ready(workflow.prep, other, extra.name, extra)
    winner = workflow.prepare('c', other, build_candidate_spec(workflow.prep, 'c', other))
    workflow.build(winner)
    assert workflow.publish(winner).status == 'activated'
    head = workflow.pub.get_head('c')
    with pytest.raises(RegistryConflict, match='Build base changed'):
        workflow.recover_uncreated_build(pin)
    assert workflow.pub.get_head('c') == head
    assert pin.target.physical_index_name not in workflow.backend.io.indices


def test_production_mock_unknown_existing_index_not_adopted(production, http_state, monkeypatch):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
    cs, _, _ = stage(prep, 'demo', parent / 'site')
    pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
    original = backend.create
    def lost_response(*args):
        original(*args)
        raise RuntimeError('lost create response')
    monkeypatch.setattr(backend, 'create', lost_response)
    with pytest.raises(RuntimeError, match='lost create response'):
        workflow.build(pin)
    name = pin.target.physical_index_name
    before = dict(state['indices'][name])
    backend.close()
    reopened = PublicationService(pub.registry, pub.store)
    pending = PendingService.for_isolated_production(reopened, ttl_us=3_600_000_000,
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True)
    prep2 = PendingCPreparation(pending)
    backend2 = ProductionPendingBackend(prep2, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow2 = PendingPublicationWorkflow(prep2, experimental_relations=True)
        with pytest.raises(M3AHTTPError, match='unowned or existing index'):
            workflow2.recover_uncreated_build(pin)
        assert state['indices'][name] == before
        assert reopened.get_head('demo').revision == 0
    finally:
        backend2.close()


def test_production_mock_reopen_then_recover_absent_index(production, http_state, monkeypatch):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
    cs, _, _ = stage(prep, 'demo', parent / 'site')
    pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
    def interrupt(*args):
        raise RuntimeError('before create')
    monkeypatch.setattr(backend, 'create', interrupt)
    with pytest.raises(RuntimeError, match='before create'):
        workflow.build(pin)
    assert not state['indices'] and pub.get_head('demo').revision == 0
    backend.close()
    reopened = PublicationService(pub.registry, pub.store)
    pending = PendingService.for_isolated_production(reopened, ttl_us=3_600_000_000,
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True)
    prep2 = PendingCPreparation(pending)
    backend2 = ProductionPendingBackend(prep2, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow2 = PendingPublicationWorkflow(prep2, experimental_relations=True)
        workflow2.recover_uncreated_build(pin)
        assert reopened.get_head('demo').revision == 0
        receipt = workflow2.publish(pin)
        assert receipt.status == 'activated'
        assert workflow2.recover_uncreated_build(pin) == receipt
    finally:
        backend2.close()
