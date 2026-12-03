"""M2-A real SQLite/files, original synthetic B/C, no network or live index.

PUB numbering maps this task's stated acceptance behaviors; the earlier full
PUB-01..30 list was not supplied in the current conversation.
"""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest
from pydantic import ValidationError

from agentic_rag.assets import AssetStore, AssetConflict, AssetIntegrityError, AssetMissing
from agentic_rag.assets.store import PROJECT_ROOT
from agentic_rag.config import ConfigurationError
from agentic_rag.domain.contracts import (
    ActivationRequest, AssetRef, ContractError, DerivedAsset, Document, DocumentVersion, IndexDefinition, IndexGeneration,
    KnowledgeBase, ProcessingRevision, QueryScope, RetrievalUnit, UnitRef, VersionRef, validate_unit,
)
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.publication import (
    IdempotencyConflict, IndexEvidence, IndexNotVerified, InvalidManifest,
    PublicationManifest, PublicationService, Selection, physical_index_name,
)
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry import Registry, RegistryConflict, RegistryConstraintError, RegistryNotFound
from agentic_rag.registry import migrations
from agentic_rag.registry.repositories import CoreRepositories
from agentic_rag.registry.publications import PublicationRepositories


# Explicit V6 contract: future schema changes must review this expectation.
CURRENT_MIGRATION_HISTORY = [
    (1, migrations._CHECKSUM), (2, migrations._V2_CHECKSUM),
    (3, migrations._V3_CHECKSUM), (4, migrations._V4_CHECKSUM),
    (5, migrations._V5_CHECKSUM), (6, migrations._V6_CHECKSUM),
]


class OfflineBackend:
    """Only tests ship this implementation. In-memory index, NEVER OpenSearch."""
    def __init__(self):
        self.indices = {}

    def build(self, manifest):
        # Full identity payloads, not merely counts or a bool READY.
        self.indices[(manifest.kb_id, manifest.generation.generation_id)] = dict(
            identity=dict(definition=manifest.definition.model_dump(), generation=manifest.generation.model_dump()),
            rows=[u.model_dump(mode='json') for u in manifest.units_view().units],
            sealed=True, unresolved_errors=[])

    def validate(self, manifest, namespace):
        data = self.indices.get((manifest.kb_id, manifest.generation.generation_id))
        expected = dict(definition=manifest.definition.model_dump(), generation=manifest.generation.model_dump())
        if (data is None or not data['sealed'] or data['unresolved_errors']
                or data['identity'] != expected
                or canonical(data['rows']) != canonical([u.model_dump(mode='json') for u in manifest.units_view().units])):
            raise IndexNotVerified('Offline index missing, unsealed, failed, or exact content differs')
        return IndexEvidence(environment='offline-test', namespace=namespace,
            backend_id='synthetic-memory-index-v1', backend_revision=digest(canonical(data)),
            kb_id=manifest.kb_id, publication_id=manifest.publication_id,
            generation_id=manifest.generation.generation_id,
            physical_index_name=manifest.generation.physical_index_name,
            manifest_sha256=manifest.sha256, generation_sha256=digest(canonical(expected)),
            unit_set_sha256=digest(canonical(data['rows'])))


@pytest.fixture(autouse=True)
def forbid_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError('M2-A offline tests forbid network')
    monkeypatch.setattr(socket, 'create_connection', denied)
    monkeypatch.setattr(socket.socket, 'connect', denied)


