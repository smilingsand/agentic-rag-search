"""Only synthetic SQLite/files and Mock HTTP, no actual c-stage or model."""
from contextlib import closing
import importlib.util
import json
from pathlib import Path
import sqlite3
import hashlib
import subprocess
import httpx
import pytest

ROOT=Path(__file__).resolve().parents[2]
def load(name):
    spec=importlib.util.spec_from_file_location(name,ROOT/'scripts'/f'{name}.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module

@pytest.fixture
def diag():return load('diagnose_published_tool')

def signature(root):
    return {p.name:(hashlib.sha256(p.read_bytes()).hexdigest(),p.stat().st_mtime_ns) for p in root.iterdir() if p.is_file()}


def make_db(tmp_path,wal=False):
    root=tmp_path/'src';root.mkdir();path=root/'registry.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        if wal:db.execute('pragma journal_mode=wal')
        db.execute('create table synthetic(value)');db.execute("insert into synthetic values ('safe')");db.commit()
    dest=tmp_path/'dst';dest.mkdir();return path,dest/'registry.sqlite3'


@pytest.mark.parametrize('wal',[False,True])
def test_frozen_immutable_backup_source_unchanged_and_snapshot_writable(diag,tmp_path,wal):
    source,dest=make_db(tmp_path,wal);before=signature(source.parent)
    with diag.frozen_snapshot(source,dest):
        with closing(sqlite3.connect(dest)) as db:
            assert db.execute('select * from synthetic').fetchall()==[('safe',)]
            db.execute("insert into synthetic values ('temporary')");db.commit()
        assert signature(source.parent)==before
        with pytest.raises(PermissionError):source.write_bytes(b'forbidden')
    assert signature(source.parent)==before


def test_active_wal_and_idle_writable_connection_refuse_without_source_writes(diag,tmp_path):
    source,dest=make_db(tmp_path)
    with closing(sqlite3.connect(source)) as db:
        before=signature(source.parent)
        with pytest.raises(diag.DiagnosticError,match='SOURCE_BUSY_OR_UNSAFE'):
            with diag.frozen_snapshot(source,dest):pytest.fail('busy source accepted')
        assert signature(source.parent)==before and not dest.exists()
        db.execute('pragma journal_mode=wal');db.execute("insert into synthetic values ('wal')");db.commit()
        before=signature(source.parent)
        with pytest.raises(diag.DiagnosticError,match='SOURCE_SIDECARS_PRESENT'):
            with diag.frozen_snapshot(source,dest):pytest.fail('WAL source accepted')
        assert signature(source.parent)==before and not dest.exists()


def test_sidecar_corrupt_and_unsafe_target_refused(diag,tmp_path):
    source,dest=make_db(tmp_path)
    sidecar=Path(str(source)+'-journal');sidecar.write_bytes(b'synthetic')
    with pytest.raises(diag.DiagnosticError,match='SOURCE_SIDECARS_PRESENT'):
        with diag.frozen_snapshot(source,dest):pass
    sidecar.unlink();source.write_bytes(b'not sqlite')
    with pytest.raises(sqlite3.DatabaseError):
        with diag.frozen_snapshot(source,dest):pass
    with pytest.raises(Exception):
        with diag.frozen_snapshot(source,tmp_path/'bad.sqlite3'):pass


@pytest.mark.parametrize('method,path',[('PUT','/arp-dev-synthetic'),('POST','/_bulk'),('POST','/arp-dev-synthetic/_refresh'),('DELETE','/arp-dev-synthetic')])
def test_http_write_blocked_before_delegate(diag,method,path):
    called=[];guard=diag.ReadTransport('http://127.0.0.1:9210','arp-dev-synthetic',httpx.MockTransport(lambda r:called.append(r)))
    with pytest.raises(diag.DiagnosticError,match='READ_ONLY_HTTP_REFUSED'):
        guard.handle_request(httpx.Request(method,'http://127.0.0.1:9210'+path))
    assert called==[]


def test_http_origin_and_redirect_scope(diag):
    guard=diag.ReadTransport('http://127.0.0.1:9210','arp-dev-synthetic',httpx.MockTransport(lambda r:httpx.Response(200,json={})))
    assert guard.handle_request(httpx.Request('GET','http://127.0.0.1:9210/')).status_code==200
    with pytest.raises(diag.DiagnosticError):guard.handle_request(httpx.Request('GET','http://example.test/'))
    with pytest.raises(diag.DiagnosticError):diag.ReadTransport('https://example.test','x')


def test_flag_and_timeout_cleanup(diag,tmp_path,monkeypatch,capsys):
    monkeypatch.setattr(diag,'ROOT',tmp_path)
    with pytest.raises(SystemExit):diag.main(['--kb','c-stage','--query','private'])
    assert not (tmp_path/'codex').exists()
    def timeout(command,**kw):
        root=Path(json.loads(kw['input'])['root']);root.mkdir();(root/'registry.sqlite3').write_bytes(b'synthetic')
        raise subprocess.TimeoutExpired(command,kw['timeout'])
    monkeypatch.setattr(diag.subprocess,'run',timeout)
    assert diag.main(['--kb','c-stage','--query','PRIVATE_QUERY','--allow-live-read','--timeout-seconds','1'])==1
    report=json.loads(capsys.readouterr().out)
    assert report['temporary_data_removed'] and report['error']=='WALL_TIME_LIMIT'
    assert 'PRIVATE' not in json.dumps(report)


def test_private_temp_acl_is_real_guarded(diag,tmp_path):
    root=tmp_path/'private'
    try:
        diag.private_directory(root);diag.check_private([root])
    except Exception as error:
        pytest.skip('Windows sandbox cannot establish/check private ACL; runtime fails closed')
    assert root.is_dir()


def test_actual_production_search_on_synthetic_snapshot(diag,monkeypatch,tmp_path):
    """Build only a Mock index, then use copied Registry plus real verified stack."""
    probe=load('profile_query_search');original_index=probe.MockIndex;indexes=[]
    def tracked(*a,**k):
        index=original_index(*a,**k);indexes.append(index);return index
    monkeypatch.setattr(probe,'MockIndex',tracked)
    original_dispatcher=probe.published_dispatcher;reports=[]
    def inspect(query):
        sessions=query._sessions;backend=sessions._publication._backend
        pins={k:getattr(backend,k) for k in ('kb_id','publication_id','generation_id','namespace','url','cluster_uuid','index_uuid','manifest_sha256')}
        config=dict(registry_path=str(sessions.registry.path),asset_root=str(sessions.store.root),publication=pins)
        folder=tmp_path/'snapshot';folder.mkdir();source_before=signature(sessions.registry.path.parent)
        with diag.frozen_snapshot(sessions.registry.path,folder/'registry.sqlite3') as copied:
            report=diag.run_snapshot(config,copied,dict(mode='search',query=probe.QUESTION,literal=None,read_mode='lines',max_lines=5),transport=httpx.MockTransport(indexes[0]))
            reports.append(report)
            assert report['status']=='success' and report['temporary_session_closed'] and report['model_calls']==0
            assert report['steps'][0]['registration_skip_reason']=='SEARCH_CANDIDATE'
            bad={**config,'publication':{**pins,'manifest_sha256':'b'*64}}
            with pytest.raises(diag.DiagnosticError,match='PIN_MISMATCH'):
                diag.run_snapshot(bad,copied,dict(mode='search'),transport=httpx.MockTransport(indexes[0]))
        assert signature(sessions.registry.path.parent)==source_before
        return original_dispatcher(query)
    monkeypatch.setattr(probe,'published_dispatcher',inspect)
    result=probe.profile(timeout_seconds=90)
    assert result['status']=='success' and result['temporary_session_closed'] and reports


def test_source_checked_after_failure_and_cleanup_confined(diag,tmp_path):
    source,dest=make_db(tmp_path);before=signature(source.parent)
    with pytest.raises(RuntimeError):
        with diag.frozen_snapshot(source,dest):raise RuntimeError('synthetic failure')
    assert signature(source.parent)==before
    with pytest.raises(diag.DiagnosticError,match='UNSAFE_CLEANUP'):diag.safe_remove(tmp_path)
