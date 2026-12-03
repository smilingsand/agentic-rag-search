"""R2a-1: synthetic V5 upgrades, sealed Current reads and offline-only Pending writes."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import secrets
import sqlite3
from threading import Barrier

import pytest
from pydantic import ValidationError

from agentic_rag.assets import AssetStore
from agentic_rag.config import ConfigurationError
from agentic_rag.domain.contracts import Document, KnowledgeBase
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.publication import IndexNotVerified, PublicationService
from agentic_rag.publication.bootstrap import bootstrap_new_registry
from agentic_rag.query import QueryApplication
from agentic_rag.registry import Registry, RegistryConflict, migrations
from agentic_rag.registry.pending import PendingService, current_snapshot
from agentic_rag.sessions import SessionService
from registry_history_fixture import copy_registry_fixture
from test_m2_a_publication import forbid_network, index, platform, request, select, test_service


V5_CHECKSUMS = [
    '740e92c157ab7cd5c5a3b6cabed0a38609b0c7f54939b93bf64d5b89540eb629',
    '1f7144e08414c14eaaeea222787094e3f65763dbfb73158d14c217b74a9fe76f',
    '000a173c0459d45115acedbd495896572c95ddc16db8beadc2f1d5fb970224d0',
    'b892e85b2abaeb560fac3274f144af07fdab8b0dc6d05c79bd499ebb2ae4135b',
    'c424b407376ee7ffd6c687f987420d11a11cdb84b5e557bb5ac530940e1306b7',
]


def source(p, version, previous=None):
    return register_c_document(p, document=Document(kb_id='c', document_id='guide', source_locator='Guide.md'),
        version_id=version, revision_id='r-' + version, source=('# Guide ' + version).encode(), extension='md',
        previous_version_id=previous,
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic C', status='active', config_revision='1')).registered


def prepare(pub, backend, item, number):
    _, g = index(pub, number=number)
    publication = 'p' + str(number)
    pub.prepare(kb_id='c', publication_id=publication, generation_id=g.generation_id,
                expected_head=pub.get_head('c'), selections=(select(item),))
    manifest = pub.get_manifest('c', publication)
    backend.build(manifest)
    pub.validate('c', publication)
    return manifest


@pytest.fixture
def active(platform):
    pub, backend = test_service(platform)
    first = prepare(pub, backend, source(platform, 'v1'), 1)
    assert pub.activate(request(first)).status == 'activated'
    return pub, backend


def insert(name):
    return dict(action='insert', name=name, source_sha256='a' * 64, processing_profile='markdown')


def update(action='update', *, kb='c', doc='guide', version='v1', revision='r-v1', name='Guide.md'):
    change = dict(action=action, name=name, expected=dict(
        version=dict(kb_id=kb, document_id=doc, version_id=version), revision_id=revision))
    if action == 'update':
        change.update(source_sha256='b' * 64, processing_profile='markdown')
    return change


def test_v5_upgrade_rollback_retry_and_reopen(platform, active, monkeypatch):
    pub, backend = active
    # One activated, one unactivated candidate and an unselected source version.
    prepare(pub, backend, source(platform, 'v2', 'v1'), 2)
    source(platform, 'v3', 'v2')
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, backend)
    token = secrets.token_urlsafe(32)
    session = sessions.create_session('c', operation_id='pre-upgrade', token=token, ttl_seconds=3600)
    old = Registry(platform.registry.path.parent / 'v5' / 'registry.sqlite3')
    old.path.parent.mkdir()
    with platform.registry.connection() as live, sqlite3.connect(old.path) as db:
        copy_registry_fixture(live, db, 5)
        before = tuple(db.iterdump())
        history = db.execute('SELECT checksum FROM schema_migrations ORDER BY version').fetchall()
        assert [r[0] for r in history] == V5_CHECKSUMS
        tables = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        rows = {t: db.execute(f'SELECT * FROM {t} ORDER BY rowid').fetchall() for t in tables}
    with monkeypatch.context() as patch:
        # Model an out-of-scope target without opening a real Registry.
        patch.setattr(migrations, 'PROJECT_ROOT', old.path.parent)
        with pytest.raises(ConfigurationError):
            old.initialize()
    with sqlite3.connect(old.path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
        assert tuple(db.iterdump()) == before

    def fail_after_stamp(db):
        assert db.execute('PRAGMA user_version').fetchone()[0] == 6
        assert db.execute('SELECT COUNT(*) FROM publication_lifecycle').fetchone()[0] == 2
        raise RuntimeError('interrupted V6')
    with monkeypatch.context() as patch:
        patch.setattr(migrations, 'check_current', fail_after_stamp)
        with pytest.raises(RuntimeError, match='interrupted V6'):
            old.initialize()
    with sqlite3.connect(old.path) as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == 5
        assert db.execute('PRAGMA application_id').fetchone()[0] == migrations.APPLICATION_ID
        assert tuple(db.iterdump()) == before
    old.initialize()
    with old.connection() as db:
        for table in tables:
            if table != 'schema_migrations':
                assert [tuple(r) for r in db.execute(f'SELECT * FROM {table} ORDER BY rowid')] == rows[table]
        assert [r[0] for r in db.execute('SELECT checksum FROM schema_migrations ORDER BY version')] == [
            *V5_CHECKSUMS, migrations._V6_CHECKSUM]
        assert [tuple(r) for r in db.execute('SELECT publication_id,time_basis,activated_head_revision '
            'FROM publication_lifecycle ORDER BY publication_id')] == [('p1','migration',1),('p2','migration',None)]
        assert [tuple(r) for r in db.execute('SELECT document_id,version_id,revision_id FROM current_documents')] == [
            ('guide','v1','r-v1')]
        assert not db.execute('SELECT * FROM change_sets').fetchall()
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        after = tuple(db.iterdump())
    old.initialize()
    with old.connection() as db:
        assert tuple(db.iterdump()) == after
    recovered = SessionService.for_offline_tests(old, platform.store, backend)
    scope = recovered.resolve_session('c', session.session_id, token=token)
    assert (scope.publication_id, scope.generation_id) == ('p1','g1')


def test_current_switch_and_pending_do_not_change_query(platform, active):
    pub, backend = active
    pending = PendingService(pub, ttl_us=60_000_000)
    old = current_snapshot(pub, 'c')
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, backend)
    query = QueryApplication.open(sessions, kb_id='c', ttl_seconds=60)
    old_text = query.repository.get_markdown('guide')
    cs = pending.register('c', expected_head=old.head, changes=[insert('New.md'), update('delete')])
    assert current_snapshot(pub, 'c') == old
    assert query.repository.get_markdown('guide') == old_text
    with platform.registry.connection() as db:
        header = db.execute('SELECT * FROM change_sets WHERE change_set_id=?', (cs,)).fetchone()
        assert header['request_sha256'] == hashlib.sha256(header['request_json'].encode()).hexdigest()
        items = json.loads(header['request_json'])['items']
        assert items[0]['document_id'].startswith('doc-') and items[1]['document_id'] == 'guide'
        assert db.execute('SELECT sum(reservation_held) FROM change_items').fetchone()[0] == 2
    second = prepare(pub, backend, source(platform, 'v2', 'v1'), 2)
    assert current_snapshot(pub, 'c') == old
    assert pub.activate(request(second, 'second')).status == 'activated'
    current = current_snapshot(pub, 'c')
    assert current.head.revision == 2
    assert [tuple(r[k] for k in ('publication_id','document_id','version_id','revision_id'))
            for r in current.documents] == [('p2','guide','v2','r-v2')]
    assert [r['content_asset_id'] for r in current.units] == [second.entries[0].units[0].ref.content_asset.asset_id]
    assert old.units[0]['content_asset_id'] != current.units[0]['content_asset_id']
    assert query.repository.get_markdown('guide') == old_text
    new_query = QueryApplication.open(sessions, kb_id='c', ttl_seconds=60)
    assert new_query.repository.get_markdown('guide').text == '# Guide v2'
    new_query.close()
    query.close()
    with pytest.raises(RegistryConflict):
        pending.register('c', expected_head=old.head, changes=[insert('late.md')])
    with platform.registry.connection() as db:
        assert [r[0] for r in db.execute('SELECT activated_head_revision FROM publication_lifecycle '
                                         'ORDER BY publication_id')] == [1, 2]


def test_precise_identity_and_production_gate(platform, active):
    pub, _ = active
    pending = PendingService(pub, ttl_us=60_000_000)
    head = pub.get_head('c')
    with platform.registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='b', name='Other', status='active', config_revision='1'))
    b_head = pub.get_head('b')
    assert not current_snapshot(pub, 'b').documents
    source(platform, 'v2', 'v1')  # Valid registered ref that is not selected.
    for change in (update(kb='b'), update(doc='other'), update(version='v2', revision='r-v2'),
                   update(name='guide.md'), insert('GUIDE.md'), insert('../escape.md'),
                   dict(insert('x.md'), expected=update()['expected'])):
        with pytest.raises(RegistryConflict):
            pending.register('c', expected_head=head, changes=[change])
    with pytest.raises(ValidationError):
        pending.register('c', expected_head=head, changes=[dict(insert('x.md'), document_id='forged')])
    with pytest.raises(RegistryConflict):
        pending.register('b', expected_head=head, changes=[insert('x.md')])
    with pytest.raises(RegistryConflict):
        pending.register('c', expected_head=head, changes=[])
    prod = PendingService(PublicationService(platform.registry, platform.store), ttl_us=60_000_000)
    with pytest.raises(RegistryConflict, match='offline-test'):
        prod.register('c', expected_head=head, changes=[insert('x.md')])
    with platform.registry.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM change_sets').fetchone()[0] == 0
    held = pending.register('c', expected_head=head, changes=[update()])
    with pytest.raises(RegistryConflict):
        pending.register('c', expected_head=head, changes=[update('delete')])
    other = pending.register('b', expected_head=b_head, changes=[insert('Guide.md')])
    with pytest.raises(RegistryConflict):
        pending.cancel('b', held, expected_revision=0)
    assert held != other and current_snapshot(pub, 'b').documents == ()


def test_batch_failure_and_atomic_terminal_release(platform, active, monkeypatch):
    pub, _ = active
    head = pub.get_head('c')
    pending = PendingService(pub, ttl_us=60_000_000)
    cs = pending.register('c', expected_head=head, changes=[insert('Caf\u00e9.md'), update()])
    with platform.registry.connection() as db:
        before = tuple(db.iterdump())
    with pytest.raises(RegistryConflict):
        pending.register('c', expected_head=head, changes=[insert('first.md'), insert('CAFE\u0301.MD')])
    with pytest.raises(RegistryConflict):
        pending.cancel('c', cs, expected_revision=1)
    with platform.registry.connection() as db:
        assert tuple(db.iterdump()) == before
        db.execute("""CREATE TRIGGER injected_release BEFORE UPDATE OF reservation_held ON change_items
            WHEN NEW.document_id='guide' BEGIN SELECT RAISE(ABORT,'injected release failure'); END""")
    with pytest.raises(RegistryConflict):
        pending.cancel('c', cs, expected_revision=0)
    with platform.registry.connection() as db:
        db.execute('DROP TRIGGER injected_release')
        assert tuple(db.iterdump()) == before
    pending.cancel('c', cs, expected_revision=0)
    with pytest.raises(RegistryConflict):
        pending.cancel('c', cs, expected_revision=1)
    with platform.registry.connection() as db:
        assert tuple(db.execute('SELECT state,revision FROM change_sets').fetchone()) == ('cancelled',1)
        assert db.execute('SELECT sum(reservation_held) FROM change_items').fetchone()[0] == 0
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    with monkeypatch.context() as patch:
        patch.setattr('agentic_rag.registry.pending.time.time_ns', lambda: 1000)
        second = pending.register('c', expected_head=head, changes=[insert('CAF\u00c9.md')])
        patch.setattr('agentic_rag.registry.pending.time.time_ns', lambda: (60_000_001)*1000)
        pending.cancel('c', second, expected_revision=0)
    with platform.registry.connection() as db:
        assert db.execute('SELECT state FROM change_sets WHERE change_set_id=?', (second,)).fetchone()[0] == 'expired'
        assert db.execute('SELECT COUNT(DISTINCT document_id) FROM change_items WHERE action=\'insert\'').fetchone()[0] == 2


def test_production_binding_refuses_pending_even_in_synthetic_directory(platform):
    root = platform.registry.path.parent / 'prod'
    registry, store = Registry(root / 'registry.sqlite3'), AssetStore(root)
    bootstrap_new_registry(kb_id='c', namespace='a' * 32, registry=registry, store=store, enabled=True)
    publications = PublicationService(registry, store)
    head = publications.get_head('c')
    with pytest.raises(RegistryConflict, match='offline-test'):
        PendingService(publications, ttl_us=1).register('c', expected_head=head, changes=[insert('N.md')])
    with pytest.raises(IndexNotVerified, match='binding mismatch'):
        PublicationService.for_offline_tests(registry, store, object())
    with registry.connection() as db:
        assert tuple(db.execute('SELECT mode,namespace FROM publication_environment').fetchone()) == (
            'production', 'a' * 32)
        for table in ('change_sets', 'change_items', 'documents'):
            assert db.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0


def test_schema_guards_and_readonly_views(platform, active):
    pub, _ = active
    cs = PendingService(pub, ttl_us=60_000_000).register('c', expected_head=pub.get_head('c'), changes=[update()])
    with platform.registry.connection() as db:
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert {r['name'] for r in db.execute("SELECT * FROM sqlite_master WHERE type='view'")} == {
            'current_documents', 'current_document_units'}
        assert {'one_pending_name', 'one_pending_document'} <= {
            r['name'] for r in db.execute("PRAGMA index_list('change_items')") if r['unique'] and r['partial']}
        assert {r['table'] for r in db.execute("PRAGMA foreign_key_list('change_items')")} == {
            'change_sets', 'documents', 'processing_revisions', 'document_versions'}
        with pytest.raises(sqlite3.IntegrityError, match='FOREIGN KEY'):
            db.execute("""INSERT INTO publication_lifecycle(kb_id,publication_id,created_at_us,time_basis)
                VALUES('other','p1',0,'observed')""")
        for view in ('current_documents', 'current_document_units'):
            with pytest.raises(sqlite3.OperationalError, match='view'):
                db.execute(f'DELETE FROM {view}')
        for statement in ("INSERT OR REPLACE INTO change_sets SELECT * FROM change_sets",
                          "INSERT OR REPLACE INTO change_items SELECT * FROM change_items",
                          "UPDATE change_sets SET state='cancelled', revision=1",
                          "UPDATE change_items SET reservation_held=0",
                          "UPDATE change_sets SET operation_id='forged'", "DELETE FROM change_sets",
                          "UPDATE change_items SET document_id='forged'", "DELETE FROM change_items",
                          "UPDATE publication_lifecycle SET retention_state='retired'",
                          "UPDATE publication_lifecycle SET activated_head_revision=5",
                          "DELETE FROM publication_lifecycle"):
            with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
                db.execute(statement)
        assert db.execute('SELECT state FROM change_sets WHERE change_set_id=?', (cs,)).fetchone()[0] == 'open'
        assert db.execute('SELECT reservation_held FROM change_items').fetchone()[0] == 1


def test_two_writers_one_reservation(platform, active):
    pub, _ = active
    pending = PendingService(pub, ttl_us=60_000_000)
    head = pub.get_head('c')
    start = Barrier(2)
    def compete(name):
        start.wait(timeout=10)
        try:
            return pending.register('c', expected_head=head, changes=[insert(name)])
        except RegistryConflict:
            return None
    with ThreadPoolExecutor(2) as pool:
        ids = list(pool.map(compete, ('Policy.md', 'POLICY.MD')))
    assert sum(cs is not None for cs in ids) == 1
    with platform.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM change_sets').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM change_items WHERE reservation_held=1').fetchone()[0] == 1
