"""Synthetic M1 identity audits; no mapping table or apply permission."""
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.ingestion.source_identity import audit_source_identity
from agentic_rag.registry import Registry, RegistryConflict


def test_identity_audit_against_m1_and_transaction_rollback(tmp_path_factory):
    root = tmp_path_factory.mktemp('g')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    persistence = DocumentPersistence(registry, store)
    kb_a = KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1')
    kb_b = KnowledgeBase(kb_id='b', name='B', status='active', config_revision='1')
    doc = Document(kb_id='a', document_id='stable', source_locator='folder/file.md')
    saved = register_c_document(persistence, document=doc, version_id='v1', revision_id='r1',
                                source=b'# text', extension='md', create_kb=kb_a)
    with registry.transaction() as repo:
        repo.create_knowledge_base(kb_b)
        assert audit_source_identity(repo, doc) == 'existing'
        assert audit_source_identity(repo, Document(kb_id='b', document_id='stable', source_locator='folder/file.md')) == 'unbound'
        assert audit_source_identity(repo, Document(kb_id='a', document_id='new', source_locator='other.md')) == 'unbound'
        with pytest.raises(RegistryConflict):
            audit_source_identity(repo, Document(kb_id='a', document_id='other', source_locator='FOLDER/FILE.md'))
        with pytest.raises(RegistryConflict):
            audit_source_identity(repo, Document(kb_id='a', document_id='stable', source_locator='renamed.md'))
    with pytest.raises(RegistryConflict):
        with registry.transaction() as repo:
            repo.create_document(Document(kb_id='a', document_id='temporary', source_locator='temporary.md'))
            audit_source_identity(repo, Document(kb_id='a', document_id='other', source_locator='folder/file.md'))
    with registry.transaction() as repo:
        assert [d.document_id for d in repo.list_documents('a')] == ['stable']
        assert audit_source_identity(repo, doc) == 'existing'
    assert persistence.read_registered_source(saved.registered.version.ref) == b'# text'


def test_identity_rejects_unsafe_locators(tmp_path_factory):
    from agentic_rag.ingestion.persistence import PersistenceInputError
    root = tmp_path_factory.mktemp('h')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    with registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1'))
        for locator in ('../x.md', 'x%2emd', 'https://example.com/x.md'):
            with pytest.raises(PersistenceInputError):
                audit_source_identity(repo, Document(kb_id='a', document_id='d', source_locator=locator))


