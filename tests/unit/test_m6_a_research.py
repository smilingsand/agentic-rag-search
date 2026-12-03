"""Synthetic M4.2 production-path integration, with real tools and Mock HTTP."""
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import socket
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import ActivationRequest, Document, IndexDefinition, IndexGeneration, KnowledgeBase
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.query import QueryApplication
from agentic_rag.registry import Registry
from agentic_rag.sessions.service import SessionService
from agentic_rag.tools.document_errors import DocumentToolError
from agentic_rag.tools.errors import SearchToolError
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.search import SearchDocumentsTool
from test_m3_a_http import fake_state, UUID


@pytest.fixture(scope='module')
def world(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DEBUG","False")
        patch.setattr("agentic_rag.classification.taxonomy.load_taxonomy",lambda *a,**k:(_ for _ in ()).throw(AssertionError("No taxonomy")))
        def denied(*args,**kwargs):
            raise AssertionError('Real network forbidden')
        patch.setattr(httpx.HTTPTransport,'handle_request',denied)
        patch.setattr(socket,'create_connection',denied)
        root = tmp_path_factory.mktemp('w')
        registry, store = Registry(root/'registry.sqlite3'), AssetStore(root/'a')
        # Fail before building publications if Win32 cannot reopen the fixture.
        ref = store._derived_ref('c', 'manifest-' + '0' * 64, 'publication_manifest', '0' * 64)
        longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
        if longest >= 260:
            pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp under project codex')
        registry.initialize()
        persistence = DocumentPersistence(registry,store)
        for kb in ('c',):
            register_c_document(persistence,document=Document(kb_id=kb,document_id='generic-id',source_locator='guide.md'),
                version_id='v1',revision_id='r1',source=b'# Guide\nneedle one\nneedle two\n',extension='md',
                create_kb=KnowledgeBase(kb_id=kb,name='Synthetic '+kb,status='active',config_revision='1'))
        original_client = httpx.Client
        states, transports, search_fault = {}, {}, {}
        def handler(req):
            if req.url.path == '/':
                return httpx.Response(200,json={'cluster_uuid':'test-cluster','version':{'distribution':'opensearch'}})
            for index, transport in transports.items():
                if req.url.path.startswith('/'+index):
                    response = transport.handle_request(req)
                    if req.url.path.endswith('/_search') and 'match' in json.loads(req.content).get('query',{}) and search_fault:
                        data = response.json()
                        field = search_fault['field']
                        row = data['hits']['hits'][0]
                        if field in ('_index','_id'):
                            row[field] = 'forged'
                        else:
                            row['_source'][field] = 'forged'
                        return httpx.Response(200,json=data)
                    return response
            raise AssertionError('Unexpected Mock HTTP request')
        def client(*args,**kwargs):
            if kwargs.get('transport') is None:
                kwargs['transport'] = httpx.MockTransport(handler)
            return original_client(*args,**kwargs)
        # Replace only M3's dependency view. Mutating httpx.Client itself breaks
        # Starlette's TestClient class when imported after this fixture starts.
        m3_httpx=SimpleNamespace(**{**vars(httpx),'Client':client})
        patch.setattr('agentic_rag.indexing.generation_http.httpx',m3_httpx)
        assert httpx.Client is original_client

        def publish(kb,number):
            service = PublicationService(registry,store)
            definition = IndexDefinition(kb_id=kb,index_definition_id='bm25',backend='opensearch',strategy='bm25',schema_version='s1')
            generation = IndexGeneration(kb_id=kb,generation_id=f'g{number}',index_definition_id='bm25',schema_version='s1',
                generation_number=number,physical_index_name=physical_index_name(definition,number))
            pub = f'p{number}'
            manifest = prepare_full_kb_candidate(service,definition=definition,generation=generation,
                publication_id=pub,expected_head=service.get_head(kb))
            with registry.connection() as db:
                namespace = db.execute('select namespace from publication_environment').fetchone()[0]
            state, transport = fake_state(generation.physical_index_name)
            states[(kb,number)] = state
            transports[generation.physical_index_name] = transport
            pins = dict(kb_id=kb,publication_id=pub,generation_id=generation.generation_id,namespace=namespace,
                url='http://127.0.0.1:9210',cluster_uuid='test-cluster',index_uuid=UUID,manifest_sha256=manifest.sha256)
            adapter = M3AOpenSearch(service=service,environment='production',transport=transport,
                **{k:v for k,v in pins.items() if k not in ('index_uuid','manifest_sha256')})
            try:
                adapter.build_and_audit()
            finally:
                adapter.close()
            service.bind_verified_opensearch(VerifiedOpenSearchBackend(service=service,**pins))
            service.validate(kb,pub)
            head = service.get_head(kb)
            assert service.activate(ActivationRequest(kb_id=kb,candidate_publication_id=pub,
                expected_publication_id=head.active_publication_id,expected_revision=head.revision,
                operation_id=f'activate-{kb}-{number}'),require_full_kb=True).status=='activated'
            sessions = SessionService.for_verified_publication(registry,store,**pins)
            app = QueryApplication.open(sessions,kb_id=kb,ttl_seconds=3600)
            return SimpleNamespace(app=app,sessions=sessions,manifest=manifest,pins=pins)

        c1, c2 = publish('c',1), publish('c',2)
        yield SimpleNamespace(c1=c1,c2=c2,states=states,registry=registry,store=store,root=root,publish=publish,search_fault=search_fault)
        for item in (c1,c2):
            item.app.close()


from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.research import PublishedResearch, remote_provider_factory, ResearchDisabled
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.evidence_models import EvidenceError
from agentic_rag.agent.models import EvidenceSettings
from agentic_rag.agent.safety import SafeData


class Planner:
    """Model stub decides its next action from delivered tools, not a pre-search hook."""
    def __init__(self, *, forged=False, direct=False, fail=False):
        self.requests=[]; self.closed=False
        self.forged,self.direct,self.fail=forged,direct,fail
    def close(self):self.closed=True
    def complete(self, request):
        self.requests.append(request)
        if request.tool_choice=='none':
            assert request.tools==[] and not self.fail
            delivered=[json.loads(m.content) for m in request.messages if m.role=='tool']
            ids=list(dict.fromkeys(r['evidence_id'] for body in delivered for r in body.get('evidence_receipts',[])))
            excerpts=[row for body in delivered for row in body.get('verified_excerpts',[])]
            assert ids and {row['evidence_id'] for row in excerpts}==set(ids)
            assert all(row['text'] and row['start_line']<=row['end_line'] for row in excerpts)
            if self.forged:ids=['ev_forged']
            return mock_response(content=json.dumps({'answers':[{'text':'The guide contains two needle examples.','evidence_ids':ids}]}))
        assert {t.name for t in request.tools}=={'search_documents','read_document','find_in_document'}
        if self.fail:raise RuntimeError('private provider error')
        tools=[json.loads(m.content) for m in request.messages if m.role=='tool']
        step=len(tools)
        if step==0 and not self.direct:
            return mock_response(mock_call('search_documents',dict(query='needle',top_k=1),'s'))
        if step==(0 if self.direct else 1):
            return mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r'))
        if step==(1 if self.direct else 2):
            return mock_response(mock_call('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1),'f'))
        ids=list(dict.fromkeys(r['evidence_id'] for t in tools for r in t.get('evidence_receipts',[])))
        assert ids, tools
        if self.forged:ids=['ev_forged']
        return mock_response(content=json.dumps({'answers':[{'text':'The guide contains two needle examples.','evidence_ids':ids}]}))


def test_agent_autonomous_search_read_find(world):
    model=Planner()
    answer=PublishedResearch(world.c1.app,provider_factory=lambda:model).answer('What does the guide contain?')
    assert answer['status']=='completed',answer
    assert model.closed and answer['tool_calls']==3
    assert '[C1]' in answer['answer_text'] and answer['sources']
    for source in answer['sources']:
        assert source['kb_id']=='c' and source['publication_id']=='p1' and source['generation_id']=='g1'
        assert source['version_id']=='v1' and source['unit_id'] and source['asset_sha256']
        assert 'needle' in source['excerpt']
    assert 'storage_ref' not in json.dumps(answer) and 'session_id' not in json.dumps(answer)
    assert answer['answer_semantics_verified'] is False


def test_direct_read_is_allowed_without_forced_search(world):
    model=Planner(direct=True)
    result=PublishedResearch(world.c2.app,provider_factory=lambda:model).answer('Explain the guide')
    assert result['status']=='completed',result
    assert result['tool_calls']==2
    assert all(s['publication_id']=='p2' for s in result['sources'])


def test_fabricated_evidence_and_provider_failure(world):
    for model in (Planner(forged=True),Planner(fail=True)):
        result=PublishedResearch(world.c1.app,provider_factory=lambda:model).answer('Explain')
        assert result['status']=='failed' and result['answer_text'] is None and result['sources']==[]
        assert model.closed


def test_delivery_tampering_and_same_text_cross_publication(world):
    old,new=world.c1.app,world.c2.app
    dispatcher=published_dispatcher(new)
    assert dispatcher.dispatch(mock_call('follow_document_links',{'document_id':'generic-id'},'bad')).error_code=='UNKNOWN_TOOL'
    ref=old.repository.get_document('generic-id').document_reference
    cross=dispatcher.dispatch(mock_call('read_document',dict(document_id='generic-id',expected_reference=ref.model_dump(mode='json')),'cross'))
    assert cross.status!='success'
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'real')
    actual=dispatcher.dispatch(call)
    assert actual.status=='success'
    payload=json.loads(actual.payload_json)
    payload['data']['scope']['publication_id']='p1'
    forged=actual.model_copy(update={'payload_json':json.dumps(payload)})
    ledger=EvidenceLedger(dispatcher._tools,EvidenceSettings(),run_id='test',safe=SafeData(),record=lambda e:None,delivery_validator=dispatcher.validate_delivery)
    with pytest.raises(EvidenceError):ledger.decorate(call,forged,max_payload_chars=12000)
    assert not ledger.items


def test_closed_session_prevents_model_creation(world):
    query=QueryApplication.open(world.c2.sessions,kb_id='c')
    query.close()
    def forbidden():raise AssertionError('Must not call model')
    answer=PublishedResearch(query,provider_factory=forbidden).answer('Explain')
    assert answer['status']=='failed' and not answer['sources']


def test_remote_default_disabled(monkeypatch,tmp_path):
    from agentic_rag.llm.errors import LLMError
    monkeypatch.setattr('agentic_rag.config.configuration_root',lambda:tmp_path)
    with pytest.raises(LLMError) as error:remote_provider_factory()
    assert error.value.code=='CONFIG_MISSING'


def test_no_evidence_abstains_and_expired_session_blocks_model(world):
    class Empty:
        def close(self):pass
        def complete(self,request):return mock_response(content=json.dumps({'answers':[{'text':'The available evidence is insufficient to determine an answer.','evidence_ids':[]}]}))
    result=PublishedResearch(world.c2.app,provider_factory=Empty).answer('Unknown')
    assert result['status']=='completed' and result['abstained'] and result['sources']==[],result
    query=QueryApplication.open(world.c2.sessions,kb_id='c')
    with world.registry.connection() as db:
        db.execute("update query_sessions set state='expired',revision=revision+1 where session_id=?",(query._session_id,))
    calls=[]
    result=PublishedResearch(query,provider_factory=lambda:calls.append('called')).answer('Unknown')
    assert result['status']=='failed' and calls==[]
    query.close()


def test_http_and_cli_share_research_and_close_owned_session(world,monkeypatch):
    from fastapi.testclient import TestClient
    from agentic_rag.web.app import create_app
    from agentic_rag.web.service import WebQueryService
    from agentic_rag.research_cli import run
    created=[]
    def application(kb,**kwargs):
        app=QueryApplication.open(world.c2.sessions,kb_id='c')
        created.append(app)
        return app
    catalog={'c':dict(name='Synthetic',query_config='server-owned')}
    from test_m6_user_presentation import Presenter
    providers=iter([Planner(),Presenter()])
    web=WebQueryService(catalog,application_factory=application,research_provider_factory=lambda:next(providers))
    with TestClient(create_app(web),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        view=client.post('/api/query/select',json={'kb_id':'c'}).json()['data']['view_id']
        basic=created[-1]
        response=client.post('/api/query/ask',json=dict(kb_id='c',question='Explain the guide'))
        assert response.status_code==200,response.text
        result=response.json()['data']
        assert result['status']=='completed' and result['sources'],result
        assert created[-1].status().state=='closed' and basic.status().state=='active'
        assert client.post('/api/query/status',json={'view_id':view}).status_code==200
        assert client.post('/api/query/ask',json=dict(kb_id='c',question='x',api_key='forbidden')).status_code==422
        assert client.post('/api/query/ask',json=dict(kb_id='other',question='x')).status_code==404
        web._research_provider_factory=None
        from agentic_rag.llm.config import LLMConfig
        disabled_model=LLMConfig(enabled=False,api=dict(provider='stub',base_url='https://example.test',model='stub'))
        monkeypatch.setattr('agentic_rag.llm.config.load_llm_config',lambda **kwargs:disabled_model)
        count=len(created)
        assert client.post('/api/query/ask',json=dict(kb_id='c',question='x')).json()['failure_code']=='AGENT_DISABLED'
        assert len(created)==count and basic.status().state=='active'
    assert basic.status().state=='closed'
    stdout=StringIO()
    cli_providers=iter([Planner(),Presenter()])
    assert run('server-config','Explain',provider_factory=lambda:next(cli_providers),application_factory=application,stdout=stdout)==0
    assert json.loads(stdout.getvalue())['sources'] and created[-1].status().state=='closed'
    count=len(created);stdout=StringIO()
    assert run('server-config','Explain',application_factory=application,stdout=stdout)==1
    assert json.loads(stdout.getvalue())['failure_code']=='AGENT_DISABLED' and len(created)==count


def test_remote_opt_in_uses_existing_adapter_without_network(monkeypatch):
    from agentic_rag.llm.config import LLMConfig
    from pydantic import SecretStr
    config=LLMConfig.model_validate(dict(enabled=True,api=dict(provider='deepseek',base_url='https://example.test',model='test-model')))
    config.api.api_key=SecretStr('synthetic-secret-not-a-real-key')
    monkeypatch.setattr('agentic_rag.config.load_settings',lambda:object())
    monkeypatch.setattr('agentic_rag.llm.config.load_llm_config',lambda **kwargs:config)
    captured=[]
    class Adapter:
        def __init__(self,settings):captured.append(settings)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',Adapter)
    provider=remote_provider_factory()()
    assert captured[0].debug.requested is False and captured[0].api.max_retries==0
    assert provider._query_secrets==('synthetic-secret-not-a-real-key',)
    config.enabled=False
    with pytest.raises(ResearchDisabled):remote_provider_factory()
