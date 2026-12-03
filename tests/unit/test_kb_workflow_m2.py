"""Full KB candidate tests: isolated M1/M2 and hermetic fake index only."""
import copy
import pytest
from agentic_rag.assets import AssetStore, AssetIntegrityError
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration, ActivationRequest
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import collect_full_kb, assert_candidate_current, CandidateSelectionError
from agentic_rag.kb_workflow import prepare_index_candidate, build_and_validate_offline, publish_offline, resolve_ready_offline_candidate, read_offline_activation_receipt, resolve_persisted_offline_candidate, start_offline_workflow, resume_offline_index, resume_offline_publish
from agentic_rag.indexing.generation_documents import materialize
from agentic_rag.publication import PublicationService, IndexEvidence, IndexNotVerified, physical_index_name
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry import Registry, RegistryConflict


class FakeExactIndex:
    def __init__(self):
        self.docs = None
        self.service = None
        self.created = set()
    def build(self, manifest):
        name = manifest.generation.physical_index_name
        if name in self.created:
            raise IndexNotVerified('Fake physical index collision')
        self.created.add(name)
        self.docs = materialize(self.service, kb_id=manifest.kb_id,
                                publication_id=manifest.publication_id, generation_id=manifest.generation.generation_id)
    def validate(self, manifest, namespace):
        expected = materialize(self.service, kb_id=manifest.kb_id,
                               publication_id=manifest.publication_id, generation_id=manifest.generation.generation_id)
        if self.docs is None or self.docs != expected:
            raise IndexNotVerified('Fake index exact document mismatch')
        identity = dict(definition=manifest.definition.model_dump(), generation=manifest.generation.model_dump())
        return IndexEvidence(environment='offline-test', namespace=namespace, backend_id='fake-exact',
            backend_revision=digest(canonical(self.docs)), kb_id=manifest.kb_id, publication_id=manifest.publication_id,
            generation_id=manifest.generation.generation_id, physical_index_name=manifest.generation.physical_index_name,
            manifest_sha256=manifest.sha256, generation_sha256=digest(canonical(identity)), unit_set_sha256=manifest.unit_set_sha256)


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError('network forbidden in synthetic M2 tests')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)


