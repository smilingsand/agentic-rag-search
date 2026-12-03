"""SES acceptance with official SQLite, M1 files, M2-A CAS; no network."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import os
import secrets
import sqlite3
import subprocess
import sys
from threading import Barrier

import pytest

from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import KnowledgeBase, KBScopeViolation, StaleQuerySession
from agentic_rag.publication import IndexNotVerified
from agentic_rag.registry import Registry, RegistryNotFound, migrations
from agentic_rag.sessions import SessionService, SessionConflict
from agentic_rag.sessions.service import MAX_LIFETIME_US
from test_m2_a_publication import platform, candidate, request, put, OfflineBackend, CURRENT_MIGRATION_HISTORY


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError('M2-B forbids network')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 6, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def live(platform):
    pub, backend, m = candidate(platform)
    assert pub.activate(request(m)).status == 'activated'
    clock = Clock()
    svc = SessionService.for_offline_tests(platform.registry, platform.store, backend, clock=clock)
    return platform, pub, backend, m, clock, svc


def open_session(svc, *, kb='c', op='open', token=None, ttl=60):
    token = token or secrets.token_urlsafe(32)
    return svc.create_session(kb, operation_id=op, token=token, ttl_seconds=ttl), token


def resolve(svc, session, token):
    return svc.resolve_session(session.kb_id, session.session_id, token=token)


def renew(svc, s, token, *, op='renew', revision=None, ttl=60):
    return svc.renew_session(s.kb_id, s.session_id, token=token, operation_id=op,
        expected_revision=s.revision if revision is None else revision, ttl_seconds=ttl)


def test_ses_01_new_and_repeat(platform):
    with platform.registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION
        before = tuple(db.iterdump())
        assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == CURRENT_MIGRATION_HISTORY
    platform.registry.initialize()
    with platform.registry.connection() as db:
        assert tuple(db.iterdump()) == before


def make_v2(platform):
    # Build a genuine nonempty V2 by running the original V1/V2 DDL and hashes.
    reg = platform.registry
    path = reg.path.parent / 'v' / 'registry.sqlite3'
    path.parent.mkdir()
    with sqlite3.connect(path, isolation_level=None) as db:
        with reg.connection() as source:
            source.execute('BEGIN')
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('BEGIN')
            migrations._apply_v1(db)
            migrations._apply_v2(db)
            # The destination is authoritative for which tables existed in V2.
            # Restore this synthetic graph in FK/sealing order, never dropping
            # triggers or copying a V5-only table into an older fixture.
            tables = [r[0] for r in db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name!='schema_migrations' ORDER BY rowid")]
            for table in tables:
                if table == 'kb_heads':
                    continue  # create_kb_head made empty Heads; replay CAS below.
                rows = source.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                for row in rows:
                    db.execute(f'INSERT INTO {table} VALUES ({",".join("?" for _ in row)})', tuple(row))
            for op in source.execute("SELECT * FROM activation_operations WHERE result_status='activated' ORDER BY resulting_revision"):
                changed = db.execute(
                    'UPDATE kb_heads SET active_publication_id=?,revision=? '
                    'WHERE kb_id=? AND active_publication_id IS ? AND revision=?',
                    (op['resulting_publication_id'], op['resulting_revision'], op['kb_id'],
                     op['expected_publication_id'], op['expected_revision']))
                assert changed.rowcount == 1
            assert db.execute('SELECT * FROM kb_heads ORDER BY kb_id').fetchall() == [
                tuple(r) for r in source.execute('SELECT * FROM kb_heads ORDER BY kb_id')]
            db.execute('INSERT INTO schema_migrations VALUES(1,?)', (migrations._CHECKSUM,))
            db.execute('INSERT INTO schema_migrations VALUES(2,?)', (migrations._V2_CHECKSUM,))
            db.execute(f'PRAGMA application_id={migrations.APPLICATION_ID}')
            db.execute('PRAGMA user_version=2')
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name IN ('query_sessions','production_workflows','candidate_deletions')").fetchall()
            db.commit()
    return Registry(path), tables


def test_ses_02_nonempty_v2_upgrade(live):
    p, *_ = live
    reg, tables = make_v2(p)
    with sqlite3.connect(reg.path) as db:
        before = {t: db.execute(f'SELECT * FROM {t}').fetchall() for t in tables}
        assert all(before[t] for t in ('publications','kb_heads','activation_operations','assets'))
    reg.initialize()
    reg.initialize()
    with reg.connection() as db:
        assert {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t}')] for t in tables} == before
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


@pytest.mark.parametrize('existing', [False, True])
def test_ses_03_migration_failure_rollback(live, monkeypatch, existing):
    p, *_ = live
    if existing:
        reg, tables = make_v2(p)
        with sqlite3.connect(reg.path) as db:
            before_upgrade = tuple(db.iterdump())
            before_rows = {t: db.execute(f'SELECT * FROM {t}').fetchall() for t in tables}
    else:
        reg = Registry(p.registry.path.parent / 'n' / 'registry.sqlite3')
    original = migrations._apply_v3
    def fail(db):
        original(db)
        raise RuntimeError('V3 DDL interrupted')
    with monkeypatch.context() as patch:
        patch.setattr(migrations, '_apply_v3', fail)
        with pytest.raises(RuntimeError):
            reg.initialize()
    with sqlite3.connect(reg.path) as db:
        if existing:
            assert tuple(db.iterdump()) == before_upgrade
        assert db.execute('PRAGMA user_version').fetchone()[0] == (2 if existing else 0)
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='query_sessions'").fetchone() is None
    reg.initialize()
    with reg.connection() as db:
        assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == CURRENT_MIGRATION_HISTORY
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        if existing:
            assert {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t}')] for t in tables} == before_rows


def test_ses_04_future_schema(platform):
    with platform.registry.connection() as db:
        db.execute(f'PRAGMA user_version={migrations.SCHEMA_VERSION + 1}')
        before = tuple(db.iterdump())
    with pytest.raises(migrations.RegistrySchemaError):
        platform.registry.initialize()
    with sqlite3.connect(platform.registry.path) as db:
        assert tuple(db.iterdump()) == before
        assert db.execute('PRAGMA user_version').fetchone()[0] == migrations.SCHEMA_VERSION + 1


def test_ses_05_12_binding_and_normal_use(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc)
    scope = resolve(svc, s, token)
    assert (scope.publication_id, scope.generation_id, scope.manifest_sha256) == ('p1','g1',m.sha256)
    assert scope.physical_index_name == m.generation.physical_index_name
    assert s.state == 'active' and s.revision == 0 and s.pinned_head_revision == 1
    assert s.expires_at-s.created_at == 60_000_000
    assert svc.validate_scope('c', scope, token=token) == scope
    with p.registry.connection() as db:
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        row = db.execute('SELECT * FROM query_sessions').fetchone()
        assert token not in str(tuple(row))


def test_ses_06_07_no_head_missing_disabled(live):
    p, _, _, _, _, svc = live
    with p.registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='empty', name='empty', status='active', config_revision='1'))
    with pytest.raises(IndexNotVerified):
        open_session(svc, kb='empty')
    with pytest.raises(RegistryNotFound):
        open_session(svc, kb='unknown')
    s, token = open_session(svc)
    with p.registry.connection() as db:
        db.execute("UPDATE knowledge_bases SET status='disabled' WHERE kb_id='c'")
    with pytest.raises(IndexNotVerified):
        open_session(svc, op='another')
    with pytest.raises(StaleQuerySession):
        resolve(svc, s, token)
    with p.registry.connection() as db:
        db.execute("UPDATE knowledge_bases SET status='active' WHERE kb_id='c'")
    with pytest.raises(StaleQuerySession):
        resolve(svc, s, token)


@pytest.mark.parametrize('field,value', [('publication_id','p2'),('generation_id','g2'),('kb_id','b'),
    ('manifest_sha256','0'*64),('namespace','other'),('lease_id','other'),('token_sha256','0'*64),
    ('pinned_head_revision',2),('created_at',1)])
def test_ses_08_immutable_binding(live, field, value):
    p, _, _, _, _, svc = live
    s, token = open_session(svc)
    with p.registry.connection() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(f'UPDATE query_sessions SET {field}=? WHERE session_id=?', (value,s.session_id))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('DELETE FROM query_sessions')
    assert resolve(svc, s, token).publication_id == 'p1'


def test_ses_09_10_24_switch_preserves_history(live):
    p, pub, backend, m, clock, svc = live
    s1, token = open_session(svc)
    old = resolve(svc, s1, token)
    with p.registry.connection() as db:
        tables = ('publications','index_generations','assets','activation_operations')
        before = {t: [tuple(r) for r in db.execute(f'SELECT * FROM {t}')] for t in tables}
    _, _, m2 = candidate(p, number=2, service=pub, backend=backend)
    pub.activate(request(m2, 'activate2'))
    assert resolve(svc, s1, token) == old
    s2, t2 = open_session(svc, op='open2')
    assert (s2.publication_id,s2.generation_id,s2.pinned_head_revision) == ('p2','g2',2)
    assert resolve(svc, s2, t2).manifest_sha256 == m2.sha256
    assert pub.get_manifest('c','p1') == m
    with p.registry.connection() as db:
        for t in tables:
            after = [tuple(r) for r in db.execute(f'SELECT * FROM {t}')]
            assert all(row in after for row in before[t])


def test_ses_11_concurrent_activation(live):
    p, pub, backend, m, clock, svc = live
    _, _, m2 = candidate(p, number=2, service=pub, backend=backend)
    barrier = Barrier(2)
    def create():
        barrier.wait(5)
        other = SessionService.for_offline_tests(Registry(p.registry.path), AssetStore(p.store.root), backend, clock=clock)
        return open_session(other)[0]
    def activate():
        barrier.wait(5)
        return pub.activate(request(m2,'activate2'))
    with ThreadPoolExecutor(2) as pool:
        a,b = pool.submit(create), pool.submit(activate)
        s, result = a.result(15), b.result(15)
    assert result.status == 'activated'
    assert (s.publication_id,s.generation_id,s.manifest_sha256,s.pinned_head_revision) in (
        ('p1','g1',m.sha256,1), ('p2','g2',m2.sha256,2))


def test_ses_13_14_expiry_renewal_boundary_and_rollback(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc, ttl=10)
    clock.advance(9)
    r = renew(svc, s, token, ttl=5)
    assert r.expires_at == s.expires_at+5_000_000
    clock.advance(6)
    with pytest.raises(StaleQuerySession):
        renew(svc, r, token, op='late')
    clock.advance(-10)
    with pytest.raises(StaleQuerySession):
        resolve(svc, s, token)
    assert svc.get_session('c',s.session_id,token=token).state == 'expired'


def test_clock_watermark_revokes_and_survives_reopen(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc)
    clock.advance(10)
    resolve(svc, s, token)
    clock.advance(-1)
    with pytest.raises(StaleQuerySession):
        resolve(svc, s, token)
    reopened = SessionService.for_offline_tests(Registry(p.registry.path), AssetStore(p.store.root), backend, clock=clock)
    clock.advance(20)
    assert reopened.get_session('c',s.session_id,token=token).state == 'revoked'
    with pytest.raises(StaleQuerySession):
        renew(reopened, s, token)


def test_maximum_lifetime(live):
    *_, svc = live
    s, token = open_session(svc, ttl=3600)
    for n in range(23):
        s = renew(svc, s, token, op=f'r{n}', ttl=3600)
    assert s.expires_at-s.created_at == MAX_LIFETIME_US
    with pytest.raises(SessionConflict):
        renew(svc,s,token,op='over',ttl=1)


def test_ses_15_17_close_retry_and_operation_conflicts(live):
    *_, svc = live
    s, token = open_session(svc)
    assert open_session(svc,token=token)[0] == s
    with pytest.raises(SessionConflict):
        open_session(svc, token=token,ttl=61)
    with pytest.raises(SessionConflict):
        open_session(svc)
    r = renew(svc,s,token)
    assert renew(svc,s,token) == r  # response-loss replay, no second extension
    newer = renew(svc,r,token,op='newer')
    assert renew(svc,s,token) == r  # older receipt after a newer renewal
    assert svc.get_session('c',s.session_id,token=token) == newer
    with pytest.raises(SessionConflict):
        renew(svc,s,token,ttl=61)
    with pytest.raises(SessionConflict):
        renew(svc,s,token,op='stale')
    closed = svc.close_session('c',s.session_id,token=token)
    assert svc.close_session('c',s.session_id,token=token) == closed
    assert open_session(svc,token=token)[0] == closed
    with pytest.raises(StaleQuerySession):
        renew(svc,s,token)  # old successful receipt does not revive close
    with pytest.raises(StaleQuerySession):
        resolve(svc,s,token)


def test_ses_16_close_renew_concurrent_connections(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc)
    other = SessionService.for_offline_tests(Registry(p.registry.path),AssetStore(p.store.root),backend,clock=clock)
    barrier = Barrier(2)
    def close():
        barrier.wait(5)
        return svc.close_session('c',s.session_id,token=token)
    def extend():
        barrier.wait(5)
        try:
            return renew(other,s,token)
        except StaleQuerySession:
            return None
    with ThreadPoolExecutor(2) as pool:
        a,b = pool.submit(close),pool.submit(extend)
        assert a.result(15).state == 'closed'
        b.result(15)
    assert other.get_session('c',s.session_id,token=token).state == 'closed'
    with pytest.raises(StaleQuerySession):
        resolve(other,s,token)


@pytest.mark.parametrize('event', ['expire','close'])
def test_expiry_or_close_during_backend_validation(live, event):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc,ttl=10)
    original = svc._publication.query_publication
    def validate(kb_id, publication_id):
        if event == 'expire':
            clock.advance(10)
        else:
            svc.close_session('c',s.session_id,token=token)
        return original(kb_id, publication_id)
    svc._publication.query_publication = validate
    with pytest.raises(StaleQuerySession):
        resolve(svc,s,token)


def test_ses_18_19_independent_process_recovery(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc,ttl=60)
    expired, expired_token = open_session(svc,op='expired',ttl=1)
    clock.advance(2)
    # Pass credentials through stdin, never process command-line or output.
    code = '''
import json,sys,socket
from datetime import datetime
from pathlib import Path
sys.path.insert(0,str(Path.cwd()/'tests/unit'))
from test_m2_a_publication import OfflineBackend
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.publication import PublicationService
from agentic_rag.sessions import SessionService
from agentic_rag.domain.contracts import StaleQuerySession
def denied(*a,**k): raise AssertionError('network forbidden')
socket.socket.connect=denied
socket.create_connection=denied
d=json.load(sys.stdin)
r=Registry(Path(d['registry'])); a=AssetStore(Path(d['store'])); b=OfflineBackend()
p=PublicationService.for_offline_tests(r,a,b)
for pid in d['publications']: b.build(p.get_manifest('c',pid))
s=SessionService.for_offline_tests(r,a,b,clock=lambda:datetime.fromisoformat(d['now']))
scope=s.resolve_session('c',d['session'],token=d['token'])
assert scope.publication_id=='p1' and scope.generation_id=='g1'
try: s.resolve_session('c',d['expired'],token=d['expired_token'])
except StaleQuerySession: pass
else: raise AssertionError('expired Session accepted')
print('recovered old pin; rejected expired lease')
'''
    _,_,m2 = candidate(p,number=2,service=pub,backend=backend)
    pub.activate(request(m2,'activate2'))
    before = pub.get_operation('op1')
    env = dict(os.environ)
    env.pop('PYTHONPATH',None)
    env.update(UV_OFFLINE='1',UV_NO_SYNC='1',UV_PYTHON_DOWNLOADS='never')
    result = subprocess.run([sys.executable,'-c',code], input=json.dumps(dict(
        registry=str(p.registry.path),store=str(p.store.root),now=clock.now.isoformat(),
        publications=['p1','p2'],session=s.session_id,token=token,
        expired=expired.session_id,expired_token=expired_token)), text=True,capture_output=True,
        timeout=20,env=env)
    assert result.returncode == 0, result.stderr
    assert 'recovered old pin' in result.stdout
    assert pub.get_operation('op1') == before
    assert resolve(svc,s,token).publication_id == 'p1'


def test_ses_20_cross_kb_and_generation_sql(live):
    p, pub, backend, m, clock, svc = live
    _,_,m2 = candidate(p,kb='b',publication='b1',service=pub,backend=backend)
    pub.activate(request(m2,'activate-b'))
    s, token = open_session(svc)
    with pytest.raises(KBScopeViolation):
        svc.resolve_session('b',s.session_id,token=token)
    with p.registry.connection() as db:
        row = dict(db.execute('SELECT * FROM query_sessions WHERE session_id=?',(s.session_id,)).fetchone())
        for changes in (dict(kb_id='b'),dict(generation_id='missing'),dict(manifest_sha256='0'*64),
                        dict(environment='production'),dict(pinned_head_revision=2)):
            data = dict(row,session_id=secrets.token_hex(16),lease_id=secrets.token_hex(16),
                        create_operation_id=secrets.token_hex(16),**changes)
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(f'INSERT INTO query_sessions ({",".join(data)}) VALUES ({",".join("?" for _ in data)})',tuple(data.values()))


def test_ses_21_production_rejects_offline_and_raw_head(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc)
    production = SessionService(p.registry,p.store)
    with pytest.raises(IndexNotVerified):
        open_session(production,op='production')
    with pytest.raises(IndexNotVerified):
        resolve(production,s,token)
    # Even a database bearing production metadata cannot use raw ACTIVE rows.
    with p.registry.connection() as source:
        backup = p.registry.path.parent/'prod'/'registry.sqlite3'
        backup.parent.mkdir()
        with sqlite3.connect(backup) as db:
            source.backup(db)
    # Deliberate corruption is confined to a disposable fixture. Runtime checks
    # and real migration triggers remain intact.
    with sqlite3.connect(backup) as db:
        db.execute('DROP TRIGGER immutable_publication_environment_update')
        db.execute("UPDATE publication_environment SET mode='production'")
    production = SessionService(Registry(backup),p.store)
    with pytest.raises(IndexNotVerified):
        open_session(production,op='raw-head')


def test_ses_22_23_forged_and_stale_scope(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc,ttl=10)
    scope = resolve(svc,s,token)
    for wrong in (secrets.token_urlsafe(32),'short'):
        with pytest.raises(KBScopeViolation):
            svc.validate_scope('c',scope,token=wrong)
    for field,value in [('session_id','unknown'),('lease_id','wrong'),('kb_id','b'),
        ('generation_id','g2'),('manifest_sha256','0'*64),('physical_index_name','wrong'),
        ('backend_revision','wrong'),('namespace','wrong'),('environment','production')]:
        forged = scope.model_copy(update={field:value})
        with pytest.raises(KBScopeViolation):
            svc.validate_scope('c',forged,token=token)
    clock.advance(10)
    with pytest.raises(StaleQuerySession):
        svc.validate_scope('c',scope,token=token)


def test_backend_and_manifest_still_required(live):
    p, pub, backend, m, clock, svc = live
    s, token = open_session(svc)
    backend.indices.clear()
    # Session admission uses sealed metadata; the explicit audit detects index loss.
    assert resolve(svc,s,token).publication_id == 'p1'
    with pytest.raises(IndexNotVerified):
        svc._publication.verify_query_publication('c','p1')
    backend.build(m)
    ref = pub.get_publication('c','p1').manifest
    path = p.store.root/ref.storage_ref
    original = path.read_bytes()
    path.write_bytes(b'corrupt')
    from agentic_rag.assets import AssetIntegrityError
    with pytest.raises(AssetIntegrityError):
        resolve(svc,s,token)
    with pytest.raises(AssetIntegrityError):
        svc._publication.verify_query_publication('c','p1')
    path.write_bytes(original)


@pytest.mark.parametrize('ttl',[True,0,-1,3601,1.2])
def test_invalid_ttl(live,ttl):
    *_,svc = live
    with pytest.raises(ValueError):
        open_session(svc,ttl=ttl)


def test_create_commit_loss_and_transaction_rollback(live, monkeypatch):
    p, pub, backend, m, clock, svc = live
    from agentic_rag.registry.sessions import SessionRepositories
    original = SessionRepositories._insert
    def interrupted(repo,table,identity,values):
        original(repo,table,identity,values)
        if table == 'query_sessions':
            raise RuntimeError('interrupted before commit')
    token = secrets.token_urlsafe(32)
    with monkeypatch.context() as patch:
        patch.setattr(SessionRepositories,'_insert',interrupted)
        with pytest.raises(RuntimeError):
            open_session(svc,token=token)
    with p.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM query_sessions').fetchone()[0] == 0
    # Successful return discarded as if response lost; the same operation/token
    # recovers the committed identity through another service instance.
    open_session(svc,token=token)
    reopened = SessionService.for_offline_tests(Registry(p.registry.path),AssetStore(p.store.root),backend,clock=clock)
    recovered,_ = open_session(reopened,token=token)
    assert resolve(svc,recovered,token).session_id == recovered.session_id
    with p.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM query_sessions').fetchone()[0] == 1


@pytest.mark.parametrize('activation_first',[False,True])
def test_create_rechecks_head_after_external_validation(live, activation_first):
    p, pub, backend, m, clock, svc = live
    _,_,m2 = candidate(p,number=2,service=pub,backend=backend)
    if activation_first:
        pub.activate(request(m2,'activate2'))
    else:
        original = svc._publication.query_publication
        switched = False
        def validate(kb_id,publication_id):
            nonlocal switched
            proof = original(kb_id,publication_id)
            if not switched:
                switched = True
                pub.activate(request(m2,'activate2'))
            return proof
        svc._publication.query_publication = validate
    s,token = open_session(svc)
    assert (s.publication_id,s.generation_id,s.manifest_sha256,s.pinned_head_revision) == ('p2','g2',m2.sha256,2)
    assert resolve(svc,s,token).publication_id == 'p2'


def test_naive_clock_and_create_clock_rollback(live):
    p, pub, backend, m, clock, svc = live
    s,token = open_session(svc)
    svc._clock = lambda: datetime(2026,11,6)
    with pytest.raises(ValueError):
        open_session(svc,op='naive')
    svc._clock = clock
    clock.advance(-1)
    with pytest.raises(StaleQuerySession):
        open_session(svc,op='rollback')
    clock.advance(2)
    assert svc.get_session('c',s.session_id,token=token).state == 'revoked'


def test_duplicate_concurrent_renewals(live):
    p,pub,backend,m,clock,svc = live
    s,token = open_session(svc)
    other = SessionService.for_offline_tests(Registry(p.registry.path),AssetStore(p.store.root),backend,clock=clock)
    barrier = Barrier(2)
    def call(service):
        barrier.wait(5)
        return renew(service,s,token)
    with ThreadPoolExecutor(2) as pool:
        a,b = pool.submit(call,svc),pool.submit(call,other)
        r1,r2 = a.result(15),b.result(15)
    assert r1 == r2 and r1.revision == 1 and r1.expires_at == s.expires_at+60_000_000
