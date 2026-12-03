import importlib.util
import json
import shutil
import sqlite3
from pathlib import Path
import pytest
from agentic_rag.assets import AssetStore, AssetIntegrityError
from agentic_rag.domain.contracts import Document, KnowledgeBase
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.registry import Registry, migrations
from registry_history_fixture import copy_registry_fixture


def load_tool(monkeypatch):
    folder = Path(__file__).resolve().parents[2] / 'codex/m3_a'
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location('m3a_candidate_test', folder / 'prepare_candidate.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def source_graph(tmp_path_factory):
    root = tmp_path_factory.mktemp('p') / 's'
    root.mkdir()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('c-stage', 'manifest-' + '0' * 64, 'publication_manifest', '0' * 64)
    # Candidate uses a short sibling copy root (oXYZ/a).
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref))) + 3
    if longest >= 260:
        pytest.fail(f'Candidate path length {longest} >= 260; use shorter --basetemp')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    persistence = DocumentPersistence(registry, store)
    kb = KnowledgeBase(kb_id='c-stage', name='Synthetic', status='active', config_revision='1')
    items = []
    for i in range(8):
        name, doc, ver, data = f'{i}.md', f'd{i}', f'v{i}', f'# Item {i}\n'.encode()
        register_c_document(persistence, document=Document(kb_id='c-stage', document_id=doc, source_locator=name),
            version_id=ver, revision_id='c-text-1', source=data, extension='md', create_kb=kb)
        items.append((name, doc, ver, data))
    return root, items


@pytest.fixture
def source_platform(source_graph, monkeypatch):
    module = load_tool(monkeypatch)
    root, items = source_graph
    manifest = root.parent / 'synthetic.json'
    manifest.write_bytes(b'synthetic manifest')
    (root / module.OWNER_FILE).write_text(json.dumps({'format':'arp-m3a-isolated-v1', 'manifest_sha256':module.sha(manifest.read_bytes())}),encoding='utf-8')
    monkeypatch.setattr(module, 'REGISTRY_ROOT', root)
    monkeypatch.setattr(module, 'COPY_PARENT', root.parent)
    monkeypatch.setattr(module, 'prepare', lambda _: items)
    return module, root, manifest, items


@pytest.mark.parametrize('source_version', [3, 5, migrations.SCHEMA_VERSION])
def test_offline_candidate_isolated_and_exact(source_platform, source_version, monkeypatch):
    module, root, manifest, items = source_platform
    if source_version != migrations.SCHEMA_VERSION:
        # Build the old schema in a fresh directory, preserving the original fixture.
        original = root
        root = original.parent / f's{source_version}'
        root.mkdir()
        shutil.copytree(original / 'a', root / 'a')
        shutil.copyfile(original / module.OWNER_FILE, root / module.OWNER_FILE)
        with Registry(original / 'registry.sqlite3').connection() as source:
            with sqlite3.connect(root / 'registry.sqlite3') as target:
                copy_registry_fixture(source, target, source_version)
        monkeypatch.setattr(module, 'REGISTRY_ROOT', root)
    before = module.sha((root / 'registry.sqlite3').read_bytes())
    path, preview = module.create_candidate(manifest)
    assert path.parent == root.parent and path != root
    assert preview['environment'] == 'offline-test' and preview['production_ready'] is False
    assert len(preview['units']) == 8
    assert len({u['id'] for u in preview['units']}) == 8
    assert {u['document_id'] for u in preview['units']} == {item[1] for item in items}
    assert preview['physical_index_name'] == module.physical_index_name(module.IndexDefinition(**preview['definition']), 1)
    assert json.loads((path / 'preview.json').read_text(encoding='utf-8')) == preview
    assert module.sha((root / 'registry.sqlite3').read_bytes()) == before
    with sqlite3.connect((root / 'registry.sqlite3').resolve().as_uri() + '?mode=ro', uri=True) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == source_version
        assert db.execute('select count(*) from publication_environment').fetchone()[0] == 0
        assert db.execute('select count(*) from publications').fetchone()[0] == 0
    with Registry(path / 'registry.sqlite3').connection() as db:
        assert db.execute('select mode from publication_environment').fetchone()[0] == 'offline-test'
        assert db.execute('select count(*) from publications').fetchone()[0] == 1
        assert db.execute('select count(*) from publication_validations').fetchone()[0] == 0
        assert db.execute('select active_publication_id from kb_heads').fetchone()[0] is None
    # Tamper check uses the current schema; V3 copy compatibility was verified above.
    if source_version != migrations.SCHEMA_VERSION:
        return
    item = DocumentPersistence(Registry(root / 'registry.sqlite3'), AssetStore(root / 'a')).get_registered_document_version(
        module.VersionRef(kb_id='c-stage', document_id=items[0][1], version_id=items[0][2]))
    target = root / 'a' / item.version.source_asset.storage_ref
    target.write_bytes(b'tampered synthetic source')
    with pytest.raises(AssetIntegrityError):
        module.create_candidate(manifest)


def test_offline_candidate_refuses_bound_source(source_platform):
    module, root, manifest, _ = source_platform
    service = module.PublicationService.for_offline_tests(Registry(root / 'registry.sqlite3'), AssetStore(root / 'a'), object())
    with pytest.raises(ValueError, match='already bound'):
        module.create_candidate(manifest)


@pytest.mark.parametrize('corruption', ['future_version', 'checksum'])
def test_offline_candidate_rejects_unknown_or_unverified_schema(source_platform, corruption):
    import sqlite3
    from agentic_rag.registry.migrations import RegistrySchemaError
    module, root, manifest, _ = source_platform
    dbpath = root / 'registry.sqlite3'
    with sqlite3.connect(dbpath) as db:
        if corruption == 'future_version':
            db.execute(f'PRAGMA user_version={migrations.SCHEMA_VERSION + 1}')
        else:
            db.execute("UPDATE schema_migrations SET checksum='invalid' WHERE version=4")
    before = module.sha(dbpath.read_bytes())
    children = set(root.parent.iterdir())
    with pytest.raises((ValueError, RegistrySchemaError)):
        module.create_candidate(manifest)
    assert module.sha(dbpath.read_bytes()) == before
    assert set(root.parent.iterdir()) == children