def test_m1_version_and_parser_revision_remain_scoped(tmp_path_factory):
    import hashlib
    from dataclasses import replace
    from agentic_rag.ingestion.c_pipeline import register_parsed_document
    from agentic_rag.ingestion.parsers import LocalTextParser, SourceSnapshot
    root = tmp_path_factory.mktemp('j')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    asset_ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(asset_ref))), len(str(store.root / asset_ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    service = DocumentPersistence(registry, store)
    kb = KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1')
    doc = Document(kb_id='a', document_id='stable', source_locator='a.md')
    parser = LocalTextParser('markdown')
    first_source = b'# first'
    first_parsed = parser.parse(SourceSnapshot(first_source, hashlib.sha256(first_source).hexdigest(), 'md'))
    first = register_parsed_document(service, document=doc, source=first_source, parsed=first_parsed, create_kb=kb)
    with registry.connection() as db:
        heads = [tuple(row) for row in db.execute('SELECT * FROM kb_heads')]
    second_source = b'# second'
    second_parsed = parser.parse(SourceSnapshot(second_source, hashlib.sha256(second_source).hexdigest(), 'md'))
    second = register_parsed_document(service, document=doc, source=second_source, parsed=second_parsed,
                                      previous_version_id=first.registered.version.ref.version_id)
    assert second.registered.version.ref != first.registered.version.ref
    alternate = replace(second_parsed, config_fingerprint='a' * 64)
    third = register_parsed_document(service, document=doc, source=second_source, parsed=alternate,
                                     previous_version_id=first.registered.version.ref.version_id)
    assert third.registered.version.ref == second.registered.version.ref
    assert len(third.registered.revisions) == 2
    assert service.read_registered_source(first.registered.version.ref) == first_source
    assert service.read_registered_source(second.registered.version.ref) == second_source
    with registry.connection() as db:
        assert [tuple(row) for row in db.execute('SELECT * FROM kb_heads')] == heads


def test_guarded_m1_registration_atomic_and_scoped(tmp_path_factory):
    import hashlib
    from agentic_rag.ingestion.c_pipeline import register_parsed_document
    from agentic_rag.ingestion.parsers import LocalTextParser, SourceSnapshot
    root = tmp_path_factory.mktemp('k')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    asset_ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(asset_ref))), len(str(store.root / asset_ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    service = DocumentPersistence(registry, store)
    source = b'# synthetic'
    parsed = LocalTextParser('markdown').parse(SourceSnapshot(source, hashlib.sha256(source).hexdigest(), 'md'))
    kb = KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1')
    doc = Document(kb_id='a', document_id='id1', source_locator='one.md')
    def register(document, create_kb=None):
        return register_parsed_document(service, document=document, source=source, parsed=parsed,
            create_kb=create_kb, enforce_c_source_identity=True)
    first = register(doc, kb)
    assert register(doc, kb).outcome == 'recovered'
    with registry.connection() as db:
        heads = [tuple(row) for row in db.execute('SELECT * FROM kb_heads')]
        before = db.execute('SELECT count(*) FROM documents').fetchone()[0]
    with pytest.raises(RegistryConflict):
        register(Document(kb_id='a', document_id='id2', source_locator='ONE.md'))
    with pytest.raises(RegistryConflict):
        register(Document(kb_id='a', document_id='id1', source_locator='moved.md'))
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM documents').fetchone()[0] == before
        assert [tuple(row) for row in db.execute('SELECT * FROM kb_heads')] == heads
    assert service.read_registered_source(first.registered.version.ref) == source
    kb_b = KnowledgeBase(kb_id='b', name='B', status='active', config_revision='1')
    second = register(Document(kb_id='b', document_id='id2', source_locator='one.md'), kb_b)
    assert second.registered.version.ref.kb_id == 'b'


def test_guarded_m1_concurrent_locator_ownership(tmp_path_factory):
    import hashlib
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from agentic_rag.ingestion.c_pipeline import _identity, register_parsed_document
    from agentic_rag.ingestion.parsers import LocalTextParser, SourceSnapshot
    root = tmp_path_factory.mktemp('l')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    # Prepare shared directories before the metadata concurrency test; all
    # directory creation uses the same AssetStore path and link checks.
    store._directory(store.root / store._kb('a') / 'work' / 'asset-store')
    store._directory(store.root / store._kb('a') / 'derived' / '_claims')
    store._directory(store.root / store._kb('a') / 'derived' / 'markdown')
    for number in (1, 2):
        source = f'# synthetic {number}'.encode()
        parsed = LocalTextParser('markdown').parse(SourceSnapshot(source, hashlib.sha256(source).hexdigest(), 'md'))
        version_id = 'v-' + parsed.source_sha256
        revision_id = _identity('r-', parsed.processor, parsed.processor_version, parsed.config_fingerprint)
        asset_id = _identity('c-asset-', 'a', f'id{number}', version_id, revision_id)
        asset_ref = store._derived_ref('a', asset_id, 'markdown', parsed.output_sha256)
        longest = max(len(str(store._claim_path(asset_ref))), len(str(store.root / asset_ref.storage_ref)))
        if longest >= 260:
            pytest.fail(f'Actual Asset path length {longest} >= 260; choose a shorter --basetemp')
    with registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1'))
    service = DocumentPersistence(registry, store)
    barrier = Barrier(2, timeout=30)
    def worker(number):
        source = f'# synthetic {number}'.encode()
        parsed = LocalTextParser('markdown').parse(SourceSnapshot(source, hashlib.sha256(source).hexdigest(), 'md'))
        doc = Document(kb_id='a', document_id=f'id{number}', source_locator='same.md')
        barrier.wait()
        try:
            register_parsed_document(service, document=doc, source=source, parsed=parsed,
                                     enforce_c_source_identity=True)
            return 'created'
        except RegistryConflict:
            return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(worker, (1, 2)))
    assert sorted(results) == ['conflict', 'created']
    with registry.transaction() as repo:
        assert len(repo.list_documents('a')) == 1


def test_m1_repository_source_and_derived_enforce_locator_ownership(tmp_path_factory):
    root = tmp_path_factory.mktemp('m')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    asset_ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(asset_ref))), len(str(store.root / asset_ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    service = DocumentPersistence(registry, store)
    kb_a = KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1')
    kb_b = KnowledgeBase(kb_id='b', name='B', status='active', config_revision='1')
    first = Document(kb_id='a', document_id='one', source_locator='site/index.html', source_base='site/')
    service.register_document_source(first, 'v1', b'content', create_kb=kb_a)
    collision = Document(kb_id='a', document_id='two', source_locator='SITE/INDEX.HTML', source_base='site/')
    with pytest.raises(RegistryConflict):
        service.register_document_source(collision, 'v1', b'other')
    with pytest.raises(RegistryConflict):
        register_c_document(service, document=collision, version_id='v1', revision_id='r1',
                            source=b'text', extension='md')
    with registry.transaction() as repo:
        with pytest.raises(RegistryConflict):
            repo.create_document(collision)
        repo.create_knowledge_base(kb_b)
        repo.create_document(Document(kb_id='b', document_id='two', source_locator='site/index.html', source_base='site/'))
        repo.create_document(Document(kb_id='a', document_id='url1', source_locator='https://example.org/Guide', source_base='https://example.org/'))
        repo.create_document(Document(kb_id='a', document_id='url2', source_locator='https://example.org/guide', source_base='https://example.org/'))
        with pytest.raises(RegistryConflict):
            repo.create_document(Document(kb_id='a', document_id='url3', source_locator='https://EXAMPLE.ORG/Guide', source_base='https://example.org/'))
        assert repo.get_document('a', 'one') == first


def test_legacy_ambiguous_locator_fails_closed(tmp_path_factory):
    root = tmp_path_factory.mktemp('n')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    doc = Document(kb_id='a', document_id='one', source_locator='same.md')
    with registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='a', name='A', status='active', config_revision='1'))
        repo.create_document(doc)
        # Simulate pre-existing V3 records that were accepted before this guard.
        repo._db.execute('INSERT INTO documents (kb_id, document_id, source_locator, source_base) VALUES (?,?,?,?)',
                         ('a', 'two', 'SAME.md', None))
    with registry.transaction() as repo:
        with pytest.raises(RegistryConflict):
            repo.create_document(doc)
        with pytest.raises(RegistryConflict):
            repo.create_document(Document(kb_id='a', document_id='three', source_locator='same.md'))