@pytest.fixture
def platform(tmp_path_factory):
    root = tmp_path_factory.mktemp('v')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('a', 'manifest-' + '0' * 64, 'publication_manifest', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    return DocumentPersistence(registry, store)


def add(p, kb, doc, version='v1', previous=None):
    return register_c_document(p, document=Document(kb_id=kb, document_id=doc, source_locator=doc+'.md'),
        version_id=version, revision_id='r1', source=f'# {doc} {version}'.encode(), extension='md',
        create_kb=KnowledgeBase(kb_id=kb, name=kb, status='active', config_revision='1'),
        previous_version_id=previous)


def definition_generation(kb, number=1):
    definition = IndexDefinition(kb_id=kb, index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    generation = IndexGeneration(kb_id=kb, generation_id=f'g{number}', index_definition_id='bm25',
        schema_version='s1', generation_number=number, physical_index_name=physical_index_name(definition, number))
    return definition, generation


def offline(platform):
    fake = FakeExactIndex()
    service = PublicationService.for_offline_tests(platform.registry, platform.store, fake)
    fake.service = service
    return service, fake


def test_full_kb_manifest_fake_exact_and_cas(platform):
    add(platform, 'a', 'first')
    add(platform, 'a', 'second')
    add(platform, 'a', 'first', 'v2', 'v1')
    add(platform, 'b', 'other')
    service, fake = offline(platform)
    before = service.get_head('a')
    definition, generation = definition_generation('a')
    manifest = prepare_index_candidate(service, definition=definition, generation=generation,
                                         publication_id='p1', expected_head=before)
    assert service.get_head('a') == before
    assert [(e.version.ref.document_id, e.version.ref.version_id) for e in manifest.entries] == [('first','v2'), ('second','v1')]
    assert len(collect_full_kb(service, 'b')) == 1
    assert len(materialize(service, kb_id='a', publication_id='p1', generation_id='g1')) == 2
    with pytest.raises(IndexNotVerified):
        service.validate('a', 'p1')
    fake.build(manifest)
    missing = copy.deepcopy(fake.docs)
    fake.docs.pop(next(iter(fake.docs)))
    with pytest.raises(IndexNotVerified):
        service.validate('a', 'p1')
    fake.docs = copy.deepcopy(missing)
    next(iter(fake.docs.values()))['asset_sha256'] = '0' * 64
    with pytest.raises(IndexNotVerified):
        service.validate('a', 'p1')
    fake.docs = missing
    assert_candidate_current(service, manifest)
    assert service.validate('a', 'p1').status == 'ready'  # offline-test only
    request = ActivationRequest(kb_id='a', candidate_publication_id='p1', operation_id='op1',
        expected_publication_id=before.active_publication_id, expected_revision=before.revision)
    first = service.activate(request)
    assert first.status == 'activated' and service.activate(request) == first
    assert service.get_head('b').active_publication_id is None
    definition2, generation2 = definition_generation('a', 2)
    stale = prepare_index_candidate(service, definition=definition2, generation=generation2,
                                      publication_id='p2', expected_head=before)
    fake.build(stale)
    service.validate('a', 'p2')
    conflict = service.activate(ActivationRequest(kb_id='a', candidate_publication_id='p2', operation_id='op2',
        expected_publication_id=before.active_publication_id, expected_revision=before.revision))
    assert conflict.status == 'conflict'
    assert service.get_head('a').active_publication_id == 'p1'
    add(platform, 'a', 'third')
    with pytest.raises(RegistryConflict):
        assert_candidate_current(service, manifest)


def test_full_kb_rejects_unparsed_document(platform):
    add(platform, 'a', 'first')
    platform.register_document_source(Document(kb_id='a', document_id='pending', source_locator='pending.md'), 'v1', b'raw')
    service, _ = offline(platform)
    with pytest.raises(CandidateSelectionError):
        collect_full_kb(service, 'a')
    assert service.get_head('a').active_publication_id is None


def test_full_kb_source_tamper_fails(platform):
    item = add(platform, 'a', 'first').registered
    service, _ = offline(platform)
    path = platform.store.root.joinpath(*item.version.source_asset.storage_ref.split('/'))
    path.write_bytes(b'tampered synthetic source')
    with pytest.raises(AssetIntegrityError):
        collect_full_kb(service, 'a')
    assert service.get_head('a').active_publication_id is None


def test_multiple_processing_revisions_fail_closed(platform):
    add(platform, 'a', 'first')
    register_c_document(platform, document=Document(kb_id='a', document_id='first', source_locator='first.md'),
        version_id='v1', revision_id='r2', source=b'# first v1', extension='md')
    service, _ = offline(platform)
    with pytest.raises(CandidateSelectionError, match='exactly one'):
        collect_full_kb(service, 'a')
    assert service.get_head('a').active_publication_id is None


def test_offline_index_validate_publish_and_replay(platform):
    add(platform, 'a', 'first')
    add(platform, 'a', 'second')
    service, fake = offline(platform)
    before = service.get_head('a')
    definition, generation = definition_generation('a')
    manifest, publication = build_and_validate_offline(service, fake, definition=definition,
        generation=generation, publication_id='p1', expected_head=before)
    assert publication.status == 'ready'  # explicitly offline-test only
    assert len(fake.docs) == 2
    with pytest.raises(IndexNotVerified, match='collision'):
        fake.build(manifest)
    assert service.get_head('a') == before
    result = publish_offline(service, kb_id='a', publication_id=manifest.publication_id,
                             operation_id='guarded-op', expected_head=before)
    assert result.status == 'activated'
    assert publish_offline(service, kb_id='a', publication_id='p1', operation_id='guarded-op', expected_head=before) == result
    with pytest.raises(Exception, match='operation_id'):
        service.activate(ActivationRequest(kb_id='a', candidate_publication_id='p1', operation_id='guarded-op',
            expected_revision=before.revision, expected_publication_id=before.active_publication_id))


def test_full_kb_check_occurs_inside_activation_transaction(platform):
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    before = service.get_head('a')
    definition, generation = definition_generation('a')
    manifest, publication = build_and_validate_offline(service, fake, definition=definition,
        generation=generation, publication_id='p1', expected_head=before)
    request = ActivationRequest(kb_id='a', candidate_publication_id='p1', operation_id='stale-op',
        expected_revision=before.revision, expected_publication_id=before.active_publication_id)
    def insert_between_verification_and_cas(stage):
        if stage == 'before_transaction':
            add(platform, 'a', 'newer')
    with pytest.raises(RegistryConflict, match='complete current KB'):
        service.activate(request, require_full_kb=True, _fault=insert_between_verification_and_cas)
    assert service.get_head('a') == before
    assert service.get_operation('stale-op') is None


def test_offline_backend_capability_rejects_unbound_or_production(platform):
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    before = service.get_head('a')
    definition, generation = definition_generation('a')
    with pytest.raises(ValueError, match='offline-test'):
        build_and_validate_offline(service, FakeExactIndex(), definition=definition, generation=generation,
                                   publication_id='p1', expected_head=before)
    production = PublicationService(platform.registry, platform.store)
    with pytest.raises(ValueError, match='offline-test'):
        publish_offline(production, kb_id='a', publication_id='p1', operation_id='x', expected_head=before)
    assert service.get_head('a') == before


def test_explicit_offline_candidate_resume(platform):
    from agentic_rag.registry import RegistryNotFound
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    before = service.get_head('a')
    definition, generation = definition_generation('a')
    manifest = prepare_index_candidate(service, definition=definition, generation=generation,
                                       publication_id='p1', expected_head=before)
    with pytest.raises(IndexNotVerified):
        resolve_ready_offline_candidate(service, kb_id='a', publication_id='p1')
    with pytest.raises(ValueError, match='explicit'):
        resolve_ready_offline_candidate(service, kb_id='a', publication_id='')
    fake.build(manifest)
    service.validate('a', 'p1')
    selected, head = resolve_ready_offline_candidate(service, kb_id='a', publication_id='p1')
    assert selected == manifest and head == before
    with pytest.raises(RegistryNotFound):
        resolve_ready_offline_candidate(service, kb_id='wrong', publication_id='p1')
    activated = publish_offline(service, kb_id='a', publication_id='p1', operation_id='resume-op', expected_head=head)
    assert read_offline_activation_receipt(service, kb_id='a', publication_id='p1', operation_id='resume-op') == activated
    with pytest.raises(ValueError, match='matching'):
        read_offline_activation_receipt(service, kb_id='wrong', publication_id='p1', operation_id='resume-op')
    with pytest.raises(ValueError, match='matching'):
        read_offline_activation_receipt(service, kb_id='a', publication_id='p1', operation_id='missing')
    with pytest.raises(ValueError, match='stale or already active'):
        resolve_ready_offline_candidate(service, kb_id='a', publication_id='p1')


def test_persisted_candidate_explicit_pin_after_reopen(platform):
    from agentic_rag.registry import RegistryNotFound
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    before = service.get_head('a')
    definition, generation = definition_generation('a')
    manifest = prepare_index_candidate(service, definition=definition, generation=generation,
                                       publication_id='token1', expected_head=before)
    reopened_registry = Registry(platform.registry.path)
    reopened_store = AssetStore(platform.store.root)
    reopened = PublicationService.for_offline_tests(reopened_registry, reopened_store, fake)
    fake.service = reopened
    pinned = resolve_persisted_offline_candidate(reopened, kb_id='a', workflow_id='token1',
        expected_generation_id='g1', expected_manifest_sha256=manifest.sha256)
    assert pinned['status'] == 'preparing' and pinned['manifest_sha256'] == manifest.sha256
    assert pinned['generation_id'] == 'g1' and pinned['expected_head']['revision'] == 0
    with pytest.raises(ValueError, match='Generation'):
        resolve_persisted_offline_candidate(reopened, kb_id='a', workflow_id='token1', expected_generation_id='g2')
    with pytest.raises(ValueError, match='Manifest'):
        resolve_persisted_offline_candidate(reopened, kb_id='a', workflow_id='token1', expected_manifest_sha256='0' * 64)
    with pytest.raises(RegistryNotFound):
        resolve_persisted_offline_candidate(reopened, kb_id='wrong', workflow_id='token1')
    with pytest.raises(RegistryNotFound):
        resolve_persisted_offline_candidate(reopened, kb_id='a', workflow_id='missing')
    fake.build(manifest)
    reopened.validate('a', 'token1')
    assert resolve_persisted_offline_candidate(reopened, kb_id='a', workflow_id='token1')['status'] == 'ready'
    add(platform, 'a', 'new')
    with pytest.raises(RegistryConflict):
        resolve_persisted_offline_candidate(reopened, kb_id='a', workflow_id='token1')
    assert reopened.get_head('a').active_publication_id is None


def test_offline_workflow_candidate_resume_reopen_and_publish(platform):
    from agentic_rag.registry import RegistryNotFound
    add(platform, 'a', 'first')
    add(platform, 'a', 'second')
    add(platform, 'b', 'other')
    service, fake = offline(platform)
    definition, _ = definition_generation('a')
    started = start_offline_workflow(service, kb_id='a', definition=definition)
    token = started['workflow_id']
    assert started['stage'] == 'candidate_prepared'
    assert service.get_head('a').active_publication_id is None
    reopened = PublicationService.for_offline_tests(Registry(platform.registry.path), AssetStore(platform.store.root), fake)
    fake.service = reopened
    with pytest.raises(RegistryNotFound):
        resume_offline_index(reopened, fake, kb_id='b', workflow_id=token)
    with pytest.raises(RegistryNotFound):
        resume_offline_index(reopened, fake, kb_id='a', workflow_id='missing')
    assert resume_offline_index(reopened, fake, kb_id='a', workflow_id=token)['stage'] == 'ready'
    assert resume_offline_index(reopened, fake, kb_id='a', workflow_id=token)['stage'] == 'ready'
    from agentic_rag.publication.index_validation import verify_index_for_ready
    with reopened.registry.connection() as db:
        namespace = db.execute('SELECT namespace FROM publication_environment').fetchone()[0]
    evidence = fake.validate(reopened.get_manifest('a', token), namespace)
    with pytest.raises(IndexNotVerified):
        verify_index_for_ready(evidence, environment='production')
    again = PublicationService.for_offline_tests(Registry(platform.registry.path), AssetStore(platform.store.root), fake)
    fake.service = again
    result = resume_offline_publish(again, kb_id='a', workflow_id=token)
    assert result.status == 'activated'
    assert resume_offline_publish(again, kb_id='a', workflow_id=token) == result
    assert again.get_head('b').active_publication_id is None


def test_offline_workflow_stale_candidate_cannot_publish(platform):
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    definition, _ = definition_generation('a')
    started = start_offline_workflow(service, kb_id='a', definition=definition)
    token = started['workflow_id']
    resume_offline_index(service, fake, kb_id='a', workflow_id=token)
    before = service.get_head('a')
    add(platform, 'a', 'second')
    with pytest.raises(RegistryConflict):
        resume_offline_publish(service, kb_id='a', workflow_id=token)
    assert service.get_head('a') == before


def test_offline_workflow_refuses_production_service(platform):
    add(platform, 'a', 'first')
    production = PublicationService(platform.registry, platform.store)
    definition, _ = definition_generation('a')
    with pytest.raises(ValueError, match='offline-test'):
        start_offline_workflow(production, kb_id='a', definition=definition)
    with pytest.raises(ValueError, match='offline-test'):
        resume_offline_publish(production, kb_id='a', workflow_id='token')


def test_offline_index_partial_build_is_not_blindly_reused(platform):
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    definition, _ = definition_generation('a')
    started = start_offline_workflow(service, kb_id='a', definition=definition)
    token = started['workflow_id']
    fake.build(service.get_manifest('a', token))  # simulate build without validation receipt
    with pytest.raises(IndexNotVerified, match='collision'):
        resume_offline_index(service, fake, kb_id='a', workflow_id=token)
    assert service.get_publication('a', token).status == 'preparing'
    assert service.get_head('a').active_publication_id is None


def test_offline_durable_receipt_reopen_resume_and_m2_replay(platform):
    import os, subprocess, sys
    from agentic_rag.publication.offline_workflow_receipts import OfflineWorkflowReceipts, OfflineReceiptError
    from agentic_rag.kb_workflow import (start_receipted_offline_workflow, resume_receipted_offline_index,
                                        resume_receipted_offline_publish)
    add(platform, 'a', 'first')
    add(platform, 'b', 'other')
    service, fake = offline(platform)
    store = OfflineWorkflowReceipts(platform.registry.path.parent / 'workflow.sqlite3')
    store.initialize_new()
    definition, _ = definition_generation('a')
    started = start_receipted_offline_workflow(service, store, kb_id='a', definition=definition, action='insert')
    token = started['workflow_id']
    row = store.get(kb_id='a', workflow_id=token)
    assert row['stage'] == 'prepared' and row['action'] == 'insert'
    with pytest.raises(IndexNotVerified):
        store.mark_ready(service, kb_id='a', workflow_id=token, expected_revision=0)
    with pytest.raises(OfflineReceiptError, match='not ready'):
        store.publish(service, kb_id='a', workflow_id=token)
    # A separate interpreter verifies the durable token without touching the KB.
    code = "import sqlite3,sys; db=sqlite3.connect(sys.argv[1]+'?mode=ro',uri=True); print(db.execute('select workflow_id from workflow_receipts').fetchone()[0])"
    result = subprocess.run([sys.executable, '-c', code, store.path.as_uri()], capture_output=True, text=True,
                            timeout=30, check=True, creationflags=0x08000000 if os.name == 'nt' else 0)
    assert result.stdout.strip() == token
    reopened_store = OfflineWorkflowReceipts(store.path)
    reopened = PublicationService.for_offline_tests(Registry(platform.registry.path), AssetStore(platform.store.root), fake)
    fake.service = reopened
    with pytest.raises(OfflineReceiptError):
        reopened_store.get(kb_id='b', workflow_id=token)
    ready = resume_receipted_offline_index(reopened, fake, reopened_store, kb_id='a', workflow_id=token)
    assert ready['stage'] == 'ready' and ready['revision'] == 1
    with pytest.raises(OfflineReceiptError):
        reopened_store.mark_ready(reopened, kb_id='a', workflow_id=token, expected_revision=0)
    result = resume_receipted_offline_publish(reopened, reopened_store, kb_id='a', workflow_id=token)
    assert result.status == 'activated'
    assert resume_receipted_offline_publish(reopened, reopened_store, kb_id='a', workflow_id=token) == result
    assert reopened_store.get(kb_id='a', workflow_id=token)['stage'] == 'published'
    assert reopened.get_head('b').active_publication_id is None


def test_receipt_rejects_stale_m2_and_keeps_head(platform):
    from agentic_rag.publication.offline_workflow_receipts import OfflineWorkflowReceipts
    from agentic_rag.kb_workflow import (start_receipted_offline_workflow, resume_receipted_offline_index,
                                        resume_receipted_offline_publish)
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    store = OfflineWorkflowReceipts(platform.registry.path.parent / 'workflow.sqlite3')
    store.initialize_new()
    definition, _ = definition_generation('a')
    token = start_receipted_offline_workflow(service, store, kb_id='a', definition=definition, action='update')['workflow_id']
    resume_receipted_offline_index(service, fake, store, kb_id='a', workflow_id=token)
    before = service.get_head('a')
    add(platform, 'a', 'newer')
    with pytest.raises(RegistryConflict):
        resume_receipted_offline_publish(service, store, kb_id='a', workflow_id=token)
    assert service.get_head('a') == before
    assert store.get(kb_id='a', workflow_id=token)['stage'] == 'ready'


def test_receipt_reconciles_m2_commit_after_interruption(platform, monkeypatch):
    from agentic_rag.publication.offline_workflow_receipts import OfflineWorkflowReceipts
    from agentic_rag.kb_workflow import (start_receipted_offline_workflow, resume_receipted_offline_index,
                                        resume_receipted_offline_publish)
    add(platform, 'a', 'first')
    service, fake = offline(platform)
    store = OfflineWorkflowReceipts(platform.registry.path.parent / 'workflow.sqlite3')
    store.initialize_new()
    definition, _ = definition_generation('a')
    token = start_receipted_offline_workflow(service, store, kb_id='a', definition=definition, action='insert')['workflow_id']
    resume_receipted_offline_index(service, fake, store, kb_id='a', workflow_id=token)
    original = store._transition
    def interrupted(row, stage):
        if stage == 'published':
            raise RuntimeError('synthetic interruption')
        return original(row, stage)
    monkeypatch.setattr(store, '_transition', interrupted)
    with pytest.raises(RuntimeError, match='interruption'):
        resume_receipted_offline_publish(service, store, kb_id='a', workflow_id=token)
    assert service.get_head('a').active_publication_id is not None
    assert store.get(kb_id='a', workflow_id=token)['stage'] == 'ready'
    monkeypatch.setattr(store, '_transition', original)
    assert resume_receipted_offline_publish(service, store, kb_id='a', workflow_id=token).status == 'activated'
    assert store.get(kb_id='a', workflow_id=token)['stage'] == 'published'