@pytest.fixture
def platform(tmp_path_factory):
    # A short fixture name and short Store root leave room for the 151-character
    # encoded Manifest claim leaf. Logs may be deep; --basetemp must be shallow.
    directory = tmp_path_factory.mktemp('p')
    registry = Registry(directory / 'registry.sqlite3')
    store = AssetStore(directory / 'a')
    planned = store._derived_ref('c', 'manifest-' + '0' * 64, 'publication_manifest', '0' * 64)
    longest = max(len(str(store._claim_path(planned))),
                  len(str(store.root / planned.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'M2-A fixture path length {longest} reaches MAX_PATH; use a shallow --basetemp under codex/')
    registry.initialize()
    return DocumentPersistence(registry, store)


def put(platform, *, kb='c', doc='seeds', version='v1', revision='r1', source_locator=None):
    v = VersionRef(kb_id=kb, document_id=doc, version_id=version)
    if kb == 'b':
        source = b'<h1>Workshop</h1><a href="guide.html">Repair guide</a>'
        derived = b'# Workshop\n[Repair guide](guide.html)\n'
        locator, base = 'site/index.html', 'site/'
    else:
        source = b'# Seed library\nBorrow seeds in spring; return a packet after harvest.\n'
        derived = b'# Seed library\nMembers borrow one packet per visit.\n'
        locator, base = 'library/index.md', 'library/'
    source += version.encode()
    derived += revision.encode()
    item = platform.register_document_with_derived(
        Document(kb_id=kb, document_id=doc, source_locator=source_locator or locator, source_base=base), version, source,
        create_kb=KnowledgeBase(kb_id=kb, name='Original synthetic ' + kb, status='active', config_revision='1'),
        revision=ProcessingRevision(version=v, revision_id=revision, processor='synthetic-author', processor_version='1'),
        asset_id=f'{doc}-{version}-{revision}-md', kind='markdown', derived=derived, unit_id='whole')
    return item.registered


def select(item):
    return Selection(version=item.version.ref, revision_id=item.revisions[-1].revision_id,
                     units=tuple(u.ref for u in item.units), derived_assets=tuple(a.ref for a in item.derived_assets))


def test_service(platform, backend=None):
    backend = backend or OfflineBackend()
    service = PublicationService.for_offline_tests(platform.registry, platform.store, backend)
    return service, backend


# Helper is not a pytest test.
test_service.__test__ = False


def index(service, *, kb='c', number=1, generation=None):
    d = IndexDefinition(kb_id=kb, index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    g = IndexGeneration(kb_id=kb, generation_id=generation or f'g{number}', index_definition_id='bm25',
        schema_version='s1', generation_number=number, physical_index_name=physical_index_name(d, number))
    service.register_index(d, g)
    return d, g


def candidate(platform, *, kb='c', number=1, publication=None, ready=True, service=None, backend=None, selection=None):
    item = put(platform, kb=kb)
    if service is None:
        service, backend = test_service(platform, backend)
    _, g = index(service, kb=kb, number=number)
    pub = publication or f'p{number}'
    service.prepare(kb_id=kb, publication_id=pub, generation_id=g.generation_id,
                    expected_head=service.get_head(kb), selections=(selection or select(item),))
    m = service.get_manifest(kb, pub)
    if ready:
        backend.build(m)
        service.validate(kb, pub)
    return service, backend, m


def request(manifest, operation='op1', **changes):
    data = dict(kb_id=manifest.kb_id, candidate_publication_id=manifest.publication_id,
        expected_publication_id=manifest.base_publication_id, expected_revision=manifest.base_revision,
        operation_id=operation)
    data.update(changes)
    return ActivationRequest(**data)


def target(platform, ref):
    p = platform.store.root.joinpath(*ref.storage_ref.split('/'))
    assert p.is_relative_to(PROJECT_ROOT / 'codex')
    return p


def test_pub_01_new_v2_repeat_migration_and_v1_checksum(platform):
    with platform.registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        assert db.execute('PRAGMA application_id').fetchone()[0] == migrations.APPLICATION_ID
        history = [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')]
        assert history == CURRENT_MIGRATION_HISTORY
        before = tuple(db.iterdump())
    platform.registry.initialize()
    with platform.registry.connection() as db:
        assert tuple(db.iterdump()) == before


_V1_SOURCE = b'# Original migration source\nKeep this source across the V1-to-V2 upgrade.\n'
_V1_MARKDOWN = b'# Original migration content\nThe selected revision remains unchanged.\n'


def seed_v1(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    store = AssetStore(path.parent / 'v1-assets')
    source = store.put_source('c', _V1_SOURCE)
    markdown = store.put_derived('c', 'v1-markdown', 'markdown', _V1_MARKDOWN)
    vref = VersionRef(kb_id='c', document_id='preserve', version_id='v1')
    version = DocumentVersion(ref=vref, source_sha256=source.sha256, source_asset=source)
    revision = ProcessingRevision(version=vref, revision_id='r1', processor='synthetic-author', processor_version='1')
    derived = DerivedAsset(ref=markdown, version=vref, processing_revision_id='r1', kind='markdown',
                           processor=revision.processor, processor_version=revision.processor_version)
    unit = RetrievalUnit(ref=UnitRef(version=vref, unit_id='whole', content_revision_id='r1', content_asset=markdown),
                         kind='whole_document', locator='whole')
    with sqlite3.connect(path, isolation_level=None) as db:
        # CoreRepositories uses named columns, just like Registry.connection().
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE')
        migrations._apply_v1(db)
        db.execute('INSERT INTO schema_migrations VALUES (?,?)', (1, migrations._CHECKSUM))
        db.execute(f'PRAGMA application_id={migrations.APPLICATION_ID}')
        db.execute('PRAGMA user_version=1')
        # Seed exactly V1 with SQL, not current repository write policies that
        # depend on later tables. All original FK/immutable guards stay enabled.
        db.execute('INSERT INTO knowledge_bases VALUES (?,?,?,?)',
                   ('c', 'preserve', 'active', '1'))
        db.execute('INSERT INTO documents VALUES (?,?,?,?)',
                   ('c', 'preserve', 'original.md', None))
        for ref in (source, markdown):
            db.execute('INSERT INTO assets (kb_id,asset_id,sha256,storage_ref) VALUES (?,?,?,?)',
                       (ref.kb_id, ref.asset_id, ref.sha256, ref.storage_ref))
        db.execute('INSERT INTO document_versions VALUES (?,?,?,?,?,?)',
                   ('c', 'preserve', 'v1', source.sha256, source.asset_id, None))
        db.execute('INSERT INTO processing_revisions VALUES (?,?,?,?,?,?)',
                   ('c', 'preserve', 'v1', 'r1', revision.processor, revision.processor_version))
        db.execute('INSERT INTO derived_assets VALUES (?,?,?,?,?,?,?,?)',
                   ('c', markdown.asset_id, 'preserve', 'v1', 'r1', 'markdown',
                    revision.processor, revision.processor_version))
        db.execute('INSERT INTO retrieval_units VALUES (?,?,?,?,?,?,?,?,?)',
                   ('c', 'preserve', 'v1', 'r1', 'whole', markdown.asset_id,
                    'whole_document', 'whole', None))
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('kb_heads','candidate_deletions')").fetchall()
        db.commit()
    return dict(store=store, version=version, revision=revision, derived=derived, unit=unit)


def assert_seed_graph(db, sample):
    repo = CoreRepositories(db)
    v = sample['version']
    assert repo.get_document_version(v.ref) == v
    assert repo.get_processing_revision(v.ref, 'r1') == sample['revision']
    assert repo.get_derived_asset('c', sample['derived'].ref.asset_id) == sample['derived']
    assert repo.get_retrieval_unit(sample['unit'].ref) == sample['unit']
    for ref, kind, expected in ((v.source_asset, 'source', _V1_SOURCE),
                                (sample['derived'].ref, 'markdown', _V1_MARKDOWN)):
        assert repo.get_asset('c', ref.asset_id) == ref
        assert sample['store'].verify_asset('c', ref).kind == kind
        assert sample['store'].read_asset('c', ref) == expected
        assert digest(expected) == ref.sha256
    assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_pub_02_v1_upgrade_preserves_every_v1_row(tmp_path):
    path = tmp_path / 'registry.sqlite3'
    sample = seed_v1(path)
    with sqlite3.connect(path) as db:
        db.row_factory = sqlite3.Row
        assert_seed_graph(db, sample)
        assert db.execute('PRAGMA user_version').fetchone()[0] == 1
        assert db.execute('PRAGMA application_id').fetchone()[0] == migrations.APPLICATION_ID
        assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations')] == [(1, migrations._CHECKSUM)]
        before = {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t}')] for t in CoreRepositories._TABLES}
        assert all(before[t] for t in ('assets','document_versions','processing_revisions','derived_assets','retrieval_units'))
    registry = Registry(path)
    registry.initialize()
    with registry.connection() as db:
        assert {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t}')] for t in before} == before
        assert tuple(db.execute('SELECT * FROM kb_heads').fetchone()) == ('c', None, 0)
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        assert db.execute('PRAGMA application_id').fetchone()[0] == migrations.APPLICATION_ID
        assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == CURRENT_MIGRATION_HISTORY
        assert_seed_graph(db, sample)


@pytest.mark.parametrize('existing', [False, True])
def test_pub_03_migration_failure_rolls_back_and_retry(tmp_path, monkeypatch, existing):
    path = tmp_path / 'registry.sqlite3'
    sample = seed_v1(path) if existing else None
    if existing:
        with sqlite3.connect(path) as db:
            before_upgrade = tuple(db.iterdump())
    registry = Registry(path)
    original = migrations._apply_v2
    def failed(db):
        original(db)
        raise RuntimeError('after V2 DDL')
    with monkeypatch.context() as patch:
        patch.setattr(migrations, '_apply_v2', failed)
        with pytest.raises(RuntimeError):
            registry.initialize()
    with sqlite3.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == (1 if existing else 0)
        assert db.execute("SELECT name FROM sqlite_master WHERE name='publications'").fetchone() is None
        if existing:
            assert tuple(db.iterdump()) == before_upgrade
            db.row_factory = sqlite3.Row
            assert db.execute('PRAGMA application_id').fetchone()[0] == migrations.APPLICATION_ID
            assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations')] == [(1, migrations._CHECKSUM)]
            assert_seed_graph(db, sample)
    registry.initialize()
    registry.initialize()
    if existing:
        with registry.connection() as db:
            assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == CURRENT_MIGRATION_HISTORY
            assert_seed_graph(db, sample)


@pytest.mark.parametrize('version', [-1, migrations.SCHEMA_VERSION + 1, 99])
def test_pub_04_unknown_versions_rejected_without_mutation(platform, version):
    with platform.registry.connection() as db:
        db.execute(f'PRAGMA user_version={version}')
    with pytest.raises(migrations.RegistrySchemaError):
        platform.registry.initialize()
    with sqlite3.connect(platform.registry.path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == version
        assert db.execute('SELECT count(*) FROM schema_migrations').fetchone()[0] == migrations.SCHEMA_VERSION


def test_pub_05_index_identity_and_schema_constraints(platform):
    put(platform)
    service, _ = test_service(platform)
    d, g = index(service)
    assert service.register_index(d, g) == g
    for changes in (dict(kb_id='other'), dict(schema_version='s2'), dict(physical_index_name='old-index'),
                    dict(index_definition_id='another')):
        with pytest.raises(RegistryConflict):
            service.register_index(d, g.model_copy(update=changes))
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE index_generations SET schema_version='s2'")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("DELETE FROM index_definitions")


def test_pub_06_manifest_canonical_unicode_and_input_order(platform):
    a, b = put(platform), put(platform, doc='second', source_locator='library/second.md')
    service, backend = test_service(platform)
    index(service)
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'),
                    selections=(select(b), select(a)))
    m = service.get_manifest('c', 'p1')
    reversed_m = m.model_copy(update={'entries': tuple(reversed(m.entries))})
    assert m.to_bytes() == reversed_m.to_bytes()
    assert m.sha256 == hashlib.sha256(m.to_bytes()).hexdigest()
    unicode_text = '\u79cd\u5b50'
    assert canonical(dict(text=unicode_text)) == b'{"text":"' + unicode_text.encode('utf-8') + b'"}'
    assert PublicationManifest.from_bytes(m.to_bytes()) == m
    with pytest.raises(InvalidManifest):
        PublicationManifest.from_bytes(json.dumps(m.model_dump(mode='json'), indent=2).encode())
    with pytest.raises(ValidationError):
        m.publication_id = 'changed'
    with pytest.raises(ValidationError):
        m.entries[0].revision.processor = 'changed'


def test_pub_07_manifest_store_kind_no_clobber_and_sealed_metadata(platform):
    service, backend, m = candidate(platform)
    ref = service.get_publication('c', 'p1').manifest
    assert platform.store.verify_asset('c', ref).kind == 'publication_manifest'
    assert platform.store.read_asset('c', ref) == m.to_bytes()
    with pytest.raises(AssetConflict):
        platform.store.put_derived('c', ref.asset_id, 'publication_manifest', b'changed')
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for table in ('publications', 'publication_entries', 'publication_derived_assets', 'publication_units',
                      'publication_validations', 'index_generations'):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f'DELETE FROM {table}')
        with pytest.raises(sqlite3.IntegrityError, match='sealed'):
            db.execute('INSERT INTO publication_entries SELECT * FROM publication_entries')


def test_pub_08_duplicate_units_entries_and_assets_rejected(platform):
    item = put(platform)
    service, _ = test_service(platform)
    index(service)
    s = select(item)
    for selections in ((s, s), (s.model_copy(update={'units': s.units * 2}),),
                       (s.model_copy(update={'derived_assets': s.derived_assets * 2}),)):
        with pytest.raises(InvalidManifest):
            service.prepare(kb_id='c', publication_id='p1', generation_id='g1',
                            expected_head=service.get_head('c'), selections=selections)
    with platform.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 0


def test_pub_09_cross_kb_and_mixed_revision_rejected(platform):
    c, b = put(platform), put(platform, kb='b')
    service, _ = test_service(platform)
    index(service)
    s = select(c)
    wrong_unit = s.units[0].model_copy(update={'content_revision_id': 'other'})
    for choice in (select(b), s.model_copy(update={'units': (wrong_unit,)}),
                   s.model_copy(update={'derived_assets': (b.derived_assets[0].ref,)})):
        with pytest.raises(ContractError):
            service.prepare(kb_id='c', publication_id='p1', generation_id='g1',
                            expected_head=service.get_head('c'), selections=(choice,))


@pytest.mark.parametrize('asset_kind', ['source', 'derived'])
@pytest.mark.parametrize('failure', ['missing', 'corrupt'])
def test_pub_10_11_real_selected_asset_missing_or_corrupt_rejected(platform, asset_kind, failure):
    service, backend, m = candidate(platform)
    entry = m.entries[0]
    ref = entry.version.source_asset if asset_kind == 'source' else entry.derived_assets[0].ref
    path = target(platform, ref)
    if failure == 'missing':
        path.rename(path.with_suffix('.missing'))
    else:
        path.write_bytes(b'real corrupt bytes')
    with pytest.raises((AssetMissing, AssetIntegrityError)):
        service.activate(request(m))
    assert service.get_head('c').revision == 0
    assert service.get_operation('op1') is None


def test_pub_12_unregistered_real_files_and_mismatching_ref_rejected(platform):
    item = put(platform)
    orphan = platform.store.put_derived('c', 'unregistered', 'markdown', b'not registered')
    service, _ = test_service(platform)
    index(service)
    s = select(item)
    for ref in (orphan, s.derived_assets[0].model_copy(update={'sha256': '0' * 64})):
        with pytest.raises(ContractError):
            service.prepare(kb_id='c', publication_id='p1', generation_id='g1',
                expected_head=service.get_head('c'), selections=(s.model_copy(update={'derived_assets': (ref,)}),))


def test_pub_13_exact_revision_excludes_corrupt_unselected_history(platform):
    first = put(platform)
    later = put(platform, revision='r2')
    # Persistence's management view contains both; publication explicitly selects r1.
    assert len(later.revisions) == 2
    unselected = next(a for a in later.derived_assets if a.processing_revision_id == 'r2')
    target(platform, unselected.ref).write_bytes(b'corrupt unselected historical candidate')
    service, backend = test_service(platform)
    index(service)
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'),
                    selections=(select(first),))
    m = service.get_manifest('c', 'p1')
    assert [e.revision.revision_id for e in m.entries] == ['r1']
    assert unselected.ref.asset_id.encode() not in m.to_bytes()
    backend.build(m)
    service.validate('c', 'p1')
    assert service.activate(request(m)).status == 'activated'


def test_pub_14_production_prepare_cannot_validate_or_activate(platform):
    item = put(platform)
    service = PublicationService(platform.registry, platform.store)
    index(service)
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'),
                    selections=(select(item),))
    m = service.get_manifest('c', 'p1')
    assert service.get_publication('c', 'p1').status == 'preparing'
    with pytest.raises(IndexNotVerified, match='trusted'):
        service.validate('c', 'p1')
    with pytest.raises(IndexNotVerified):
        service.activate(request(m))
    with pytest.raises(IndexNotVerified):
        PublicationService.for_offline_tests(platform.registry, platform.store, OfflineBackend())
    assert service.get_head('c').active_publication_id is None


def test_pub_15_offline_isolation_and_production_replay_rejection(platform):
    service, backend, m = candidate(platform)
    service.activate(request(m))
    prod = PublicationService(platform.registry, platform.store)
    with pytest.raises(IndexNotVerified):
        prod.activate(request(m))
    with pytest.raises(IndexNotVerified):
        prod.get_operation('op1')
    with pytest.raises(IndexNotVerified):
        prod.get_publication('c', 'p1')
    with pytest.raises(IndexNotVerified):
        prod.get_manifest('c', 'p1')
    # Construction alone performs no IO on production paths; test factory rejects before connecting.
    with pytest.raises(ConfigurationError):
        PublicationService.for_offline_tests(Registry(), platform.store, backend)
    with pytest.raises(ConfigurationError):
        PublicationService.for_offline_tests(platform.registry, AssetStore(), backend)
    with platform.registry.connection() as db:
        assert db.execute('SELECT mode FROM publication_environment').fetchone()[0] == 'offline-test'
        assert db.execute('SELECT environment FROM publication_validations').fetchone()[0] == 'offline-test'


@pytest.mark.parametrize('bad', ['bool', 'missing', 'unsealed', 'errors', 'same-count-wrong-unit', 'wrong-schema'])
def test_pub_16_backend_failure_and_bool_never_ready(platform, bad):
    service, backend, m = candidate(platform, ready=False)
    backend.build(m)
    if bad == 'bool':
        backend.validate = lambda *args: True
    elif bad == 'missing':
        backend.indices.clear()
    elif bad == 'unsealed':
        backend.indices[('c', 'g1')]['sealed'] = False
    elif bad == 'errors':
        backend.indices[('c', 'g1')]['unresolved_errors'] = ['failed bulk item']
    elif bad == 'same-count-wrong-unit':
        backend.indices[('c', 'g1')]['rows'][0]['content_revision_id'] = 'different'
    else:
        backend.indices[('c', 'g1')]['identity']['generation']['schema_version'] = 's2'
    with pytest.raises(IndexNotVerified):
        service.validate('c', 'p1')
    assert service.get_publication('c', 'p1').status == 'preparing'
    with pytest.raises(IndexNotVerified):
        service.activate(request(m))


@pytest.mark.parametrize('field', ['manifest_sha256', 'generation_id', 'unit_set_sha256', 'namespace'])
def test_pub_17_proof_binding_and_invalidation(platform, field):
    service, backend, m = candidate(platform, ready=False)
    backend.build(m)
    original = backend.validate
    def forged(manifest, namespace):
        e = original(manifest, namespace)
        return e.model_copy(update={field: '0' * 64 if field.endswith('sha256') else 'wrong'})
    backend.validate = forged
    with pytest.raises(IndexNotVerified):
        service.validate('c', 'p1')
    backend.validate = original
    service.validate('c', 'p1')
    backend.indices[('c', 'g1')]['rows'][0]['version']['version_id'] = 'wrong'
    with pytest.raises(IndexNotVerified):
        service.activate(request(m))
    assert service.get_head('c').revision == 0


def test_pub_18_initial_activation_and_unique_head(platform):
    service, backend, m = candidate(platform)
    result = service.activate(request(m))
    assert result.status == 'activated' and result.head.revision == 1
    assert result.head.active_publication_id == 'p1'
    with platform.registry.connection() as db:
        assert db.execute("SELECT count(*) FROM kb_heads WHERE kb_id='c'").fetchone()[0] == 1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_pub_19_p1_to_p2_history_and_original_receipt(platform):
    service, backend, one = candidate(platform)
    r1 = service.activate(request(one))
    service, backend, two = candidate(platform, number=2, service=service, backend=backend)
    r2 = service.activate(request(two, 'op2'))
    assert r2.head.revision == 2 and r2.head.active_publication_id == 'p2'
    assert service.activate(request(one)) == r1
    assert service.get_operation('op1') == r1
    assert service.get_manifest('c', 'p1') == one
    with platform.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM publications').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM index_generations').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM assets').fetchone()[0] == 4


@pytest.mark.parametrize('changes', [dict(expected_revision=4), dict(expected_publication_id='p1')])
def test_pub_20_stale_or_inconsistent_head_conflict_persisted(platform, changes):
    service, backend, one = candidate(platform)
    service.activate(request(one))
    _, _, two = candidate(platform, number=2, service=service, backend=backend)
    # p2 was built on p1/revision1. A different revision or base cannot be accepted.
    if 'expected_publication_id' in changes:
        changes = dict(expected_publication_id=None)
    r = request(two, 'bad-base', **changes)
    result = service.activate(r)
    assert result.status == 'conflict' and result.head.active_publication_id == 'p1'
    assert service.activate(r) == result


def test_pub_21_concurrent_independent_connections_one_winner(platform):
    service, backend, p1 = candidate(platform)
    service.activate(request(p1))
    _, _, p2 = candidate(platform, number=2, service=service, backend=backend)
    _, _, p3 = candidate(platform, number=3, service=service, backend=backend)
    barrier = Barrier(2)
    def activate(m):
        local = PublicationService.for_offline_tests(Registry(platform.registry.path), AssetStore(platform.store.root), backend)
        return local.activate(request(m, 'op-' + m.publication_id),
            _fault=lambda point: barrier.wait(timeout=15) if point == 'before_transaction' else None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(activate, m) for m in (p2, p3)]
        results = [f.result(timeout=25) for f in futures]
    assert sorted(r.status for r in results) == ['activated', 'conflict']
    assert service.get_head('c').revision == 2
    assert service.get_head('c').active_publication_id in ('p2', 'p3')


def test_pub_22_same_operation_retry_and_different_request_conflict(platform):
    service, backend, m = candidate(platform)
    result = service.activate(request(m))
    assert service.activate(request(m)) == result
    with pytest.raises(IdempotencyConflict):
        service.activate(request(m, expected_revision=1))
    with platform.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM activation_operations').fetchone()[0] == 1


def test_pub_23_concurrent_identical_operation_returns_one_receipt(platform):
    service, backend, m = candidate(platform)
    barrier = Barrier(2)
    def activate():
        local = PublicationService.for_offline_tests(Registry(platform.registry.path), AssetStore(platform.store.root), backend)
        return local.activate(request(m), _fault=lambda point: barrier.wait(timeout=15)
                              if point == 'before_transaction' else None)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(activate) for _ in range(2)]
        results = [f.result(timeout=25) for f in futures]
    assert results[0] == results[1] and results[0].status == 'activated'
    assert service.get_head('c').revision == 1


