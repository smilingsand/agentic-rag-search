import json
import pytest

from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document
from tests.support.legacy_kb_admin import main
from agentic_rag.kb_storage import _manifest_path_budgets
from agentic_rag.registry import Registry

pytestmark = pytest.mark.usefixtures('isolated_registry_io')


@pytest.fixture
def isolated_registry_io(tmp_path_factory, monkeypatch):
    """Reject Registry I/O outside this run's synthetic tree and block networking."""
    import socket
    original = Registry.connection
    base = tmp_path_factory.getbasetemp().resolve()

    def connection(registry, *args, **kwargs):
        assert registry.path.resolve().is_relative_to(base), 'Registry access outside isolated tests'
        return original(registry, *args, **kwargs)

    def forbidden(*args, **kwargs):
        raise AssertionError('Real network forbidden in lifecycle tests')

    monkeypatch.setattr(Registry, 'connection', connection)
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)


@pytest.fixture
def cli_root(tmp_path, monkeypatch):
    monkeypatch.setattr('agentic_rag.kb_lifecycle._check_catalog_unbound', lambda _: None)
    return tmp_path / 'kbroot'


def test_admin_new_list_status_drop(cli_root, capsys):
    root = str(cli_root)
    common = ['--storage-root', root, '--kb', 'TEST_02']
    assert main(['new', *common, '--type', 'C', '--namespace', 'a' * 32]) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['status'] == 'created' and output['type_persisted'] is False
    assert output['namespace'] == 'a' * 32
    assert main(['status', *common]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status['namespace'] == 'a' * 32
    assert status['knowledge_bases'][0]['kb_id'] == 'TEST_02'
    assert main(['list', '--storage-root', root]) == 0
    assert json.loads(capsys.readouterr().out) == status
    with pytest.raises(SystemExit):
        main(['drop', *common, '--confirm', 'wrong'])
    with pytest.raises(SystemExit):
        main(['delete', *common])
    assert main(['drop', *common, '--force']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'deleted'


def test_admin_drop_refuses_nonempty(cli_root, capsys):
    root = str(cli_root)
    common = ['--storage-root', root, '--kb', 'TEST_02']
    assert main(['new', *common, '--type', 'C', '--namespace', 'b' * 32]) == 0
    capsys.readouterr()
    with Registry(cli_root / 'registry.sqlite3').transaction() as repo:
        repo.create_document(Document(kb_id='TEST_02', document_id='doc', source_locator='sample.md', source_base=None))
    with pytest.raises(SystemExit):
        main(['drop', *common, '--force'])
    assert 'documents' in capsys.readouterr().err
    with Registry(cli_root / 'registry.sqlite3').transaction() as repo:
        assert len(repo.list_documents('TEST_02')) == 1


@pytest.mark.parametrize('args', [
    ['new', '--kb', 'TEST_02', '--confirm', 'TEST_02'],
    ['drop', '--kb', 'TEST_02'],
    ['new', '--kb', 'TEST_02', '--type', 'C', '--dry-run'],
    ['new', '--kb', 'TEST_02', '--type', 'C', '--file', 'x'],
    ['drop', '--kb', 'TEST_02', '--confirm', 'TEST_02', '--namespace', 'a' * 32],
    ['insert', '--kb', 'TEST_02', '--type', 'C'],
    ['status'],
    ['list', '--kb', 'TEST_02'],
    ['list', '--namespace', 'a' * 32],
    ['status', '--kb', 'TEST_02', '--confirm', 'TEST_02'],
    ['status', '--kb', 'TEST_02', '--type', 'C'],
    ['list', '--file', 'x'],
    ['list', '--from', 'index'],
    ['list', '--until', 'parse'],
    ['list', '--workflow', 'token'],
    ['list', '--enable-production-indexing'],
    ['list', '--enable-production-bootstrap'],
    ['list', '--dry-run'],
    ['delete', '--kb', 'TEST_02', '--confirm', 'TEST_02'],
])
def test_lifecycle_invalid_options_rejected_before_open(args, monkeypatch):
    monkeypatch.setattr('agentic_rag.kb_admin._bootstrap_targets', lambda *a: pytest.fail('unexpected storage access'))
    with pytest.raises(SystemExit):
        main(args)


@pytest.mark.parametrize("root_length,expected", [(59, (241, 245, 250)), (71, (253, 257, 262))])
def test_manifest_and_backup_paths_on_isolated_filesystem(tmp_path_factory, root_length, expected):
    parent = tmp_path_factory.mktemp('p')
    count = root_length - len(str(parent)) - 1
    assert count > 0, 'Use a short --basetemp under codex/'
    store = AssetStore(parent / ('x' * count))
    assert len(str(store.root)) == root_length
    kb_id = 'TEST_02'
    asset_id = 'manifest-' + '0' * 64
    ref = store.put_derived(kb_id, asset_id, 'publication_manifest', b'synthetic manifest')
    payload = store.root / ref.storage_ref
    claim = store._claim_path(ref)
    backup = payload.with_suffix('.original')
    assert (len(str(payload)), len(str(claim)), len(str(backup))) == expected
    assert _manifest_path_budgets(store, kb_id) == (max(expected[:2]), expected[2])
    assert '/derived/manifest/' in ref.storage_ref
    assert payload.read_bytes() == b'synthetic manifest'
    assert claim.read_bytes() == store._claim_bytes(ref, 'publication_manifest')
    assert store.read_asset(kb_id, ref) == b'synthetic manifest'
    stage = 'create'
    try:
        with backup.open('xb') as stream:
            stream.write(b'test backup')
        stage = 'read'
        assert backup.read_bytes() == b'test backup'
        stage = 'delete'
        backup.unlink()
        print(f'isolated .original {expected[2]}-character create/read/delete: supported')
    except OSError as exc:
        print(f'isolated .original {expected[2]}-character {stage}: {type(exc).__name__}, errno={exc.errno}, winerror={getattr(exc, "winerror", None)}')
    payload.unlink()
    claim.unlink()
    assert not payload.exists() and not claim.exists()


def test_module_entrypoint_new_and_drop(cli_root, tmp_path):
    import os
    import subprocess
    import sys
    catalog = tmp_path / 'catalog.json'
    catalog.write_text('{"knowledge_bases": []}', encoding='utf-8')
    env = dict(os.environ, RAG_KB_CATALOG=str(catalog), PYTHONDONTWRITEBYTECODE='1')
    prefix = [sys.executable, '-B', str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py')]
    common = ['--storage-root', str(cli_root), '--kb', 'TEST_02']
    created = subprocess.run(prefix + ['new', *common, '--type', 'C', '--namespace', 'c' * 32], env=env, capture_output=True, text=True, timeout=30)
    assert created.returncode == 0, created.stderr
    assert json.loads(created.stdout)['status'] == 'created'
    for args in (['list', '--storage-root', str(cli_root)], ['status', *common]):
        inspected = subprocess.run(prefix + args, env=env, capture_output=True, text=True, timeout=30)
        assert inspected.returncode == 0, inspected.stderr
        result = json.loads(inspected.stdout)
        assert result['namespace'] == 'c' * 32
        assert [row['kb_id'] for row in result['knowledge_bases']] == ['TEST_02']
    deleted = subprocess.run(prefix + ['drop', *common, '--force'], env=env, capture_output=True, text=True, timeout=30)
    assert deleted.returncode == 0, deleted.stderr
    assert json.loads(deleted.stdout)['status'] == 'deleted'


def test_legacy_manifest_ref_read_and_retry(tmp_path_factory):
    import hashlib
    from agentic_rag.assets import AssetPathError
    from agentic_rag.domain.contracts import AssetRef
    store = AssetStore(tmp_path_factory.mktemp('l'))
    data = b'legacy synthetic manifest'
    checksum = hashlib.sha256(data).hexdigest()
    asset_id = 'manifest-' + 'a' * 64
    ref = store._derived_ref('TEST_02', asset_id, 'publication_manifest', checksum, _legacy_manifest=True)
    staged, digest = store._stage('TEST_02', data, None, limit=store.max_asset_bytes)
    claim_bytes = store._claim_bytes(ref, 'publication_manifest')
    claim_stage, claim_hash = store._stage('TEST_02', claim_bytes, None, limit=2048)
    store._install(claim_stage, store._claim_path(ref), claim_hash, limit=2048)
    store._install(staged, store._resolve('TEST_02', ref)[2], digest, limit=store.max_asset_bytes)
    assert '/derived/publication-manifest/' in ref.storage_ref
    assert store.read_asset('TEST_02', ref) == data
    assert store.put_derived('TEST_02', asset_id, 'publication_manifest', data) == ref
    from agentic_rag.assets import AssetConflict
    with pytest.raises(AssetConflict):
        store.put_derived('TEST_02', asset_id, 'publication_manifest', b'different bytes')
    assert store.read_asset('TEST_02', ref) == data
    new_ref = store._derived_ref('TEST_02', asset_id, 'publication_manifest', checksum)
    assert not (store.root / new_ref.storage_ref).exists()
    bad = AssetRef(kb_id='TEST_02', asset_id=asset_id, sha256=checksum, storage_ref=ref.storage_ref.replace(asset_id.encode('ascii').hex(), 'wrong'))
    with pytest.raises(AssetPathError):
        store.read_asset('TEST_02', bad)


def test_default_roots_and_legacy_explicit_compatibility():
    from agentic_rag.assets.store import DEFAULT_ROOT
    from agentic_rag.registry.db import DEFAULT_PATH, LEGACY_PATH, Registry
    from agentic_rag.storage_paths import LEGACY_ROOT
    assert DEFAULT_PATH == DEFAULT_ROOT / 'registry.sqlite3'
    assert DEFAULT_ROOT.name == 'kb'
    # Constructors validate paths but do not create or open either Registry.
    assert Registry().path == DEFAULT_PATH and AssetStore().root == DEFAULT_ROOT
    assert Registry(LEGACY_PATH).path == LEGACY_PATH and AssetStore(LEGACY_ROOT).root == LEGACY_ROOT


from test_m2_a_publication import platform, candidate


def test_old_published_manifest_survives_current_reader(platform, monkeypatch):
    original = platform.store._derived_ref
    def old_layout(kb_id, asset_id, kind, checksum, *, _legacy_manifest=False):
        return original(kb_id, asset_id, kind, checksum,
                        _legacy_manifest=(kind == 'publication_manifest'))
    monkeypatch.setattr(platform.store, '_derived_ref', old_layout)
    service, backend, manifest = candidate(platform, ready=True)
    ref = service.get_publication('c', 'p1').manifest
    assert '/derived/publication-manifest/' in ref.storage_ref
    monkeypatch.setattr(platform.store, '_derived_ref', original)
    assert service.get_manifest('c', 'p1') == manifest
    assert service.verify_query_publication('c', 'p1')[0] == manifest


def test_list_status_do_not_change_registry_or_assets(cli_root, capsys):
    common = ['--storage-root', str(cli_root)]
    assert main(['new', *common, '--kb', 'A', '--type', 'C', '--namespace', 'd' * 32]) == 0
    assert main(['new', *common, '--kb', 'B', '--type', 'B']) == 0
    capsys.readouterr()
    before = {p.relative_to(cli_root): p.read_bytes() for p in cli_root.rglob('*') if p.is_file()}
    for action, args, expected in (('list', [], ['A', 'B']), ('status', ['--kb', 'B'], ['B'])):
        assert main([action, *common, *args]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['namespace'] == 'd' * 32
        assert [row['kb_id'] for row in result['knowledge_bases']] == expected
    with pytest.raises(SystemExit) as exc:
        main(['status', *common, '--kb', 'missing'])
    assert exc.value.code == 2
    assert 'KB not found' in capsys.readouterr().err
    after = {p.relative_to(cli_root): p.read_bytes() for p in cli_root.rglob('*') if p.is_file()}
    assert before == after


@pytest.mark.parametrize('action', ['list', 'status'])
def test_inspection_does_not_initialize_missing_registry(cli_root, action, capsys):
    args = [action, '--storage-root', str(cli_root)]
    if action == 'status':
        args += ['--kb', 'missing']
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2
    assert 'kb_admin:' in capsys.readouterr().err
    assert not cli_root.exists()


def test_default_cli_uses_only_the_configured_store(cli_root, monkeypatch, capsys):
    from agentic_rag import production_default, storage_paths
    monkeypatch.setattr(storage_paths, 'DEFAULT_ROOT', cli_root)
    monkeypatch.setattr(production_default, '_runtime', lambda: {
        'root': cli_root, 'cluster_uuid': 'test-cluster', 'url': 'http://127.0.0.1:9210'})
    # The default store owns its namespace and type; callers cannot supply them.
    for extra in (['--type', 'C'], ['--namespace', 'e' * 32]):
        with pytest.raises(SystemExit):
            main(['new', '--kb', 'TEST_02', *extra])
        assert 'Invalid default administrator action options' in capsys.readouterr().err
        assert not cli_root.exists()
    assert main(['new', '--kb', 'TEST_02']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'created'
    marker = json.loads((cli_root / '.r2a8-isolated').read_text(encoding='utf-8'))
    for args in (['list'], ['status', '--kb', 'TEST_02']):
        assert main(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result['registry_path'] == str(cli_root / 'registry.sqlite3')
        assert result['namespace'] == marker['namespace']
        assert [row['kb_id'] for row in result['knowledge_bases']] == ['TEST_02']
