"""Search operation admission: deterministic in-memory adversarial boundaries."""
from contextvars import copy_context
from copy import copy, deepcopy
import json
from types import SimpleNamespace as NS
import pytest
from agentic_rag.domain.contracts import KBScopeViolation, StaleQuerySession
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.sessions.pinned_search import search_units
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call
from agentic_rag.query_debug import QueryDebug
from test_m4_4_operation import guarded
from test_m6_user_presentation import MemoryRepository

TOKEN='synthetic-token-not-real-secret-123456'

@pytest.fixture
def pinned(guarded,monkeypatch):
    g=guarded;s=g.repo._sessions
    # Outside-context resolution must remain a full audit, not a cached scope.
    s.resolve_session=s.validate_scope
    backend=VerifiedOpenSearchBackend.__new__(VerifiedOpenSearchBackend)
    backend.service=s._publication;backend.index_uuid='synthetic-index-uuid'
    backend.url='http://127.0.0.1:9210';backend.cluster_uuid='synthetic-cluster'
    s._publication._backend=backend
    ref=MemoryRepository().ref.published.unit
    manifest=g.repo._sessions._publication.get_manifest('c','p')
    manifest.definition=NS(schema_version='s2')
    manifest.entries=(NS(
        document=NS(document_id='generic-id',source_locator='guide.md'),
        version=NS(ref=ref.version,source_sha256=ref.content_asset.sha256),
        revision=NS(revision_id=ref.content_revision_id),units=(NS(ref=ref),)),)
    g.hook=lambda:None;g.closes=0;g.searches=0
    class Client:
        def search_page(self,index,body):
            assert index==backend.index_uuid
            g.searches+=1;g.hook()
            source=dict(kb_id='c',publication_id='p',generation_id='g',document_id='generic-id',
                version_id=ref.version.version_id,revision_id=ref.content_revision_id,
                unit_id=ref.unit_id,asset_sha256=ref.content_asset.sha256)
            return dict(hits=dict(total=dict(value=1,relation='eq'),hits=[dict(
                _index=g.repo._scope.physical_index_name,_id='u-'+digest(canonical(ref.model_dump(mode='json'))),
                _source=source,_score=1.0)]))
        def close(self):g.closes+=1
    monkeypatch.setattr('agentic_rag.sessions.pinned_search.M3AOpenSearch.reopen_sealed',lambda **k:Client())
    g.search=lambda **k:search_units(s,kb_id=k.get('kb_id','c'),session_id=k.get('session_id','s'),
                                    token=k.get('token',TOKEN),query='needle')
    return g


def test_search_context_two_audits_standalone_two_and_fresh_next_call(pinned):
    g=pinned;s=g.repo._sessions
    for expected in (2,4):
        with g.repo.query_operation():
            result=g.search()
            assert result['hits'][0]['unit_id']=='u1'
        assert g.counts['full']==expected
        assert not s._active_query_operations and s._query_context.get() is None
    result=g.search()
    assert g.counts['full']==6 and result['total']==1
    assert g.closes==3


@pytest.mark.parametrize('change',[dict(kb_id='b'),dict(session_id='other'),dict(token='x'*32)])
def test_cross_scope_and_wrong_token_cannot_use_context(pinned,change):
    with pinned.repo.query_operation():
        with pytest.raises(KBScopeViolation):pinned.search(**change)
    assert pinned.searches==0 and pinned.counts['full']==2


@pytest.mark.parametrize('state',['expired','revoked','closed'])
def test_lifecycle_change_during_backend_io_fails(pinned,state):
    g=pinned
    g.hook=lambda:setattr(g.snap,'state',state)
    with pytest.raises(StaleQuerySession):
        with g.repo.query_operation():g.search()
    assert g.closes==1 and g.counts['full']==2
    assert g.repo._operation_manifest.get() is None
    assert not g.repo._sessions._active_query_operations


def test_copied_context_cannot_outlive_invocation_or_be_forged(pinned):
    g=pinned;s=g.repo._sessions
    with g.repo.query_operation():
        copied=copy_context();state=s._query_context.get()
        # Same fields/class are insufficient: only the registered object is admitted.
        marker=s._query_context.set(copy(state))
        try:
            with pytest.raises(KBScopeViolation):g.search()
        finally:s._query_context.reset(marker)
    with pytest.raises(KBScopeViolation):copied.run(g.search)
    assert g.searches==0