def test_asset_path_rejection_retains_reason(tmp_path_factory, monkeypatch):
    import agentic_rag.assets.store as store_module
    from agentic_rag.assets import AssetPathError
    from agentic_rag.config import ConfigurationError
    root = tmp_path_factory.mktemp('r')
    store = AssetStore(root / 'a')
    def reject(*args):
        raise ConfigurationError('Project path cannot contain links')
    monkeypatch.setattr(store_module, 'checked_local_path', reject)
    with pytest.raises(AssetPathError, match='Project path cannot contain links') as exc:
        store._safe(store.root / 'blocked')
    assert isinstance(exc.value.__cause__, ConfigurationError)


@pytest.mark.parametrize('persistent_escape', [False, True])
def test_local_path_rechecks_every_guard_after_missing_directory_appears(tmp_path_factory, monkeypatch, persistent_escape):
    from pathlib import Path
    from agentic_rag.config import ConfigurationError, checked_local_path
    root = tmp_path_factory.mktemp('q')
    target = root / 'new'
    original = Path.resolve
    calls = []
    def racing_resolve(path, *args, **kwargs):
        if path == target:
            calls.append(path)
            if len(calls) == 1:
                target.mkdir()
            if len(calls) == 1 or persistent_escape:
                return root.parent / 'outside'
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'resolve', racing_resolve)
    if persistent_escape:
        with pytest.raises(ConfigurationError, match='inside'):
            checked_local_path(root, target)
    else:
        assert checked_local_path(root, target) == target
    assert len(calls) == 2


def test_concurrent_asset_source_directory_creation(tmp_path_factory):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    root = tmp_path_factory.mktemp('s')
    store = AssetStore(root / 'a')
    base = store.root / store._kb('a') / 'sources' / 'sha256'
    for iteration in range(4):
        barrier = Barrier(2, timeout=30)
        def create(number):
            barrier.wait()
            path = base / f'{iteration:02x}' / ('same' if iteration % 2 else str(number))
            store._directory(path)
            return path
        with ThreadPoolExecutor(max_workers=2) as pool:
            paths = list(pool.map(create, (1, 2)))
        assert all(path.is_dir() for path in paths)


def test_local_path_retry_rechecks_junction_guard(tmp_path_factory, monkeypatch):
    from pathlib import Path
    from agentic_rag.config import ConfigurationError, checked_local_path
    root = tmp_path_factory.mktemp('t')
    target = root / 'new'
    original_resolve = Path.resolve
    original_junction = Path.is_junction
    calls = []
    def racing_resolve(path, *args, **kwargs):
        if path == target and not calls:
            calls.append(True)
            target.mkdir()
            return root.parent / 'outside'
        return original_resolve(path, *args, **kwargs)
    def racing_junction(path):
        return bool(path == target and calls) or original_junction(path)
    monkeypatch.setattr(Path, 'resolve', racing_resolve)
    monkeypatch.setattr(Path, 'is_junction', racing_junction)
    with pytest.raises(ConfigurationError, match='links'):
        checked_local_path(root, target)
