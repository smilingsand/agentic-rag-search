"""Only isolated SQLite, local synthetic assets and a conditional in-memory index."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import sqlite3
import time
from uuid import uuid4

import pytest

from agentic_rag.domain.contracts import ActivationRequest, ContractError, KnowledgeBase
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.publication.index_validation import IndexNotVerified
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.publication.service import IdempotencyConflict, PublicationService
from agentic_rag.query import QueryApplication
from agentic_rag.registry import RegistryConflict, pending_publication_schema as migration
from agentic_rag.registry.pending import PendingService, current_snapshot
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network, platform
from test_r2a2_pending_c import batch, content, dump, finish


class MemoryIndex:
    cluster_uuid = 'isolated-cluster'

    def __init__(self):
        self.indices = {}

    def create(self, target, mapping):
        assert target.cluster_uuid == self.cluster_uuid
        key = target.physical_index_name
        assert key not in self.indices
        uuid = uuid4().hex
        self.indices[key] = dict(target=target.model_dump(), mapping=deepcopy(mapping), uuid=uuid,
                                 sealed=False, documents={}, errors=[])
        return uuid

    def _mutable(self, target, uuid):
        data = self.indices[target.physical_index_name]
        assert data['target'] == target.model_dump() and target.cluster_uuid == self.cluster_uuid
        assert not data['sealed'] and data['uuid'] == uuid
        return data

    def write(self, target, uuid, documents):
        self._mutable(target, uuid)['documents'] = deepcopy(documents)

    def seal(self, target, uuid):
        self._mutable(target, uuid)['sealed'] = True

    def read(self, target):
        return deepcopy(self.indices[target.physical_index_name])


@pytest.fixture
def wf(platform):
    backend = OfflineGenerationVerifier(platform.store, MemoryIndex())
    pub = PublicationService.for_offline_tests(platform.registry, platform.store, backend)
    with platform.registry.transaction() as repo:
        for kb in ('c', 'other'):
            repo.create_knowledge_base(KnowledgeBase(kb_id=kb, name=kb, status='active', config_revision='1'))
    return PendingPublicationWorkflow(PendingCPreparation(PendingService(pub, ttl_us=3_600_000_000)))


def prepared(wf, path, value=b'# synthetic'):
    cs = batch(wf.prep, [content(path.name, value)])
    finish(wf.prep, cs, path, value)
    spec = build_candidate_spec(wf.prep, 'c', cs)
    pin = wf.prepare('c', cs, spec)
    assert wf.prepare('c', cs, spec) == pin
    return pin


def test_mixed_publish_and_pinned_query(wf, platform, tmp_path):
    p = wf.prep
    names = ('edit.md', 'drop.md', 'keep.md')
    cs = batch(p, [content(n, n.encode()) for n in names])
    for name in names:
        finish(p, cs, tmp_path/name, name.encode())
    base_spec = build_candidate_spec(p, 'c', cs)
    pin = wf.prepare('c', cs, base_spec)
    with pytest.raises(RegistryConflict, match='READY'):
        wf.publish(pin)
    wf.build(pin)
    wf.build(pin)
    assert wf.publish(pin).head.revision == 1
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, wf.backend)
    old = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    docs = {e.document.source_locator:e for e in base_spec.entries}
    def old_item(name, action):
        e = docs[name]
        return dict(action=action, name=name, expected=dict(version=e.version.ref, revision_id=e.revision.revision_id))
    bad = batch(p, [content('bad.md', b' ')])
    with pytest.raises((ContractError, ValueError)):
        finish(p, bad, tmp_path/'bad.md', b' ')
    new = b'# replacement'
    cs = batch(p, [dict(**old_item('edit.md', 'update'), source_sha256=digest(new), processing_profile='markdown'),
                old_item('drop.md', 'delete'), content('new.md', b'new')])
    finish(p, cs, tmp_path/'edit.md', new)
    finish(p, cs, tmp_path/'new.md', b'new')
    p.parse_item(p.work_item('c', cs, 'drop.md'))
    spec = build_candidate_spec(p, 'c', cs)
    with pytest.raises(RegistryConflict):
        wf.prepare('c', cs, spec.model_copy(update={'entries':spec.entries[:-1]}))
    second = wf.prepare('c', cs, spec)
    wf.build(second)
    assert current_snapshot(wf.pub, 'c').head.active_publication_id == pin.target.publication_id
    with pytest.raises((ContractError, sqlite3.DatabaseError, ValueError)):
        wf.pub.activate(ActivationRequest(kb_id='c', candidate_publication_id=second.target.publication_id,
            operation_id='bypass', expected_publication_id=pin.target.publication_id, expected_revision=1))
    assert wf.publish(second).head.revision == 2
    fresh = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    doc_id = docs['edit.md'].document.document_id
    original = old.repository.get_markdown(doc_id)
    replacement = fresh.repository.get_markdown(doc_id)
    assert 'edit.md' in original.text and 'replacement' in replacement.text
    updated = next(entry for entry in spec.entries if entry.document.document_id == doc_id)
    for read, entry, frozen in ((original, docs['edit.md'], pin), (replacement, updated, second)):
        ref = read.document_reference
        assert ref.source_sha256 == entry.version.source_sha256
        assert read.artifact_sha256 == entry.units[0].ref.content_asset.sha256
        assert ref.published.unit == entry.units[0].ref
        assert (ref.published.publication_id, ref.published.generation_id, ref.published.manifest_sha256) == (
            frozen.target.publication_id, frozen.target.generation_id, frozen.target.manifest_sha256)
    assert wf.prepare('c', cs, spec) == second
    assert old.repository.get_markdown(docs['drop.md'].document.document_id).text
    assert {d['source_locator'] for d in current_snapshot(wf.pub, 'c').documents} == {'edit.md', 'keep.md', 'new.md'}
    with platform.registry.connection() as db:
        life = db.execute('SELECT activated_head_revision,activated_at_us,superseded_at_us FROM publication_lifecycle '
                        'WHERE kb_id=? ORDER BY activated_head_revision', ('c',)).fetchall()
        assert life[0][0] == 1 and life[1][0] == 2 and 0 < life[0][1] <= life[0][2] == life[1][1] and life[1][2] is None
        assert db.execute('SELECT SUM(reservation_held) FROM change_items WHERE change_set_id=?', (cs,)).fetchone()[0] == 0
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    fresh.close()
    old.close()


@pytest.mark.parametrize('damage', ['source', 'derived', 'uuid', 'cluster', 'index', 'mapping', 'seal', 'namespace', 'manifest', 'errors'])
def test_fresh_publish_refuses_damage(wf, platform, tmp_path, damage):
    first = prepared(wf, tmp_path/'base.md')
    wf.build(first)
    active = wf.publish(first).head
    pin = prepared(wf, tmp_path/'extra.md', b'extra')
    wf.build(pin)
    m = wf.pub.get_manifest('c', pin.target.publication_id)
    entry = next(e for e in m.entries if e.document.source_locator == 'extra.md')
    io = wf.backend.io
    observed = io.indices[pin.target.physical_index_name]
    if damage in ('source', 'derived', 'manifest'):
        ref = {'source':entry.version.source_asset, 'derived':entry.units[0].ref.content_asset,
             'manifest':wf.pub.get_publication('c', m.publication_id).manifest}[damage]
        (platform.store.root/ref.storage_ref).write_bytes(b'changed')
    elif damage == 'cluster':
        io.cluster_uuid = 'changed-cluster'
    elif damage == 'index':
        next(iter(observed['documents'].values()))['text'] = 'substituted'
    elif damage == 'errors':
        observed['errors'] = ['incomplete readback']
    elif damage == 'namespace':
        observed['target']['namespace'] = 'foreign'
    else:
        observed[{'mapping':'mapping', 'uuid':'uuid', 'seal':'sealed'}[damage]] = {'mapping':{}, 'uuid':'replacement', 'seal':False}[damage]
    with pytest.raises((ContractError, ValueError, OSError)):
        wf.publish(pin)
    assert wf.pub.get_head('c') == active and wf.pub.get_operation(pin.operation_id) is None


def test_two_candidates_one_head_and_idempotent_receipts(wf, platform, tmp_path):
    pins = [prepared(wf, tmp_path/name) for name in ('a.md', 'b.md')]
    for pin in pins:
        wf.build(pin)
    with ThreadPoolExecutor(max_workers=2) as workers:
        results = list(workers.map(wf.publish, pins))
    assert {r.status for r in results} == {'activated', 'conflict'}
    assert results[0].head == results[1].head and results[0].head.revision == 1
    for pin, result in zip(pins, results):
        assert wf.publish(pin) == result
        with pytest.raises(IdempotencyConflict):
            wf.publish(pin.model_copy(update={'request_sha256':'a' * 64}))
        with pytest.raises((IdempotencyConflict, RegistryConflict)):
            wf.publish(pin.model_copy(update={'target':pin.target.model_copy(update={'kb_id':'other'})}))
    with platform.registry.connection() as db:
        assert not db.execute('SELECT 1 FROM change_items WHERE reservation_held=1').fetchall()
        assert sorted(r[0] for r in db.execute('SELECT state FROM change_sets')) == ['committed', 'conflict']


def test_commit_rollback_lost_response_and_reopen(wf, platform, tmp_path):
    pin = prepared(wf, tmp_path/'lost.md')
    wf.build(pin)
    before = dump(platform)
    def fail_at(wanted):
        def fault(actual):
            if actual == wanted:
                raise RuntimeError(wanted)
        return fault
    with pytest.raises(RuntimeError, match='before_commit'):
        wf.publish(pin, _fault=fail_at('before_commit'))
    assert dump(platform) == before
    with pytest.raises(RuntimeError, match='after_commit'):
        wf.publish(pin, _fault=fail_at('after_commit'))
    pub = PublicationService.for_offline_tests(platform.registry, platform.store, wf.backend)
    reopened = PendingPublicationWorkflow(PendingCPreparation(PendingService(pub, ttl_us=10**9)))
    latest = prepared(reopened, tmp_path/'later.md')
    reopened.build(latest)
    assert reopened.publish(latest).head.revision == 2
    receipt = reopened.publish(pin)
    assert receipt.head.revision == 1 and receipt.head.active_publication_id == pin.target.publication_id
    assert pub.get_head('c').revision == 2


@pytest.mark.parametrize('stop', ['cancel', 'expire', 'disabled'])
def test_frozen_reservations_and_late_publish(wf, platform, tmp_path, monkeypatch, stop):
    pin = prepared(wf, tmp_path/'same.md')
    wf.build(pin)
    with pytest.raises(RegistryConflict):
        batch(wf.prep, [content('SAME.md', b'other')])
    with platform.registry.connection() as db:
        deadline = db.execute('SELECT expires_at_us FROM change_sets WHERE change_set_id=?', (pin.change_set_id,)).fetchone()[0]
    if stop == 'disabled':
        with platform.registry.connection() as db:
            db.execute("UPDATE knowledge_bases SET status='disabled' WHERE kb_id='c'")
    elif stop == 'expire':
        monkeypatch.setattr(time, 'time_ns', lambda:deadline * 1000)
    else:
        wf.prep.pending.cancel('c', pin.change_set_id, expected_revision=pin.frozen_revision)
    with pytest.raises(RegistryConflict):
        wf.publish(pin)
    if stop == 'expire':
        wf.prep.pending.cancel('c', pin.change_set_id, expected_revision=pin.frozen_revision)
    if stop != 'disabled':
        with platform.registry.connection() as db:
            assert db.execute('SELECT reservation_held FROM change_items').fetchone()[0] == 0
    assert wf.pub.get_head('c').revision == 0


def test_partial_index_preserves_target_no_implicit_retry(wf, platform, tmp_path, monkeypatch):
    pin = prepared(wf, tmp_path/'uncertain.md')
    def lost(target, uuid, documents):
        wf.backend.io.indices[target.physical_index_name]['documents'] = deepcopy(documents)
        raise OSError('lost write response')
    monkeypatch.setattr(wf.backend.io, 'write', lost)
    with pytest.raises(OSError, match='lost write'):
        wf.build(pin)
    record = wf.backend.io.read(pin.target)
    assert record['documents'] and not record['sealed']
    with platform.registry.connection() as db:
        assert tuple(db.execute('SELECT stage,index_uuid FROM pending_publications').fetchone()) == ('created', record['uuid'])
        assert db.execute('SELECT COUNT(*) FROM publication_validations').fetchone()[0] == 0
    with pytest.raises(RegistryConflict):
        wf.build(pin)
    with pytest.raises(RegistryConflict):
        wf.publish(pin)
    assert wf.pub.get_head('c').revision == 0


def test_extension_rollback_and_production_denial(wf, platform):
    cs = batch(wf.prep, [content('staged.md', b'x')])
    before = dump(platform)
    with wf.prep.pending._writer('c', cs) as (db, _):
        db.set_authorizer(lambda op, name, *_:sqlite3.SQLITE_DENY if
            (op, name) == (sqlite3.SQLITE_INSERT, 'pending_publication_migration') else sqlite3.SQLITE_OK)
        with pytest.raises(sqlite3.DatabaseError):
            migration.install(db)
        db.set_authorizer(None)
        assert tuple(db.iterdump()) == before
    with wf.prep.pending._writer('c', cs) as (db, _):
        migration.install(db)
        after = tuple(db.iterdump())
        migration.install(db)
        assert tuple(db.iterdump()) == after
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
        assert migration.CHECKSUM == '55d2642cd0aba7871fb0acc51654641e87e6879339ac061b1ae4221dcd266f4b'
        assert tuple(db.execute('SELECT * FROM pending_publication_migration').fetchone()) == (
            2, migration.previous.EXTENSION_SHA256, migration.CHECKSUM)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    prod = PublicationService(platform.registry, platform.store)
    with pytest.raises(RegistryConflict, match='offline-test'):
        PendingPublicationWorkflow(PendingCPreparation(PendingService(prod, ttl_us=10**9)))


def test_nested_baseline_locators_survive_full_publish(wf, platform, tmp_path):
    from agentic_rag.domain.contracts import Document
    from agentic_rag.ingestion.c_pipeline import register_c_document
    from agentic_rag.indexing.generation_documents import index_spec, materialize
    from test_m2_a_publication import index, request, select
    entries = []
    for name in ('hr', 'support'):
        doc = Document(kb_id='c', document_id=name, source_locator=name + '/guide.md', source_base=name + '/')
        entries.append(register_c_document(platform, document=doc, version_id='v1', revision_id='r1',
                       source=name.encode(), extension='md').registered)
    _, gen = index(wf.pub)
    wf.pub.prepare(kb_id='c', publication_id='baseline', generation_id=gen.generation_id,
                   expected_head=wf.pub.get_head('c'), selections=[select(i) for i in entries])
    base = wf.pub.get_manifest('c', 'baseline')
    with platform.registry.connection() as db:
        namespace = db.execute('SELECT namespace FROM publication_environment').fetchone()[0]
    io = wf.backend.io
    target = wf.backend.target(base, namespace)
    uuid = io.create(target, index_spec(base.definition.schema_version))
    io.write(target, uuid, materialize(wf.pub, kb_id='c', publication_id='baseline', generation_id=gen.generation_id))
    io.seal(target, uuid)
    wf.pub.validate('c', 'baseline')
    wf.pub.activate(request(base, 'baseline-operation'))
    pin = prepared(wf, tmp_path/'new.md')
    wf.build(pin)
    wf.publish(pin)
    snapshot = current_snapshot(wf.pub, 'c')
    assert {(r['document_id'], r['source_locator'], r['source_base']) for r in snapshot.documents
            if r['document_id'] in ('hr', 'support')} == {('hr', 'hr/guide.md', 'hr/'), ('support', 'support/guide.md', 'support/')}


def test_unready_batch_cannot_freeze_or_reserve_generation(wf, platform, tmp_path):
    cs = batch(wf.prep, [content('a.md', b'a'), content('b.md', b' ')])
    finish(wf.prep, cs, tmp_path/'a.md', b'a')
    other = batch(wf.prep, [content('other.md', b'x')])
    finish(wf.prep, other, tmp_path/'other.md', b'x')
    partial = build_candidate_spec(wf.prep, 'c', other).model_copy(update={'change_set_id':cs})
    for failed in (False, True):
        if failed:
            with pytest.raises((ContractError, ValueError)):
                finish(wf.prep, cs, tmp_path/'b.md', b' ')
        before = dump(platform)
        with pytest.raises(RegistryConflict, match='ready'):
            wf.prepare('c', cs, partial)
        assert dump(platform) == before


def test_schema_drift_refused_after_ready(wf, platform, tmp_path):
    from agentic_rag.registry.migrations import RegistrySchemaError
    pin = prepared(wf, tmp_path/'drift.md')
    wf.build(pin)
    with platform.registry.connection() as db:
        db.execute('CREATE TRIGGER unrecognized AFTER UPDATE ON pending_publications BEGIN SELECT 1; END')
    before = dump(platform)
    with pytest.raises(RegistrySchemaError):
        wf.publish(pin)
    assert dump(platform) == before


def test_expiry_at_commit_rolls_back_receipt_and_names(wf, platform, tmp_path, monkeypatch):
    pin = prepared(wf, tmp_path/'clock.md')
    wf.build(pin)
    before = dump(platform)
    with platform.registry.connection() as db:
        deadline = db.execute('SELECT expires_at_us FROM change_sets').fetchone()[0]

    def cross_deadline(point):
        if point == 'before_commit':
            monkeypatch.setattr(time, 'time_ns', lambda: deadline * 1000)

    with pytest.raises(RegistryConflict, match='expired'):
        wf.publish(pin, _fault=cross_deadline)
    assert dump(platform) == before


def test_cas_recomputes_graph_after_external_proof(wf, platform, tmp_path, monkeypatch):
    from contextlib import contextmanager
    pin = prepared(wf, tmp_path/'before.md')
    wf.build(pin)
    writer = wf._write

    @contextmanager
    def change_before_lock(kb_id, change_set_id):
        with platform.registry.connection() as db:
            db.execute("UPDATE documents SET source_locator='after.md' WHERE kb_id=? AND source_locator='before.md'",
                       (kb_id,))
        with writer(kb_id, change_set_id) as repo:
            yield repo

    monkeypatch.setattr(wf, '_write', change_before_lock)
    with pytest.raises(RegistryConflict, match='identity'):
        wf.publish(pin)
    assert wf.pub.get_head('c').revision == 0 and wf.pub.get_operation(pin.operation_id) is None
    with platform.registry.connection() as db:
        assert db.execute('SELECT stage FROM pending_publications').fetchone()[0] == 'ready'
        assert db.execute('SELECT reservation_held FROM change_items').fetchone()[0] == 1


def test_clock_rollback_above_creation_time_refuses_activation(wf, platform, tmp_path, monkeypatch):
    pin = prepared(wf, tmp_path/'watermark.md')
    wf.build(pin)
    with platform.registry.connection() as db:
        last = db.execute('SELECT last_seen FROM session_clock').fetchone()[0]
        assert last > db.execute('SELECT created_at_us FROM change_sets').fetchone()[0]
    before = dump(platform)
    monkeypatch.setattr(time, 'time_ns', lambda: (last - 1) * 1000)
    with pytest.raises(RegistryConflict, match='watermark'):
        wf.publish(pin)
    assert dump(platform) == before


def test_open_batch_cannot_adopt_preexisting_generation(wf, platform, tmp_path, monkeypatch):
    from agentic_rag.publication.manifest import PublicationManifest
    cs = batch(wf.prep, [content('claim.md', b'claim')])
    finish(wf.prep, cs, tmp_path/'claim.md', b'claim')
    spec = build_candidate_spec(wf.prep, 'c', cs)
    original = platform.store.put_derived

    def reserve_target(kb_id, asset_id, kind, data):
        manifest = PublicationManifest.from_bytes(data)
        wf.pub.register_index(manifest.definition, manifest.generation)
        return original(kb_id, asset_id, kind, data)

    monkeypatch.setattr(platform.store, 'put_derived', reserve_target)
    with pytest.raises(RegistryConflict, match='already claimed'):
        wf.prepare('c', cs, spec)
    with platform.registry.connection() as db:
        assert db.execute('SELECT state FROM change_sets').fetchone()[0] == 'open'
        assert db.execute('SELECT COUNT(*) FROM publications').fetchone()[0] == 0
        assert db.execute('SELECT COUNT(*) FROM index_generations').fetchone()[0] == 1
        assert db.execute('SELECT reservation_held FROM change_items').fetchone()[0] == 1