def test_binding_and_manifest_mutation_rejects(pinned):
    g=pinned;s=g.repo._sessions
    with g.repo.query_operation():
        state=s._query_context.get();original=state.manifest.sha256
        state.manifest.sha256='b'*64
        try:
            with pytest.raises(KBScopeViolation):g.search()
        finally:state.manifest.sha256=original
    with pytest.raises(KBScopeViolation):
        with g.repo.query_operation():
            s._publication._backend.index_uuid='changed'
            g.search()


def test_exit_audit_failure_overrides_success_and_creates_no_delivery(pinned):
    g=pinned
    # The real audit already verifies all three; simulate its failure after tool IO.
    g.hook=lambda:setattr(g.control,'index_changed',True)
    class Tool:
        def execute(self,request):
            return dict(total=g.search()['total'])
    query=NS(repository=g.repo,debug=QueryDebug(False),search_tool=Tool(),read_tool=Tool(),find_tool=Tool())
    dispatcher=published_dispatcher(query)
    dispatcher.bounded_search=False
    statuses=[];execute=dispatcher._dispatch
    def capture(*args,**kwargs):
        result=execute(*args,**kwargs);statuses.append(result.status);return result
    dispatcher._dispatch=capture
    result=dispatcher.dispatch(mock_call('search_documents',dict(query='needle'),'exit-failure'))
    assert statuses==['success'] and result.status=='error'
    assert not dispatcher._deliveries
    assert g.counts['full']==2 and g.searches==1
    assert g.repo._operation_manifest.get() is None


def test_caught_tool_exception_still_runs_exit_audit(pinned):
    g=pinned
    def broken():raise RuntimeError('synthetic backend failure')
    g.hook=broken
    with g.repo.query_operation():
        with pytest.raises(RuntimeError):g.search()
    assert g.counts['full']==2 and g.closes==1
    assert g.repo._sessions._query_context.get() is None


def test_real_isolated_query_boundary_and_manual_audit(monkeypatch):
    """Actual Windows assets, SQLite and full HTTP readback; only transport is Mock."""
    import importlib.util
    from pathlib import Path
    spec=importlib.util.spec_from_file_location('stage_b_probe',Path(__file__).resolve().parents[2]/'scripts/profile_query_search.py')
    probe=importlib.util.module_from_spec(spec);spec.loader.exec_module(probe)
    make_index=probe.MockIndex;indexes=[]
    def tracked_index(*args,**kwargs):
        index=make_index(*args,**kwargs);indexes.append(index);return index
    monkeypatch.setattr(probe,'MockIndex',tracked_index)
    make_dispatcher=probe.published_dispatcher;observed=[]
    def checked_dispatcher(app):
        dispatcher=make_dispatcher(app);repo=app.repository;sessions=repo._sessions
        manifest=sessions._publication.get_manifest(repo._kb_id,repo._scope.publication_id)
        asset=manifest.entries[0].units[0].ref.content_asset
        path=sessions.store.root.joinpath(*asset.storage_ref.split('/'))
        original_bytes=path.read_bytes();index=indexes[0];documents=deepcopy(index.documents)
        backend=sessions._publication._backend;original_pin=backend.manifest_sha256
        execute=app.search_tool.execute
        for fault in ('asset','index','publication'):
            def poisoned(request,kind=fault):
                result=execute(request)
                if kind=='asset':path.write_bytes(b'synthetic changed asset')
                elif kind=='index':next(iter(index.documents.values()))['text']='synthetic changed index content'
                else:backend.manifest_sha256='b'*64
                return result
            try:
                with monkeypatch.context() as patch:
                    patch.setattr(app.search_tool,'execute',poisoned)
                    result=dispatcher.dispatch(mock_call('search_documents',dict(query=probe.QUESTION),'fault-'+fault))
                if fault == 'publication':
                    assert result.status=='error' and result.error_code=='TOOL_EXECUTION_FAILED'
                    assert 'fault-'+fault not in dispatcher._deliveries
                else:
                    assert result.status=='success'
                    with pytest.raises(Exception):
                        sessions._publication.verify_query_publication(repo._kb_id,repo._scope.publication_id)
                assert repo._operation_manifest.get() is None and sessions._query_context.get() is None
                assert not sessions._active_query_operations
                observed.append(fault)
            finally:
                path.write_bytes(original_bytes)
                index.documents=deepcopy(documents)
                backend.manifest_sha256=original_pin
        return dispatcher
    monkeypatch.setattr(probe,'published_dispatcher',checked_dispatcher)
    result=probe.profile(timeout_seconds=90)
    assert observed==['asset','index','publication']
    assert result['status']=='success' and result['temporary_session_closed'] and result['temporary_data_removed']
    assert result['network'] is False and result['llm_called'] is False
