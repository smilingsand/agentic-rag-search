"""M1-C real SQLite + Windows file integration, isolated beneath codex/."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest

from agentic_rag.assets import AssetStore, AssetConflict, AssetIntegrityError, AssetMissing, AssetSizeError
from agentic_rag.assets.store import PROJECT_ROOT
from agentic_rag.domain.contracts import (
    ContractError, DerivedAsset, Document, DocumentVersion, KnowledgeBase, ProcessingRevision, VersionRef,
)
from agentic_rag.ingestion import DocumentPersistence, PersistenceInputError, PersistenceIntegrityError
from agentic_rag.registry import migrations
from agentic_rag.registry import Registry, RegistryConflict, RegistryConstraintError, RegistryNotFound
from agentic_rag.registry.repositories import CoreRepositories

FIXTURES = PROJECT_ROOT / 'tests/fixtures/m0_1'
SOURCE = (FIXTURES / 'kb_c/index.md').read_bytes()
MARKDOWN = b'# Seed library\nMembers may borrow seeds in spring.\n'


def kb(identity='c'):
    return KnowledgeBase(kb_id=identity, name='Original synthetic seed library', status='active', config_revision='1')


def document(k='c', d='seeds'):
    return Document(kb_id=k, document_id=d, source_locator='library/index.md', source_base='library/')


def version(k='c', d='seeds', v='v1'):
    return VersionRef(kb_id=k, document_id=d, version_id=v)


def revision(ref=None, r='r1'):
    return ProcessingRevision(version=ref or version(), revision_id=r,
                              processor='original-synthetic-author', processor_version='1')


@pytest.fixture
def service(tmp_path):
    registry = Registry(tmp_path / 'registry.sqlite3')
    registry.initialize()
    return DocumentPersistence(registry, AssetStore(tmp_path / 'knowledge_bases'))


def put(service, **changes):
    args = dict(document=document(), version_id='v1', source=SOURCE, create_kb=kb(),
                revision=revision(), asset_id='seed-v1-r1-md', kind='markdown', derived=MARKDOWN, unit_id='whole')
    args.update(changes)
    return service.register_document_with_derived(**args)


def source_only(service, **changes):
    args = dict(document=document(), version_id='v1', source=SOURCE, create_kb=kb())
    args.update(changes)
    return service.register_document_source(**args)


def counts(service):
    with service.registry.connection() as db:
        return {table: db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                for table in CoreRepositories._TABLES}


def target(service, ref):
    path = service.store.root.joinpath(*ref.storage_ref.split('/'))
    assert path.is_relative_to(PROJECT_ROOT / 'codex')
    return path


def reopened(service):
    return DocumentPersistence(Registry(service.registry.path), AssetStore(service.store.root))


def test_int_01_02_29_source_only_new_and_existing_kb(service):
    first = source_only(service)
    assert first.outcome == 'created' and first.registration_state == 'registered'
    item = first.registered
    assert item.version.ref == version()
    assert item.version.source_sha256 == hashlib.sha256(SOURCE).hexdigest()
    assert not item.revisions and not item.derived_assets and not item.units
    assert len(first.checks) == 1 and first.checks[0].kind == 'source'
    other = source_only(service, document=document(d='second').model_copy(update={'source_locator': 'other/index.md', 'source_base': 'other/'}), create_kb=None)
    assert other.registered.document.document_id == 'second'
    assert counts(service)['knowledge_bases'] == 1


def test_int_03_04_05_06_complete_real_roundtrip(service):
    result = put(service)
    item = result.registered
    assert item.revisions == (revision(),)
    assert item.derived_assets[0].version == version()
    assert item.derived_assets[0].processing_revision_id == 'r1'
    assert item.units[0].ref.content_asset == item.derived_assets[0].ref
    assert item.units[0].ref.version == version()
    assert item.units[0].kind == 'whole_document'
    fresh = reopened(service)
    assert fresh.get_registered_document_version(version()) == item
    assert fresh.read_registered_source(version()) == SOURCE
    assert fresh.read_registered_derived(version(), item.derived_assets[0].ref.asset_id) == MARKDOWN
    assert len(fresh.verify_registered_assets(version())) == 2
    with service.registry.connection() as db:
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION


def test_int_07_15_durable_identity_retry_and_extension(service):
    first = source_only(service)
    assert first.outcome == 'created'
    extended = put(service)
    assert extended.outcome == 'extended'
    before = counts(service)
    assert put(reopened(service)).outcome == 'recovered'
    assert counts(service) == before
    assert source_only(reopened(service)).registered == extended.registered
    assert source_only(reopened(service)).outcome == 'recovered'


def test_int_08_same_version_different_source_conflict(service):
    first = put(service)
    before = counts(service)
    with pytest.raises(RegistryConflict):
        put(reopened(service), source=b'different original')
    assert counts(service) == before
    assert service.read_registered_source(version()) == SOURCE
    assert target(service, first.registered.version.source_asset).read_bytes() == SOURCE


@pytest.mark.parametrize('change', [dict(derived=b'different'), dict(kind='docling_json', unit_id=None),
                                   dict(unit_id='other'), dict(revision=revision(r='r2'))])
def test_int_09_19_same_derived_identity_cannot_change_metadata(service, change):
    result = put(service)
    with pytest.raises(RegistryConflict):
        put(service, **change)
    assert service.get_registered_document_version(version()) == result.registered


def test_int_10_same_bytes_distinct_documents(service):
    a = source_only(service)
    b = source_only(service, document=document(d='different').model_copy(update={'source_locator': 'other/index.md', 'source_base': 'other/'}))
    assert a.registered.version.source_asset == b.registered.version.source_asset
    assert a.registered.version.ref != b.registered.version.ref
    assert counts(service)['documents'] == 2 and counts(service)['assets'] == 1


def test_int_11_30_versions_and_processing_revisions_do_not_drift(service):
    old = put(service)
    second = put(service, version_id='v2', source=SOURCE + b'Autumn update.\n',
                 revision=revision(version(v='v2')), asset_id='seed-v2-r1-md',
                 derived=b'# Autumn\n', previous_version_id='v1')
    assert second.registered.version.previous_version_id == 'v1'
    fresh = reopened(service)
    assert fresh.get_registered_document_version(version()) == old.registered
    assert fresh.get_registered_document_version(version(v='v2')) == second.registered
    assert fresh.read_registered_source(version()) == SOURCE
    assert fresh.read_registered_derived(version(v='v2'), 'seed-v2-r1-md') == b'# Autumn\n'
    extra = put(service, revision=revision(r='r2'), asset_id='seed-v1-r2-md', derived=b'# Revised text\n')
    assert extra.outcome == 'extended' and len(extra.registered.units) == 2
    assert fresh.read_registered_derived(version(), 'seed-v1-r1-md') == MARKDOWN
    assert fresh.read_registered_derived(version(), 'seed-v1-r2-md') == b'# Revised text\n'


def test_int_12_cross_kb_same_local_identity(service):
    a = put(service)
    b = put(service, document=document(k='other'), create_kb=kb('other'), revision=revision(version(k='other')))
    assert a.registered.version.source_asset.sha256 == b.registered.version.source_asset.sha256
    assert a.registered.version.source_asset.storage_ref != b.registered.version.source_asset.storage_ref
    assert reopened(service).read_registered_source(version(k='other')) == SOURCE
    with pytest.raises(RegistryNotFound):
        service.get_registered_document_version(version(k='missing'))


def fail_at(point):
    def fault(stage):
        if stage == point:
            raise RuntimeError('injected ' + point)
    return fault


@pytest.mark.parametrize('point', ['after_files', 'after_version', 'after_derived', 'before_commit'])
def test_int_13_14_20_22_failures_leave_no_partial_metadata_then_recover(service, point):
    with pytest.raises(RuntimeError, match='injected'):
        put(service, _fault=fail_at(point))
    assert set(counts(service).values()) == {0}
    with pytest.raises(RegistryNotFound):
        reopened(service).get_registered_document_version(version())
    files = [p for p in service.store.root.rglob('*') if p.is_file() and p.suffix != '.part']
    assert len(files) == 3  # complete Source, Derived, claim; not registered
    identities = {p: p.stat().st_ino for p in files}
    assert put(reopened(service)).outcome == 'created'
    assert all(p.stat().st_ino == inode for p, inode in identities.items())


def test_int_14_real_unit_constraint_error_rolls_back_all_metadata(service, monkeypatch):
    original = CoreRepositories.register_retrieval_unit

    def wrong_revision(repo, unit):
        broken = unit.model_copy(update={'ref': unit.ref.model_copy(update={'content_revision_id': 'absent'})})
        return original(repo, broken)

    with monkeypatch.context() as patch:
        patch.setattr(CoreRepositories, 'register_retrieval_unit', wrong_revision)
        with pytest.raises(RegistryConstraintError):
            put(service)
    assert set(counts(service).values()) == {0}
    assert put(reopened(service)).outcome == 'created'


def test_int_15_commit_response_loss_recovers_persisted_result(service):
    with pytest.raises(RuntimeError, match='after_commit'):
        put(service, _fault=fail_at('after_commit'))
    before = counts(service)
    assert before['retrieval_units'] == 1
    result = put(reopened(service))
    assert result.outcome == 'recovered'
    assert result.registered.version.ref == version()
    assert counts(service) == before


@pytest.mark.parametrize('derived', [False, True])
def test_int_16_17_each_read_rejects_tampered_files(service, derived):
    item = put(service).registered
    ref = item.derived_assets[0].ref if derived else item.version.source_asset
    target(service, ref).write_bytes(b'Tampered bytes')
    assert reopened(service).get_registered_document_version(version()) == item
    with pytest.raises(AssetIntegrityError):
        reopened(service).verify_registered_assets(version())
    with pytest.raises(AssetIntegrityError):
        reopened(service).read_registered_source(version())
    with pytest.raises((AssetIntegrityError, AssetConflict)):
        put(reopened(service))
    assert target(service, ref).read_bytes() == b'Tampered bytes'


@pytest.mark.parametrize('derived', [False, True])
def test_int_18_missing_files_fail_closed(service, derived):
    item = put(service).registered
    ref = item.derived_assets[0].ref if derived else item.version.source_asset
    path = target(service, ref)
    path.rename(path.with_name(path.name + '.missing-for-test'))
    with pytest.raises(AssetMissing):
        reopened(service).verify_registered_assets(version())
    with pytest.raises(AssetMissing):
        reopened(service).read_registered_derived(version(), 'seed-v1-r1-md')


@pytest.mark.parametrize('ref', [version(k='wrong'), version(d='wrong'), version(v='wrong')])
def test_int_19_wrong_revision_source_rejected_before_files(service, ref):
    with pytest.raises(PersistenceInputError):
        put(service, revision=revision(ref))
    assert not service.store.root.exists()
    assert set(counts(service).values()) == {0}


def test_int_19_wrong_kb_creation_and_previous_version(service):
    with pytest.raises(PersistenceInputError):
        put(service, create_kb=kb('wrong'))
    with pytest.raises(RegistryNotFound):
        put(service, previous_version_id='missing')
    with pytest.raises(RegistryNotFound):
        put(service, create_kb=None)
    assert not service.store.root.exists()


def test_int_20_28_unregistered_store_asset_never_becomes_registered_content(service):
    ref = service.store.put_source('c', SOURCE)
    assert service.store.read_asset('c', ref) == SOURCE
    with pytest.raises(RegistryNotFound):
        service.read_registered_source(version())
    with pytest.raises(RegistryNotFound):
        service.read_registered_derived(version(), ref.asset_id)
    assert set(counts(service).values()) == {0}


def test_int_21_22_claim_without_payload_retries_same_identity(service):
    def fault(stage, path):
        if stage == 'after_claim':
            raise OSError('injected payload write failure')
    with pytest.raises(OSError, match='payload'):
        put(service, _asset_fault=fault)
    assert set(counts(service).values()) == {0}
    claims = list(service.store.root.rglob('_claims/*.json'))
    assert len(claims) == 1
    assert not list(service.store.root.rglob('markdown/*'))
    with pytest.raises(AssetConflict):
        put(reopened(service), derived=b'cannot take over reserved identity')
    result = put(reopened(service))
    assert result.outcome == 'created'
    assert service.read_registered_derived(version(), 'seed-v1-r1-md') == MARKDOWN


@pytest.mark.parametrize('point', ['after_files', 'after_version', 'after_commit'])
def test_int_23_abrupt_process_exit_reopens_and_retries(service, point):
    code = '''
import os,sys
from pathlib import Path
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.domain.contracts import Document,KnowledgeBase
s=DocumentPersistence(Registry(Path(sys.argv[1])),AssetStore(Path(sys.argv[2])))
def crash(stage):
    if stage == sys.argv[3]: os._exit(73)
s.register_document_source(Document(kb_id='c',document_id='seeds',source_locator='library/index.md',source_base='library/'),
 'v1',Path(sys.argv[4]).read_bytes(),create_kb=KnowledgeBase(kb_id='c',name='Original synthetic seed library',status='active',config_revision='1'),_fault=crash)
'''
    result = subprocess.run([sys.executable, '-c', code, str(service.registry.path), str(service.store.root), point,
                             str(FIXTURES / 'kb_c/index.md')], capture_output=True, text=True, timeout=20,
                            creationflags=subprocess.CREATE_NO_WINDOW, cwd=PROJECT_ROOT)
    assert result.returncode == 73, result.stderr
    fresh = reopened(service)
    result = source_only(fresh)
    assert result.outcome == ('recovered' if point == 'after_commit' else 'created')
    assert fresh.read_registered_source(version()) == SOURCE
    assert counts(service)['document_versions'] == 1


def test_int_23_independent_interpreter_reads_complete_derived_graph(service):
    item = put(service).registered
    code = '''
import sys,json
from pathlib import Path
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.domain.contracts import VersionRef
s=DocumentPersistence(Registry(Path(sys.argv[1])),AssetStore(Path(sys.argv[2])))
v=VersionRef(kb_id='c',document_id='seeds',version_id='v1')
i=s.get_registered_document_version(v)
assert len(i.units)==len(i.derived_assets)==len(i.revisions)==1
assert s.read_registered_source(v)==Path(sys.argv[3]).read_bytes()
assert s.read_registered_derived(v,'seed-v1-r1-md')==bytes.fromhex(sys.argv[4])
print(json.dumps([c.actual_sha256 for c in s.verify_registered_assets(v)]))
'''
    result = subprocess.run([sys.executable, '-c', code, str(service.registry.path), str(service.store.root),
                             str(FIXTURES / 'kb_c/index.md'), MARKDOWN.hex()], cwd=PROJECT_ROOT,
                            capture_output=True, text=True, timeout=20, check=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert json.loads(result.stdout) == [item.version.source_sha256, item.derived_assets[0].ref.sha256]


def test_int_24_b_html_locator_is_independent_from_hash_path(service):
    for d, locator, base, filename in [('index', 'pages/index.html', 'pages/', 'index.html'),
                                       ('other-index', 'archive/index.html', 'archive/', 'guide.html')]:
        doc = Document(kb_id='b', document_id=d, source_locator=locator, source_base=base)
        result = source_only(service, document=doc, create_kb=kb('b'),
                             source=(FIXTURES / 'kb_b' / filename).read_bytes())
        assert result.registered.document == doc
        assert locator not in result.registered.version.source_asset.storage_ref
        assert reopened(service).read_registered_source(version('b', d)) == (FIXTURES / 'kb_b' / filename).read_bytes()
    url_doc = Document(kb_id='b', document_id='url-provenance',
                       source_locator='https://example.invalid/site/index.html', source_base='https://example.invalid/site/')
    source_only(service, document=url_doc, create_kb=None)
    assert counts(service)['documents'] == 3  # no fetch, link extraction or name merge


@pytest.mark.parametrize('conflict,with_derived', [(False, False), (True, False), (False, True)])
def test_int_25_26_concurrent_requests_have_one_atomic_metadata_result(service, conflict, with_derived):
    barrier = Barrier(2, timeout=10)

    def persist(index):
        def ready(point):
            if point == 'after_files':
                barrier.wait()
        try:
            register = put if with_derived else source_only
            return register(reopened(service), source=SOURCE + (str(index).encode() if conflict else b''), _fault=ready)
        except RegistryConflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(persist, i) for i in range(2)]
        results = [f.result(timeout=20) for f in futures]
    successes = [r for r in results if r is not None]
    if conflict:
        assert len(successes) == 1
        assert service.read_registered_source(version()) in (SOURCE + b'0', SOURCE + b'1')
    else:
        assert sorted(r.outcome for r in successes) == ['created', 'recovered']
        assert successes[0].registered == successes[1].registered
    assert counts(service)['document_versions'] == counts(service)['documents'] == 1
    assert counts(service)['assets'] == (2 if with_derived else 1)


def test_int_27_registry_kind_vs_physical_kind_mismatch(service):
    # Legal V1 metadata can point to real bytes with a different kind. The
    # integration verifier must inspect Store semantics instead of trusting FK.
    item = put(service).registered
    ref = service.store.put_derived('c', 'wrong-kind', 'markdown', b'{}')
    with service.registry.transaction() as repo:
        repo.register_asset(ref)
        repo.register_derived_asset(DerivedAsset(ref=ref, version=version(), processing_revision_id='r1',
                                    kind='docling_json', processor=revision().processor, processor_version='1'))
    with pytest.raises(PersistenceIntegrityError, match='Kind'):
        reopened(service).verify_registered_assets(version())
    assert target(service, item.version.source_asset).read_bytes() == SOURCE


def test_int_27_source_ref_is_not_allowed_to_point_at_derived(service):
    ref = service.store.put_derived('c', 'not-source', 'markdown', b'source?')
    with service.registry.transaction() as repo:
        repo.create_knowledge_base(kb())
        repo.create_document(document())
        repo.register_asset(ref)
        repo.create_document_version(DocumentVersion(ref=version(), source_sha256=ref.sha256, source_asset=ref))
    with pytest.raises(PersistenceIntegrityError, match='Source'):
        service.verify_registered_assets(version())


def test_int_27_registry_storage_ref_mismatch_rejected_by_real_store(service):
    ref = service.store.put_source('c', SOURCE)
    bad = ref.model_copy(update={'storage_ref': 'registry.sqlite3'})
    with service.registry.transaction() as repo:
        repo.create_knowledge_base(kb())
        repo.create_document(document())
        repo.register_asset(bad)
        repo.create_document_version(DocumentVersion(ref=version(), source_sha256=bad.sha256, source_asset=bad))
    from agentic_rag.assets import AssetPathError
    with pytest.raises(AssetPathError):
        service.verify_registered_assets(version())


def test_int_19_28_asset_from_other_version_cannot_be_read(service):
    put(service)
    second_document = document(d='second').model_copy(update={'source_locator': 'library/second.md'})
    source_only(service, document=second_document)
    with pytest.raises(RegistryNotFound):
        service.read_registered_derived(version(d='second'), 'seed-v1-r1-md')
    with pytest.raises(RegistryConflict):
        put(service, document=second_document, revision=revision(version(d='second')))


def test_json_derived_has_no_fake_text_unit(service):
    result = put(service, kind='docling_json', derived=b'{"synthetic":true}', asset_id='seed-json', unit_id=None)
    assert not result.registered.units
    assert result.checks[1].kind == 'docling_json'
    assert put(service, kind='docling_json', derived=b'{"synthetic":true}', asset_id='seed-json', unit_id=None).outcome == 'recovered'


@pytest.mark.parametrize('changes', [dict(unit_id=None), dict(kind='docling_json'), dict(derived='bad'),
                                    dict(asset_id='../outside'), dict(source=bytearray(b'bad')),
                                    dict(revision=None), dict(derived=None)])
def test_invalid_requests_do_not_write_any_files(service, changes):
    with pytest.raises((ContractError, TypeError, ValueError)):
        put(service, **changes)
    assert not service.store.root.exists()
    assert set(counts(service).values()) == {0}


@pytest.mark.parametrize('locator,base', [('../outside.md', None), ('C:/private.md', None),
    ('//server/share', None), ('safe.md', 'https://example.invalid/'),
    ('safe.md', 'directory'), ('https://user:secret@example.invalid/x', None),
    ('safe.md', '../'), ('%2e%2e/private.md', None), ('safe.md\n', None)])
def test_invalid_source_provenance_rejected_before_files(service, locator, base):
    doc = document().model_copy(update={'source_locator': locator, 'source_base': base})
    with pytest.raises(PersistenceInputError):
        source_only(service, document=doc)
    assert not service.store.root.exists()


def test_size_checks_all_inputs_before_source_write(service):
    small = DocumentPersistence(service.registry, AssetStore(service.store.root, max_asset_bytes=len(SOURCE)))
    with pytest.raises(AssetSizeError):
        put(small, derived=b'x' * (len(SOURCE) + 1))
    assert not service.store.root.exists()


def test_file_io_and_hash_verification_never_hold_sqlite_write_lock(service, monkeypatch):
    for name in ('put_source', 'put_derived', 'verify_asset', 'read_asset'):
        original = getattr(service.store, name)

        def outside_transaction(*args, _original=original, **kwargs):
            with service.registry.connection() as db:
                db.execute('PRAGMA busy_timeout=1')
                db.execute('BEGIN IMMEDIATE')  # separate connection must get lock
                db.rollback()
            return _original(*args, **kwargs)
        monkeypatch.setattr(service.store, name, outside_transaction)
    assert put(service).registration_state == 'registered'


def test_post_commit_verification_failure_is_not_returned_as_success(service):
    def corrupt(stage):
        if stage == 'after_commit':
            item = service.get_registered_document_version(version())
            target(service, item.derived_assets[0].ref).write_bytes(b'corrupted after commit')
    with pytest.raises(AssetIntegrityError):
        put(service, _fault=corrupt)
    assert counts(service)['retrieval_units'] == 1  # committed truth retained
    with pytest.raises((AssetConflict, AssetIntegrityError)):
        put(reopened(service))


def test_whole_unit_reference_relationship_validator_rejects_recombination(service):
    item = put(service).registered
    wrong = item.units[0].model_copy(update={'ref': item.units[0].ref.model_copy(update={'content_revision_id': 'r2'})})
    with pytest.raises(PersistenceIntegrityError):
        service._relationships(replace(item, units=(wrong,)))


@pytest.mark.parametrize('first', ['agentic_rag.assets', 'agentic_rag.ingestion.persistence',
                                  'agentic_rag.repository.local'])
def test_fresh_interpreter_import_order_preserves_legacy_compatibility(first):
    code = '''
import importlib,sys
importlib.import_module(sys.argv[1])
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.assets import AssetStore
from agentic_rag.repository.local import LocalFileDocumentRepository
print('Import order OK')
'''
    result = subprocess.run([sys.executable, '-c', code, first], capture_output=True, text=True,
                            timeout=20, cwd=PROJECT_ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == 'Import order OK'
