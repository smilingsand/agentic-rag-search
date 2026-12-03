"""Real SQLite metadata tests; never initialize the workspace production DB."""
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from pydantic import ValidationError

from agentic_rag.config import ConfigurationError
from agentic_rag.domain.contracts import (
    AssetRef, DerivedAsset, Document, DocumentRelation, DocumentVersion,
    InvalidAssetReference, KnowledgeBase, ProcessingRevision, RetrievalUnit, UnitRef, VersionRef,
)
from agentic_rag.registry import Registry, RegistryConflict, RegistryConstraintError, RegistryNotFound
from agentic_rag.registry import migrations
from agentic_rag.registry.db import DEFAULT_PATH, PROJECT_ROOT
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.registry.repositories import CoreRepositories


def bundle(kb='a', doc='document', version='v1', previous=None):
    ref = VersionRef(kb_id=kb, document_id=doc, version_id=version)
    source = AssetRef(kb_id=kb, asset_id=f'{doc}-{version}-source',
                      sha256=hashlib.sha256(f'Original synthetic {version}'.encode()).hexdigest(),
                      storage_ref=f'opaque-{kb}-{doc}-{version}-source')
    markdown = AssetRef(kb_id=kb, asset_id=f'{doc}-{version}-markdown',
                        sha256=hashlib.sha256(b'Synthetic derived content').hexdigest(),
                        storage_ref=f'opaque-{kb}-{doc}-{version}-markdown')
    return dict(
        kb=KnowledgeBase(kb_id=kb, name='Synthetic KB', status='active', config_revision='cfg1'),
        document=Document(kb_id=kb, document_id=doc, source_locator='pages/index.html', source_base='pages/'),
        source=source, markdown=markdown,
        version=DocumentVersion(ref=ref, source_sha256=source.sha256, source_asset=source, previous_version_id=previous),
        revision=ProcessingRevision(revision_id='r1', version=ref, processor='synthetic', processor_version='1'),
        derived=DerivedAsset(ref=markdown, version=ref, processing_revision_id='r1', kind='markdown',
                             processor='synthetic', processor_version='1'),
        unit=RetrievalUnit(ref=UnitRef(version=ref, unit_id='whole', content_revision_id='r1', content_asset=markdown),
                           kind='whole_document', locator='whole'),
        relation=DocumentRelation(relation_id=f'{doc}-{version}-link', source=ref, target_locator='guide.html'),
    )


def seed(repo, data):
    # One caller-owned transaction spans all metadata, ready for M1-C composition.
    repo.create_knowledge_base(data['kb'])
    repo.create_document(data['document'])
    repo.register_asset(data['source'])
    repo.register_asset(data['markdown'])
    repo.create_document_version(data['version'])
    repo.create_processing_revision(data['revision'])
    repo.register_derived_asset(data['derived'])
    repo.register_retrieval_unit(data['unit'])
    repo.register_document_relation(data['relation'])


@pytest.fixture
def registry(tmp_path):
    value = Registry(tmp_path / 'registry.sqlite3')
    value.initialize()
    return value


def registered_count(registry, table):
    with registry.connection() as db:
        return db.execute(f'SELECT count(*) FROM {table}').fetchone()[0]


def test_reg_01_02_new_database_version_and_connection_settings(registry):
    assert registry.path.is_file()
    with registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        assert db.execute('PRAGMA application_id').fetchone()[0] == migrations.APPLICATION_ID
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert db.execute('PRAGMA busy_timeout').fetchone()[0] == 3000
        assert db.execute('SELECT version FROM schema_migrations').fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        db.execute('SELECT 1')


def test_reg_03_repeated_migration_preserves_data(registry):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    with registry.connection() as db:
        before = tuple(db.iterdump())
    registry.initialize()
    registry.initialize()
    with registry.connection() as db:
        assert tuple(db.iterdump()) == before