@pytest.mark.parametrize('point', ['after_head', 'after_operation'])
def test_pub_24_failure_mid_transaction_rolls_back_head_and_receipt(platform, point):
    service, backend, m = candidate(platform)
    def fail(stage):
        if stage == point:
            raise RuntimeError('injected rollback')
    with pytest.raises(RuntimeError):
        service.activate(request(m), _fault=fail)
    assert service.get_head('c').revision == 0
    assert service.get_operation('op1') is None
    assert service.activate(request(m)).status == 'activated'


def test_pub_25_committed_lost_reply_recovers_without_revalidation(platform):
    service, backend, m = candidate(platform)
    def lost(stage):
        if stage == 'after_commit':
            raise RuntimeError('lost response')
    with pytest.raises(RuntimeError):
        service.activate(request(m), _fault=lost)
    backend.indices.clear()  # receipt is historical, not a new availability claim
    result = service.activate(request(m))
    assert result.status == 'activated' and result.head.revision == 1
    assert service.get_operation('op1') == result


_CHILD = r'''
import json, os, runpy, sys
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import ActivationRequest
from agentic_rag.publication import PublicationService
from agentic_rag.registry import Registry
Backend = runpy.run_path('tests/unit/test_m2_a_publication.py')['OfflineBackend']
backend = Backend()
service = PublicationService.for_offline_tests(Registry(sys.argv[1]), AssetStore(sys.argv[2]), backend)
request = ActivationRequest.model_validate_json(sys.argv[3])
manifest = service.get_manifest(request.kb_id, request.candidate_publication_id)
backend.build(manifest)
def fault(point):
    if point == sys.argv[4]:
        os._exit(73)
result = service.activate(request, _fault=fault)
print(result.model_dump_json())
'''


