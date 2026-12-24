"""Request-local Manifest reuse preserves full boundaries and live Lease checks."""
from contextlib import contextmanager
from contextvars import ContextVar
import sqlite3
from threading import RLock
from types import SimpleNamespace as NS
import pytest
from agentic_rag.domain.contracts import KBScopeViolation,StaleQuerySession
from agentic_rag.repository.errors import RepositoryError
from agentic_rag.repository.published import PublishedDocumentRepository
from agentic_rag.sessions.service import SessionService

@pytest.fixture
def guarded():
    fields=dict(kb_id='c',publication_id='p',generation_id='g',session_id='s',lease_id='l',manifest_sha256='a'*64,
        environment='production',namespace='n',pinned_head_revision=1)
    scope=NS(**fields,physical_index_name='arp-dev-c',backend_id='verified',backend_revision='proof')
    snap=NS(**fields,state='active')
    manifest=NS(sha256='a'*64,generation=NS(generation_id='g',physical_index_name='arp-dev-c'))
    counts=dict(full=0,lease=0,manifest=0)
    control=NS(index_changed=False)
    service=SessionService.__new__(SessionService)
    service._query_context=ContextVar("test_query_operation",default=None)
    service._active_query_operations={}
    service._maintenance_lock=RLock()
    service._maintenance_contexts=set()
    def full(*a,**k):
        counts['full']+=1
        if control.index_changed:raise KBScopeViolation('Index changed')
        if snap.state!='active':raise StaleQuerySession('expired')
        return scope
    def lease(*a,**k):counts['lease']+=1;return snap
    def load(*a):counts['manifest']+=1;return manifest
    service.resolve_session=lambda *a,**k:scope
    service.validate_scope=full
    service.get_session=service._live_session=lease
    @contextmanager
    def connection():
        # An empty Registry: no maintenance gate is installed.
        db=sqlite3.connect(':memory:',isolation_level=None);db.row_factory=sqlite3.Row
        try:yield db
        finally:db.close()
    service._publication=NS(get_manifest=load,_get_manifest_graph=load,registry=NS(connection=connection))
    repo=PublishedDocumentRepository(service,kb_id='c',session_id='s',token='synthetic-token-not-real-secret-123456')
    return NS(repo=repo,snap=snap,counts=counts,control=control)

def test_one_call_keeps_live_lease_and_two_full_audits(guarded):
    g=guarded
    with g.repo.query_operation():
        assert g.repo._manifest() is g.repo._manifest()
        g.repo.validate_access()
        assert g.counts==dict(full=1,lease=3,manifest=1)
    assert g.counts['full']==2
    g.repo.validate_access()
    assert g.counts['full']==3 and g.repo._operation_manifest.get() is None

def test_backend_change_before_delivery_rejects_and_drops_cache(guarded):
    g=guarded
    with pytest.raises(KBScopeViolation):
        with g.repo.query_operation():
            g.control.index_changed=True
    assert g.repo._operation_manifest.get() is None and g.counts['full']==2

def test_expiry_during_operation_rejects(guarded):
    g=guarded
    with pytest.raises((RepositoryError,StaleQuerySession)):
        with g.repo.query_operation():
            g.snap.state='expired'
            g.repo.validate_access()
    assert g.repo._operation_manifest.get() is None

def test_binding_change_during_operation_rejects(guarded):
    g=guarded
    with pytest.raises(RepositoryError):
        with g.repo.query_operation():
            g.snap.publication_id='other'
            g.repo._manifest()
    assert g.repo._operation_manifest.get() is None

def test_nested_operation_is_not_a_bypass(guarded):
    with pytest.raises(KBScopeViolation):
        with guarded.repo.query_operation():
            with guarded.repo.query_operation():pass
    assert guarded.counts['full']==2


def test_default_web_catalog_and_relative_paths_are_independent_of_cwd(tmp_path,monkeypatch):
    import json
    from pathlib import Path
    from fastapi.testclient import TestClient
    import agentic_rag.web.app as module
    import agentic_rag.kb_catalog as catalog
    from agentic_rag.web.service import WebQueryService
    config=tmp_path/'web.json'
    config.write_text(json.dumps({'knowledge_bases':[dict(kb_id='synthetic',name='Synthetic',query_config='never-opened')]}))
    root=Path(module.__file__).resolve().parents[3]
    relative=config.relative_to(root)
    monkeypatch.setenv('RAG_KB_CATALOG','')
    monkeypatch.setattr(catalog,'DEFAULT_CATALOG',config)
    monkeypatch.chdir(tmp_path)
    assert WebQueryService.from_config(relative).knowledge_bases()==[dict(kb_id='synthetic',name='Synthetic')]
    with TestClient(module.create_app(),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        assert client.get('/api/health').json()['configured']
        assert client.get('/api/knowledge-bases').json()['knowledge_bases'][0]['kb_id']=='synthetic'


def test_relative_cli_config_checks_kb_before_storage(tmp_path,monkeypatch):
    import json
    import agentic_rag.query_cli as cli
    monkeypatch.setattr(cli,'PROJECT_ROOT',tmp_path)
    (tmp_path/'query.json').write_text(json.dumps(dict(registry_path='never',asset_root='never',publication=dict(
        kb_id='other',publication_id='p',generation_id='g',namespace='n',url='u',cluster_uuid='c',index_uuid='i',manifest_sha256='h'))))
    foreign=tmp_path/'foreign';foreign.mkdir();monkeypatch.chdir(foreign)
    def deny(*a,**k):raise AssertionError('Wrong KB must not access storage')
    monkeypatch.setattr(cli,'Registry',deny)
    with pytest.raises(ValueError):cli.open_application('query.json',ttl_seconds=60,expected_kb_id='synthetic')

def test_admission_loads_graph_between_independent_full_audits(guarded):
    g = guarded
    observed = []
    original_graph = g.repo._sessions._publication._get_manifest_graph
    original_validate = g.repo._sessions.validate_scope
    def graph(*args):
        observed.append('graph')
        return original_graph(*args)
    def validate(*args, **kwargs):
        observed.append('full')
        return original_validate(*args, **kwargs)
    g.repo._sessions._publication._get_manifest_graph = graph
    g.repo._sessions.validate_scope = validate
    with g.repo.query_operation():
        assert observed == ['full', 'graph']
    assert observed == ['full', 'graph', 'full']