@pytest.mark.parametrize('point', ['after_ddl', 'after_version_stamp'])
def test_reg_04_migration_failure_rolls_back_and_retry_initializes(tmp_path, monkeypatch, point):
    registry = Registry(tmp_path / 'registry.sqlite3')
    target = '_apply_v1' if point == 'after_ddl' else 'check_current'
    original = getattr(migrations, target)

    def injected(db):
        original(db)
        raise RuntimeError('injected migration failure')

    with monkeypatch.context() as patch:
        patch.setattr(migrations, target, injected)
        with pytest.raises(RuntimeError, match='injected'):
            registry.initialize()
    # Inspect only the isolated test file without requiring initialized schema.
    with sqlite3.connect(registry.path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 0
        assert db.execute('PRAGMA application_id').fetchone()[0] == 0
        assert db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall() == []
    registry.initialize()
    with registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION


@pytest.mark.parametrize('version', [-1, migrations.SCHEMA_VERSION + 1, 99])
def test_reg_05_unknown_or_newer_version_never_downgrades(registry, version):
    with registry.connection() as db:
        db.execute(f'PRAGMA user_version={version}')
    with pytest.raises(RegistrySchemaError):
        registry.initialize()
    with pytest.raises(RegistrySchemaError):
        with registry.connection():
            pass
    with sqlite3.connect(registry.path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == version
        assert db.execute('SELECT count(*) FROM schema_migrations').fetchone()[0] == migrations.SCHEMA_VERSION


def test_unrelated_database_and_inconsistent_migration_history_are_rejected(tmp_path, registry):
    unrelated = tmp_path / 'other' / 'registry.sqlite3'
    unrelated.parent.mkdir()
    with sqlite3.connect(unrelated) as db:
        db.execute('CREATE TABLE user_data(value TEXT)')
        db.execute("INSERT INTO user_data VALUES ('preserve me')")
    with pytest.raises(RegistrySchemaError):
        Registry(unrelated).initialize()
    with sqlite3.connect(unrelated) as db:
        assert db.execute('SELECT value FROM user_data').fetchone()[0] == 'preserve me'
    with registry.connection() as db:
        db.execute("UPDATE schema_migrations SET checksum='changed'")
    with pytest.raises(RegistrySchemaError):
        registry.initialize()


def test_reg_06_08_create_kb_document_and_read(registry):
    data = bundle()
    with registry.transaction() as repo:
        assert repo.create_knowledge_base(data['kb']) == data['kb']
        assert repo.create_document(data['document']) == data['document']
    with registry.transaction() as repo:
        assert repo.get_knowledge_base('a') == data['kb']
        assert repo.get_document('a', 'document') == data['document']
        assert repo.list_documents('a') == (data['document'],)
        with pytest.raises(RegistryNotFound):
            repo.get_document('b', 'document')


def test_reg_07_same_local_ids_are_scoped_by_kb(registry):
    a, b = bundle('a'), bundle('b')
    with registry.transaction() as repo:
        seed(repo, a)
        seed(repo, b)
    with registry.transaction() as repo:
        assert repo.get_document_version(a['version'].ref) == a['version']
        assert repo.get_document_version(b['version'].ref) == b['version']
        assert repo.list_documents('a') == (a['document'],)
        assert repo.list_documents('b') == (b['document'],)
        assert repo.get_asset('a', a['source'].asset_id).storage_ref != repo.get_asset('b', b['source'].asset_id).storage_ref


def test_reg_09_one_document_multiple_source_versions_and_processing_revisions(registry):
    first, second = bundle(), bundle(version='v2', previous='v1')
    with registry.transaction() as repo:
        seed(repo, first)
        seed(repo, second)
        reprocess = first['revision'].model_copy(update={'revision_id': 'r2', 'processor_version': '2'})
        repo.create_processing_revision(reprocess)
    with registry.transaction() as repo:
        assert repo.get_document_version(first['version'].ref) == first['version']
        assert repo.get_document_version(second['version'].ref).previous_version_id == 'v1'
        assert repo.get_processing_revision(first['version'].ref, 'r2').version == first['version'].ref
        assert repo.get_processing_revision(first['version'].ref, 'r1') == first['revision']


def test_reg_10_11_same_hash_and_same_name_do_not_merge_documents(registry):
    one, two = bundle(doc='one'), bundle(doc='two')
    assert one['source'].sha256 == two['source'].sha256
    two['document'] = two['document'].model_copy(update={'source_locator': 'other/index.html', 'source_base': 'other/'})
    assert Path(one['document'].source_locator).name == Path(two['document'].source_locator).name
    with registry.transaction() as repo:
        seed(repo, one)
        seed(repo, two)
    with pytest.raises(RegistryConflict):
        with registry.transaction() as repo:
            repo.create_document(one['document'].model_copy(update={'document_id': 'three'}))
    assert registered_count(registry, 'documents') == 2
    with registry.transaction() as repo:
        assert repo.get_document_version(one['version'].ref).ref != repo.get_document_version(two['version'].ref).ref


def test_reg_12_cross_kb_version_cannot_use_other_document(registry):
    a, b = bundle('a'), bundle('b')
    with registry.transaction() as repo:
        seed(repo, a)
        repo.create_knowledge_base(b['kb'])
        repo.register_asset(b['source'])
    with pytest.raises(RegistryConstraintError):
        with registry.transaction() as repo:
            repo.create_document_version(b['version'])  # B owns no Document
    with pytest.raises(InvalidAssetReference):
        with registry.transaction() as repo:
            repo.create_document_version(a['version'].model_copy(update={'ref': b['version'].ref}))
    assert registered_count(registry, 'document_versions') == 1


def test_reg_13_14_15_revision_derived_and_unit_relationships(registry):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    with registry.transaction() as repo:
        assert repo.get_processing_revision(data['version'].ref, 'r1') == data['revision']
        assert repo.get_derived_asset('a', data['markdown'].asset_id) == data['derived']
        assert repo.get_retrieval_unit(data['unit'].ref) == data['unit']
        assert repo.asset_registration_state('a', data['markdown'].asset_id) == 'registered'
        with pytest.raises(RegistryConflict):
            repo.get_retrieval_unit(data['unit'].ref.model_copy(update={
                'content_asset': data['markdown'].model_copy(update={'sha256': '0' * 64})}))
    # This metadata does not assert source/derived files exist anywhere.
    assert not (registry.path.parent / data['source'].storage_ref).exists()


@pytest.mark.parametrize('bad', ['revision_version', 'derived_processor', 'unit_revision', 'relation_target', 'previous_version'])
def test_reg_16_scoped_foreign_keys_reject_inconsistent_metadata(registry, bad):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    with pytest.raises((RegistryConstraintError, RegistryNotFound)):
        with registry.transaction() as repo:
            if bad == 'revision_version':
                repo.create_processing_revision(data['revision'].model_copy(update={
                    'version': data['version'].ref.model_copy(update={'version_id': 'missing'})}))
            elif bad == 'derived_processor':
                extra = data['markdown'].model_copy(update={'asset_id': 'extra'})
                repo.register_asset(extra)
                repo.register_derived_asset(data['derived'].model_copy(update={'ref': extra, 'processor_version': '999'}))
            elif bad == 'unit_revision':
                repo.register_retrieval_unit(data['unit'].model_copy(update={
                    'ref': data['unit'].ref.model_copy(update={'content_revision_id': 'missing'})}))
            elif bad == 'relation_target':
                repo.register_document_relation(data['relation'].model_copy(update={
                    'relation_id': 'bad', 'target': data['version'].ref.model_copy(update={'document_id': 'missing'})}))
            else:
                second = bundle(version='v2', previous='missing')
                repo.register_asset(second['source'])
                repo.create_document_version(second['version'])
    with registry.connection() as db:
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 1


def test_reg_16_constraints_are_sqlite_constraints_not_only_pydantic(registry):
    with registry.connection() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO documents VALUES ('missing','doc','same.html',NULL)")
    with registry.transaction() as repo:
        seed(repo, bundle())
        repo.create_knowledge_base(bundle('b')['kb'])
        repo.create_document(bundle('b')['document'])
    with registry.connection() as db:
        for statement in [
            "INSERT INTO document_versions VALUES ('b','document','v2','" + bundle()['source'].sha256 + "','document-v1-source',NULL)",
            "INSERT INTO assets VALUES ('a','bad-hash','bad','opaque','registered')",
            "INSERT INTO assets VALUES ('a','fake-ready','" + 'a' * 64 + "','opaque','ready')",
            "INSERT INTO document_relations VALUES ('a','partial','document','v1','x','document',NULL,'links_to')",
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []


def test_reg_17_repeated_registration_is_idempotent_for_every_object(registry):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    with registry.connection() as db:
        before = tuple(db.iterdump())
    with registry.transaction() as repo:
        seed(repo, data)
        seed(repo, data)
    with registry.connection() as db:
        assert tuple(db.iterdump()) == before


@pytest.mark.parametrize('kind', ['kb', 'document', 'source', 'version', 'revision', 'derived', 'unit', 'relation'])
def test_reg_18_same_identity_different_metadata_is_conflict(registry, kind):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    mutations = dict(kb={'name': 'changed'}, document={'source_locator': 'renamed.html'},
                     source={'sha256': '0' * 64}, version={'previous_version_id': 'other'},
                     revision={'processor_version': '2'}, derived={'kind': 'docling_json'},
                     unit={'locator': 'different'}, relation={'target_locator': 'elsewhere.html'})
    with pytest.raises(RegistryConflict):
        with registry.transaction() as repo:
            operations = dict(kb=repo.create_knowledge_base, document=repo.create_document, source=repo.register_asset,
                              version=repo.create_document_version, revision=repo.create_processing_revision,
                              derived=repo.register_derived_asset, unit=repo.register_retrieval_unit,
                              relation=repo.register_document_relation)
            operations[kind](data[kind].model_copy(update=mutations[kind]))
    with registry.transaction() as repo:
        assert repo.get_knowledge_base('a') == data['kb']
        assert repo.get_document('a', 'document') == data['document']
        assert repo.get_document_version(data['version'].ref) == data['version']


@pytest.mark.parametrize('failure', ['application', 'constraint'])
def test_reg_19_composed_transaction_rolls_back_all_objects(registry, failure):
    with pytest.raises((RuntimeError, RegistryConstraintError)):
        with registry.transaction() as repo:
            seed(repo, bundle())
            if failure == 'application':
                raise RuntimeError('injected failure after multiple metadata writes')
            repo.create_document(Document(kb_id='missing', document_id='bad', source_locator='x'))
    for table in CoreRepositories._TABLES:
        assert registered_count(registry, table) == 0


def test_reg_20_reopen_and_lost_response_recover_by_stable_identity(registry):
    data = bundle()
    with pytest.raises(ConnectionError):
        with registry.transaction() as repo:
            seed(repo, data)
        raise ConnectionError('simulated response loss after successful COMMIT')
    reopened = Registry(registry.path)
    with reopened.transaction() as repo:
        seed(repo, data)
        assert repo.get_document_version(data['version'].ref) == data['version']
    code = '''
from pathlib import Path
import sys
from agentic_rag.registry import Registry
from agentic_rag.domain.contracts import VersionRef
with Registry(Path(sys.argv[1])).transaction() as repo:
    assert repo.get_document_version(VersionRef(kb_id='a', document_id='document', version_id='v1')).source_asset.kb_id == 'a'
print('persistent metadata recovered')
'''
    result = subprocess.run([sys.executable, '-c', code, str(registry.path)], cwd=PROJECT_ROOT,
                            capture_output=True, text=True, timeout=10, check=True)
    assert result.stdout.strip() == 'persistent metadata recovered'
    assert registered_count(registry, 'documents') == 1


def test_reg_21_path_boundaries_and_protected_names_are_rejected(tmp_path):
    assert Registry().path == DEFAULT_PATH  # construction never connects/initializes
    for path in (PROJECT_ROOT / 'src' / 'registry.sqlite3', PROJECT_ROOT / 'AGENTS.md',
                 PROJECT_ROOT.parent / 'agentic-rag-test_1' / 'registry.sqlite3',
                 tmp_path / '..' / 'registry.sqlite3', tmp_path / 'wrong.sqlite3'):
        with pytest.raises(ConfigurationError):
            Registry(path)


def test_reg_21_hardlinked_database_or_journal_is_rejected(tmp_path):
    original = tmp_path / 'preserve.bin'
    original.write_bytes(b'keep unchanged')
    linked = tmp_path / 'linked' / 'registry.sqlite3'
    linked.parent.mkdir()
    os.link(original, linked)
    with pytest.raises(ConfigurationError):
        Registry(linked)
    journal_db = tmp_path / 'journal' / 'registry.sqlite3'
    journal_db.parent.mkdir()
    os.link(original, Path(str(journal_db) + '-journal'))
    with pytest.raises(ConfigurationError):
        Registry(journal_db)
    assert original.read_bytes() == b'keep unchanged'


def test_reg_22_illegal_state_and_immutable_identity_updates_rejected(registry):
    with registry.transaction() as repo:
        seed(repo, bundle())
    with registry.connection() as db:
        for statement in ["UPDATE knowledge_bases SET status='published'",
                          "UPDATE knowledge_bases SET kb_id='changed'",
                          "UPDATE documents SET document_id='changed'",
                          "UPDATE document_versions SET source_sha256='" + '0' * 64 + "'",
                          "UPDATE processing_revisions SET processor_version='changed'",
                          "DELETE FROM document_versions",
                          "UPDATE assets SET registration_state='verified'"]:
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(statement)
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []


def test_reg_24_domain_roundtrip_for_all_supported_models(registry):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    with registry.transaction() as repo:
        recovered = dict(kb=repo.get_knowledge_base('a'), document=repo.get_document('a', 'document'),
            source=repo.get_asset('a', data['source'].asset_id), markdown=repo.get_asset('a', data['markdown'].asset_id),
            version=repo.get_document_version(data['version'].ref),
            revision=repo.get_processing_revision(data['version'].ref, 'r1'),
            derived=repo.get_derived_asset('a', data['markdown'].asset_id),
            unit=repo.get_retrieval_unit(data['unit'].ref), relation=repo.get_document_relation('a', data['relation'].relation_id))
    for name, original in data.items():
        assert recovered[name] == original
        assert type(original).model_validate_json(recovered[name].model_dump_json()) == original


def test_revalidate_bypassed_models_and_require_explicit_transaction(registry):
    data = bundle()
    with pytest.raises(ValidationError):
        with registry.transaction() as repo:
            repo.create_knowledge_base(data['kb'].model_copy(update={'status': 'ready'}))
    assert registered_count(registry, 'knowledge_bases') == 0
    with registry.connection() as db:
        with pytest.raises(RuntimeError, match='explicit transaction'):
            CoreRepositories(db).create_knowledge_base(data['kb'])


def test_no_implicit_database_creation_or_silent_adoption(tmp_path):
    uninitialized = Registry(tmp_path / 'fresh' / 'registry.sqlite3')
    with pytest.raises(sqlite3.OperationalError):
        with uninitialized.connection():
            pass
    assert not uninitialized.path.exists()
    foreign = Registry(tmp_path / 'foreign' / 'registry.sqlite3')
    foreign.path.parent.mkdir()
    with sqlite3.connect(foreign.path) as db:
        db.execute('PRAGMA application_id=123')
    with pytest.raises(RegistrySchemaError):
        foreign.initialize()


def test_registered_asset_storage_reference_is_not_silently_replaced(registry):
    data = bundle()
    with registry.transaction() as repo:
        seed(repo, data)
    wrong = data['version'].model_copy(update={'source_asset': data['source'].model_copy(update={'storage_ref': 'other'})})
    with pytest.raises(RegistryConflict):
        with registry.transaction() as repo:
            repo.create_document_version(wrong)


def test_resolved_relation_and_unit_parent_preserve_scoped_endpoints(registry):
    source, target, foreign = bundle(), bundle(doc='guide'), bundle('b', doc='foreign')
    target['document'] = target['document'].model_copy(update={'source_locator': 'pages/guide.html'})
    relation = DocumentRelation(relation_id='resolved', source=source['version'].ref,
                                target_locator='guide.html', target=target['version'].ref)
    child = RetrievalUnit(ref=source['unit'].ref.model_copy(update={'unit_id': 'section-1'}),
                          kind='section', locator='section-1', parent_unit_id='whole')
    with registry.transaction() as repo:
        for data in (source, target, foreign):
            seed(repo, data)
        assert repo.register_document_relation(relation) == relation
        assert repo.register_retrieval_unit(child) == child
    with registry.transaction() as repo:
        assert repo.get_document_relation('a', 'resolved').target == target['version'].ref
        assert repo.get_retrieval_unit(child.ref).parent_unit_id == 'whole'
    with registry.connection() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO document_relations VALUES ('a','cross','document','v1','foreign.html','foreign','v1','links_to')")
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []


def test_locator_ownership_scoped_to_kb_and_transactional(registry):
    with registry.transaction() as repo:
        repo.create_knowledge_base(bundle('a')['kb'])
        repo.create_knowledge_base(bundle('b')['kb'])
        repo.create_document(Document(kb_id='a', document_id='one', source_locator='site/index.html'))
        repo.create_document(Document(kb_id='b', document_id='two', source_locator='site/index.html'))
    with pytest.raises(RegistryConflict):
        with registry.transaction() as repo:
            repo.create_document(Document(kb_id='a', document_id='three', source_locator='SITE/INDEX.HTML'))
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM documents').fetchone()[0] == 2