@pytest.mark.parametrize('point', ['after_head', 'after_operation', 'after_commit'])
def test_pub_26_independent_process_crash_reopen_and_recover(platform, point):
    service, backend, m = candidate(platform)
    r = request(m)
    child = subprocess.run([sys.executable, '-c', _CHILD, str(platform.registry.path), str(platform.store.root),
                            r.model_dump_json(), point], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=35)
    assert child.returncode == 73, child.stderr
    fresh = PublicationService.for_offline_tests(Registry(platform.registry.path), AssetStore(platform.store.root), backend)
    committed = point == 'after_commit'
    assert fresh.get_head('c').revision == int(committed)
    assert (fresh.get_operation('op1') is not None) == committed
    assert fresh.get_manifest('c', 'p1') == m
    assert fresh.activate(r).status == 'activated'
    assert fresh.get_head('c').revision == 1
    # A second fresh interpreter must reconstruct Registry, Manifest, files and receipt.
    read = subprocess.run([sys.executable, '-c', _CHILD, str(platform.registry.path), str(platform.store.root),
                           r.model_dump_json(), 'no-fault'], cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=35)
    assert read.returncode == 0, read.stderr
    assert json.loads(read.stdout)['head']['revision'] == 1


def test_pub_27_b_c_multikb_and_scope_membership(platform):
    service, backend, c = candidate(platform)
    _, _, b = candidate(platform, kb='b', service=service, backend=backend)
    service.activate(request(c, 'op-c'))
    service.activate(request(b, 'op-b'))
    assert service.get_head('b').revision == service.get_head('c').revision == 1
    assert b.entries[0].document.source_locator == 'site/index.html'
    assert b.entries[0].document.source_base == 'site/'
    assert b'guide.html' in platform.store.read_asset('b', b.entries[0].version.source_asset)
    scope = QueryScope(kb_id='c', publication_id='p1', generation_id='g1', session_id='not-issued', lease_id='not-issued')
    validate_unit(scope, c.units_view().units[0], c.units_view())
    with pytest.raises(ContractError):
        validate_unit(scope, b.units_view().units[0], c.units_view())
    with pytest.raises(ContractError):
        validate_unit(scope, c.units_view().units[0], b.units_view())
    with pytest.raises(RegistryNotFound):
        service.activate(request(c, 'cross-kb', kb_id='b', candidate_publication_id='absent'))


