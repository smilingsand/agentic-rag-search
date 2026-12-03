import json
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document
from agentic_rag.kb_lifecycle import create_kb, delete_empty_kb, list_kbs
from tests.support.legacy_kb_admin import main
from agentic_rag.kb_lifecycle import _check_catalog_unbound as real_catalog_check
from agentic_rag.registry import Registry
from test_kb_admin_lifecycle import isolated_registry_io

pytestmark = pytest.mark.usefixtures('isolated_registry_io')

@pytest.fixture
def targets(tmp_path, monkeypatch):
    monkeypatch.setattr('agentic_rag.kb_lifecycle._check_catalog_unbound', lambda _: None)
    root = tmp_path / 's'
    return Registry(root / 'registry.sqlite3'), AssetStore(root)

def test_create_repeat_isolation(targets):
    registry, store = targets
    first = create_kb(registry, store, kb_id='KB_C_02', kb_type='C', namespace='a' * 32)
    assert first['status'] == 'created' and first['published'] is False and first['type_persisted'] is False
    path = store.root / store._kb('KB_C_02')
    assert path.is_dir() and not list(path.iterdir())
    (path / 'keep').write_text('preserved')
    assert create_kb(registry, store, kb_id='KB_C_02', kb_type='C')['status'] == 'exists'
    assert (path / 'keep').read_text() == 'preserved'
    second = create_kb(registry, store, kb_id='KB_B_02', kb_type='B')
    assert first['kb_asset_directory'] != second['kb_asset_directory']
    rows = list_kbs(registry, store)['knowledge_bases']
    assert [row['kb_id'] for row in rows] == ['KB_B_02', 'KB_C_02']
    assert all(row['documents'] == 0 and row['active_publication_id'] is None for row in rows)
    with registry.connection() as db:
        for table in ('publications', 'index_definitions', 'query_sessions'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0

@pytest.mark.parametrize('kb_id', ['', '../bad', 'a/b', 'contains space', 'a' * 97])
def test_invalid_id_no_writes(targets, kb_id):
    registry, store = targets
    with pytest.raises(ValueError):
        create_kb(registry, store, kb_id=kb_id, kb_type='C', namespace='a' * 32)
    assert not registry.path.exists()

def test_reject_unowned_root_and_binding(targets):
    registry, store = targets
    store.root.mkdir()
    (store.root / 'unowned').write_text('keep')
    with pytest.raises(ValueError, match='nonempty'):
        create_kb(registry, store, kb_id='C', kb_type='C', namespace='a' * 32)
    assert not registry.path.exists()
    (store.root / 'unowned').unlink()
    create_kb(registry, store, kb_id='C', kb_type='C', namespace='a' * 32)
    with pytest.raises(ValueError, match='binding'):
        create_kb(registry, store, kb_id='D', kb_type='C', namespace='b' * 32)
    assert len(list_kbs(registry, store)['knowledge_bases']) == 1

def test_cli_create_list_and_status(targets, capsys):
    registry, store = targets
    root = str(store.root)
    assert main(['new', '--storage-root', root, '--kb', 'KB_C_02', '--type', 'C', '--namespace', '1' * 32]) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'created'
    assert main(['status', '--storage-root', root, '--kb', 'KB_C_02']) == 0
    assert json.loads(capsys.readouterr().out)['knowledge_bases'][0]['kb_id'] == 'KB_C_02'
    assert main(['list', '--storage-root', root]) == 0
    assert len(json.loads(capsys.readouterr().out)['knowledge_bases']) == 1

def test_reject_path_escape_and_delete_requires_candidate_workflow():
    from agentic_rag.kb_storage import _isolated_targets
    from agentic_rag.kb_workflow import plan_workflow, preflight
    with pytest.raises(ValueError):
        _isolated_targets('codex/../knowledge_bases')
    with pytest.raises(ValueError, match='candidate preparation'):
        preflight(plan_workflow('delete'))


def test_existing_v4_bootstrap_remains_compatible(targets):
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    registry, store = targets
    bootstrap_new_registry(kb_id='old', namespace='c' * 32, registry=registry, store=store, enabled=True)
    created = create_kb(registry, store, kb_id='new', kb_type='C')
    assert created['status'] == 'created'
    with registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
        assert db.execute('SELECT count(*) FROM knowledge_bases').fetchone()[0] == 2


def test_publication_path_preflight_reports_limit(targets):
    from agentic_rag.kb_storage import _check_isolated_path_length
    _, store = targets
    long_store = AssetStore(store.root / ('a' * 80))
    with pytest.raises(ValueError, match='>= 260'):
        _check_isolated_path_length(long_store, 'KB_C_02')


def test_delete_empty_keeps_other_kb_and_guard(targets):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    create_kb(registry, store, kb_id='B', kb_type='B')
    result = delete_empty_kb(registry, store, kb_id='A', confirm='A')
    assert result['status'] == 'deleted' and result['asset_directory_removed']
    assert not (store.root / store._kb('A')).exists()
    assert (store.root / store._kb('B')).is_dir()
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM publication_environment').fetchone()[0] == 1
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
        with pytest.raises(Exception, match='Head cannot be deleted'):
            db.execute('DELETE FROM kb_heads WHERE kb_id=?', ('B',))
    assert [r['kb_id'] for r in list_kbs(registry, store)['knowledge_bases']] == ['B']
    with pytest.raises(ValueError, match='not found'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')
    assert create_kb(registry, store, kb_id='A', kb_type='C')['status'] == 'created'


def test_delete_rejects_document_and_nonempty_directory(targets):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    marker = store.root / store._kb('A') / 'keep'
    marker.write_text('safe')
    with pytest.raises(ValueError, match='not empty'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')
    marker.unlink()
    with registry.transaction() as repo:
        repo.create_document(Document(kb_id='A', document_id='d', source_locator='x', source_base=None))
    with pytest.raises(ValueError, match='documents'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')
    assert list_kbs(registry, store, 'A')['knowledge_bases'][0]['documents'] == 1


def test_delete_rejects_index_and_registered_asset(targets):
    from agentic_rag.domain.contracts import AssetRef, IndexDefinition
    from agentic_rag.registry.publications import PublicationRepositories
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    create_kb(registry, store, kb_id='B', kb_type='C')
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        repo = PublicationRepositories(db)
        repo.create_index_definition(IndexDefinition(kb_id='A', index_definition_id='i', backend='opensearch', strategy='bm25', schema_version='1'))
        repo.register_asset(AssetRef(kb_id='B', asset_id='asset', sha256='0' * 64, storage_ref='placeholder'))
        db.commit()
    for kb in ('A', 'B'):
        with pytest.raises(ValueError, match='associated'):
            delete_empty_kb(registry, store, kb_id=kb, confirm=kb)


def test_delete_rollback_restores_trigger_and_rows(targets):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    with registry.connection() as db:
        original = db.execute("SELECT sql FROM sqlite_master WHERE name='preserve_kb_head'").fetchone()[0]
        db.execute("CREATE TRIGGER test_fail BEFORE DELETE ON knowledge_bases BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    with pytest.raises(Exception, match='injected failure'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')
    with registry.connection() as db:
        assert db.execute("SELECT sql FROM sqlite_master WHERE name='preserve_kb_head'").fetchone()[0] == original
        assert db.execute("SELECT count(*) FROM kb_heads WHERE kb_id='A'").fetchone()[0] == 1
        with pytest.raises(Exception, match='Head cannot be deleted'):
            db.execute("DELETE FROM kb_heads WHERE kb_id='A'")
    assert (store.root / store._kb('A')).is_dir()
    assert len(list_kbs(registry, store, 'A')['knowledge_bases']) == 1


def test_delete_busy_writer_fails_without_changes(targets):
    import sqlite3
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    competing = Registry(registry.path, busy_timeout_ms=20)
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            delete_empty_kb(competing, store, kb_id='A', confirm='A')
        db.rollback()
    assert len(list_kbs(registry, store, 'A')['knowledge_bases']) == 1
    with registry.connection() as db:
        with pytest.raises(Exception, match='Head cannot be deleted'):
            db.execute("DELETE FROM kb_heads WHERE kb_id='A'")


def test_delete_cli_confirmation(targets, capsys):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    root = str(store.root)
    with pytest.raises(SystemExit):
        main(['drop', '--storage-root', root, '--kb', 'A', '--confirm', 'B'])
    with pytest.raises(SystemExit):
        main(['drop', '--storage-root', root, '--kb', 'A'])
    assert main(['drop', '--storage-root', root, '--kb', 'A', '--confirm', 'A']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'deleted'


def test_delete_directory_cleanup_failure_is_reported(targets, monkeypatch):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    def fail(_):
        raise PermissionError('injected')
    monkeypatch.setattr(type(store.root), 'rmdir', fail)
    result = delete_empty_kb(registry, store, kb_id='A', confirm='A')
    assert result['status'] == 'deleted' and result['asset_directory_removed'] is False
    assert (store.root / store._kb('A')).exists()


def test_delete_catalog_reference_blocks(targets, monkeypatch):
    from agentic_rag import kb_lifecycle, kb_catalog, config
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    catalog = store.root / 'catalog.json'
    catalog.write_text(json.dumps({'knowledge_bases': [{'kb_id': 'A', 'name': 'A', 'query_config': 'configs/query.json'}]}))
    monkeypatch.setattr(config, 'runtime_value', lambda name: str(catalog))
    monkeypatch.setattr(kb_lifecycle, '_check_catalog_unbound', real_catalog_check)
    with pytest.raises(ValueError, match='catalog'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')


def test_delete_rejects_active_publication_and_session(targets):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    sha = '0' * 64
    namespace = 'a' * 32
    evidence = json.dumps({'environment': 'production', 'namespace': namespace, 'kb_id': 'A', 'publication_id': 'p', 'generation_id': 'g', 'manifest_sha256': sha})
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("INSERT INTO assets(kb_id,asset_id,sha256,storage_ref) VALUES (?,?,?,?)", ('A', 'm', sha, 'synthetic'))
        db.execute("INSERT INTO index_definitions VALUES (?,?,?,?,?)", ('A', 'i', 'opensearch', 'bm25', '1'))
        db.execute("INSERT INTO index_generations VALUES (?,?,?,?,?,?)", ('A', 'g', 'i', '1', 1, 'synthetic-index'))
        db.execute("INSERT INTO publications VALUES (?,?,?,?,?,?,?)", ('A', 'p', 'g', None, 0, 'm', sha))
        db.execute("INSERT INTO publication_validations VALUES (?,?,?,?,?,?,?)", ('A', 'p', 'g', sha, 'production', namespace, evidence))
        db.execute("UPDATE kb_heads SET active_publication_id='p', revision=1 WHERE kb_id='A'")
        db.execute("INSERT INTO query_sessions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", ('s', 'l', 'o', '{}', sha, 'A', 'p', 'g', sha, 'production', namespace, 1, 1, 2, 3, 0, 'active'))
        db.commit()
    with pytest.raises(ValueError, match='Head is not empty'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')
    with registry.connection() as db:
        assert db.execute("SELECT count(*) FROM query_sessions WHERE kb_id='A'").fetchone()[0] == 1
        assert db.execute("SELECT active_publication_id FROM kb_heads WHERE kb_id='A'").fetchone()[0] == 'p'


def test_delete_refuses_invalid_id_and_modified_guard(targets):
    registry, store = targets
    create_kb(registry, store, kb_id='A', kb_type='C', namespace='a' * 32)
    with pytest.raises(ValueError, match='KB ID'):
        delete_empty_kb(registry, store, kb_id='../bad', confirm='../bad')
    with registry.connection() as db:
        db.execute('DROP TRIGGER preserve_kb_head')
        db.execute("CREATE TRIGGER preserve_kb_head BEFORE DELETE ON kb_heads BEGIN SELECT RAISE(ABORT, 'different'); END")
    with pytest.raises(ValueError, match='guard'):
        delete_empty_kb(registry, store, kb_id='A', confirm='A')
    assert len(list_kbs(registry, store, 'A')['knowledge_bases']) == 1
    with registry.connection() as db:
        with pytest.raises(Exception, match='different'):
            db.execute("DELETE FROM kb_heads WHERE kb_id='A'")


def test_status_effective_and_registered_counts_share_snapshot(targets, monkeypatch):
    from agentic_rag.registry.repositories import CoreRepositories
    registry, store = targets
    create_kb(registry, store, kb_id='c', kb_type='C', namespace='c' * 32)
    with registry.transaction() as repo:
        repo.create_document(Document(kb_id='c', document_id='pending', source_locator='pending.md'))
    original = CoreRepositories.list_effective_documents
    def checked(repo, kb_id):
        assert repo._db.in_transaction
        return original(repo, kb_id)
    monkeypatch.setattr(CoreRepositories, 'list_effective_documents', checked)
    row = list_kbs(registry, store, 'c')['knowledge_bases'][0]
    assert row['documents'] == row['registered_documents'] == 1
    assert row['active_publication_id'] is None  # An unpublished insert is effective.