def test_pub_28_manifest_file_tampering_and_sql_selection_mismatch(platform):
    service, backend, m = candidate(platform, ready=False)
    # Unsealed selection additions cannot sneak into verification, even with valid FK.
    other = put(platform, doc='second', source_locator='library/second.md')
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        repo = PublicationRepositories(db)
        base = ('c', 'p1', 'second', 'v1', 'r1', other.version.source_asset.asset_id)
        db.execute('INSERT INTO publication_entries VALUES (?,?,?,?,?,?)', base)
        db.commit()
    with pytest.raises(RegistryConflict, match='selection'):
        service.get_manifest('c', 'p1')
    ref = service.get_publication('c', 'p1').manifest
    target(platform, ref).write_bytes(b'{"forged":true}')
    with pytest.raises(AssetIntegrityError):
        service.get_manifest('c', 'p1')
    assert service.get_head('c').revision == 0


def test_pub_29_db_composite_fk_head_guards_and_disabled_kb(platform):
    service, backend, m = candidate(platform)
    put(platform, kb='b')
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        statements = [
            ("UPDATE kb_heads SET active_publication_id='p1',revision=1 WHERE kb_id='b'", ()),
            ("UPDATE kb_heads SET revision=4 WHERE kb_id='c'", ()),
            ("INSERT INTO publication_units VALUES (?,?,?,?,?,?,?)", ('c','p1','seeds','v1','wrong','whole',m.entries[0].derived_assets[0].ref.asset_id)),
            ("INSERT INTO index_generations VALUES (?,?,?,?,?,?)", ('b','wrong','bm25','s1',1,'arp-dev-unknown')),
        ]
        for sql, args in statements:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql, args)
        db.execute("UPDATE knowledge_bases SET status='disabled' WHERE kb_id='c'")
        db.commit()
    with pytest.raises(IndexNotVerified, match='disabled'):
        service.activate(request(m))
    assert service.get_head('c').revision == 0


def test_pub_30_not_queryable_no_session_or_research_capability(platform):
    service, backend, m = candidate(platform)
    service.activate(request(m))
    assert not any(hasattr(service, method) for method in ('search', 'read', 'open_session', 'collect_garbage'))
    with platform.registry.connection() as db:
        # V3 now owns the Session/Lease schema. Publication activation must
        # still never create a Session or grant query authorization implicitly.
        assert db.execute('SELECT count(*) FROM query_sessions').fetchone()[0] == 0
    # Sealed history cannot be reactivated under a fresh operation id.
    result = service.activate(request(m, 'new-op'))
    assert result.status == 'conflict' and result.head.revision == 1

def test_pub_07_manifest_symlink_rejected_if_privilege_available(platform):
    from agentic_rag.assets import AssetPathError
    service, backend, m = candidate(platform)
    ref = service.get_publication('c', 'p1').manifest
    path = target(platform, ref)
    backup = path.with_suffix('.original')
    path.rename(backup)
    try:
        path.symlink_to(backup)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('Windows symlink privilege unavailable; no safety check weakened')
        raise
    with pytest.raises(AssetPathError):
        service.get_manifest('c', 'p1')


def test_pub_13_19_new_version_selection_and_old_revision_scope(platform):
    service, backend, old = candidate(platform)
    service.activate(request(old))
    latest = put(platform, version='v2', revision='r2')
    _, _, new = candidate(platform, number=2, service=service, backend=backend, selection=select(latest))
    assert new.entries[0].version.ref.version_id == 'v2'
    assert new.entries[0].revision.revision_id == 'r2'
    service.activate(request(new, 'v2-op'))
    assert service.get_manifest('c', 'p1') == old
    scope = QueryScope(kb_id='c', publication_id='p2', generation_id='g2', session_id='not-issued', lease_id='not-issued')
    validate_unit(scope, new.units_view().units[0], new.units_view())
    with pytest.raises(ContractError):
        validate_unit(scope, old.units_view().units[0], new.units_view())
    with platform.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM processing_revisions').fetchone()[0] == 2


def test_pub_05_09_unsealed_selection_composite_foreign_keys(platform):
    service, backend, m = candidate(platform, ready=False)
    entry = m.entries[0]
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for sql, args in (
            ('INSERT INTO publication_entries VALUES (?,?,?,?,?,?)', ('b','p1','seeds','v1','r1',entry.version.source_asset.asset_id)),
            ('INSERT INTO publication_entries VALUES (?,?,?,?,?,?)', ('c','p1','seeds','v1','absent',entry.version.source_asset.asset_id)),
            ('INSERT INTO publication_derived_assets VALUES (?,?,?,?,?,?)', ('c','p1','seeds','v1','r1','absent')),
            ('INSERT INTO publication_units VALUES (?,?,?,?,?,?,?)', ('c','p1','seeds','v1','r1','absent',entry.derived_assets[0].ref.asset_id)),
        ):
            with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
                db.execute(sql, args)


def test_pub_22_operation_replay_cannot_cross_kb(platform):
    service, backend, c = candidate(platform)
    _, _, b = candidate(platform, kb='b', service=service, backend=backend)
    service.activate(request(c, 'global-operation'))
    with pytest.raises(IdempotencyConflict):
        service.activate(request(b, 'global-operation'))
    assert service.get_head('b').revision == 0


def test_pub_17_evidence_backend_revision_change_rejected(platform):
    service, backend, m = candidate(platform)
    original = backend.validate
    backend.validate = lambda *args: original(*args).model_copy(update={'backend_revision': 'different-index-instance'})
    with pytest.raises(IndexNotVerified, match='invalidated'):
        service.activate(request(m))
    assert service.get_head('c').revision == 0


def test_pub_09_27_backend_rejects_cross_kb_projection_with_same_generation_id(platform):
    service, backend, c = candidate(platform)
    _, _, b = candidate(platform, kb='b', service=service, backend=backend)
    assert ('c', 'g1') in backend.indices and ('b', 'g1') in backend.indices
    # Replacing C's projection with B's same-local-ID projection must fail closed.
    backend.indices[('c', 'g1')] = backend.indices[('b', 'g1')]
    with pytest.raises(IndexNotVerified):
        service.activate(request(c, 'wrong-kb-projection'))
    assert service.get_head('c').revision == 0
    assert service.get_operation('wrong-kb-projection') is None



def test_pub_07_manifest_claim_and_payload_fit_windows_path_budget(platform):
    service, backend, manifest = candidate(platform, ready=False)
    ref = service.get_publication('c', 'p1').manifest
    payload = target(platform, ref)
    claim = platform.store._claim_path(ref)
    assert max(len(str(claim)), len(str(payload.with_suffix('.original')))) < 260
    assert payload.is_file() and claim.is_file()
    assert platform.store.read_asset('c', ref) == manifest.to_bytes()
    assert platform.store.verify_asset('c', ref).actual_sha256 == manifest.sha256
    with pytest.raises(AssetConflict):
        platform.store.put_derived('c', ref.asset_id, 'publication_manifest', b'different claim hash')
    assert platform.store.read_asset('c', ref) == manifest.to_bytes()


def test_manifest_single_checked_read_preserves_graph_and_exact_bytes(platform, monkeypatch):
    service, _, manifest = candidate(platform, ready=False)
    ref = service.get_publication('c', 'p1').manifest
    store = platform.store
    reads = []
    original = store._read_file
    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)
    monkeypatch.setattr(store, '_read_file', counted)
    assert service.get_manifest('c', 'p1') == manifest
    assert reads.count(target(platform, ref)) == 1
    assert reads.count(store._claim_path(ref)) == 1
    assert len(reads) == 5  # manifest+claim, source, markdown+claim


def test_manifest_checked_read_rejects_wrong_kind_claim_and_content(platform, monkeypatch):
    service, _, manifest = candidate(platform, ready=False)
    ref = service.get_publication('c', 'p1').manifest
    store = platform.store
    original = store.read_asset_with_kind
    def wrong_kind(kb_id, asset_ref):
        data, kind = original(kb_id, asset_ref)
        return data, 'markdown' if asset_ref == ref else kind
    with monkeypatch.context() as patch:
        patch.setattr(store, 'read_asset_with_kind', wrong_kind)
        with pytest.raises(RegistryConflict, match='own kind'):
            service.get_manifest('c', 'p1')
    for path in (store._claim_path(ref), target(platform, ref)):
        saved = path.read_bytes()
        try:
            path.write_bytes(b'corrupted synthetic bytes')
            with pytest.raises(AssetIntegrityError):
                service.get_manifest('c', 'p1')
        finally:
            path.write_bytes(saved)
    assert service.get_manifest('c', 'p1') == manifest
