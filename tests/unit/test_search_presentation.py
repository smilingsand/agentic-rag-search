"""Agent Search projection: synthetic publications, in-memory tools, no network."""
from copy import deepcopy
from types import SimpleNamespace as NS
import json
import httpx
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.search_presentation import bounded_search_payload
from agentic_rag.agent.safety import SafeData
from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.repository.models import DocumentReference,DocumentRecord,MarkdownContent,EvidenceReference,_EVIDENCE_TOKEN
from agentic_rag.retrieval.providers import SearchLimits,RetrievalResult,RetrievalHit
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.research import PublishedResearch
from test_m6_user_presentation import FixtureQuery, MemoryRepository

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No real HTTP or paid model')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)

class Repository(MemoryRepository):
    def __init__(self,count,width,title_width=20):
        super().__init__();base=self.ref.model_dump(mode='json');self.refs={}
        for i in range(count):
            row=deepcopy(base);doc='generic-'+str(i)
            row.update(document_id=doc,title='Title '+str(i)+'x'*title_width,
                source_path='PRIVATE_SOURCE'+'s'*width,markdown_path='PRIVATE_MARKDOWN'+'m'*width)
            row['published']['unit']['version'].update(document_id=doc,version_id='v'+str(i))
            row['published']['unit']['unit_id']='u'+str(i)
            row['published']['unit']['content_asset']['storage_ref']='PRIVATE_ASSET'+'a'*width
            self.refs[doc]=DocumentReference.model_validate(row)
    def get_document(self,doc):
        self.validate_access()
        return DocumentRecord(document_reference=self.refs[doc],artifact_availability={},classification_status='missing')
    def get_markdown(self,doc):
        ref=self.get_document(doc).document_reference
        return MarkdownContent(document_reference=ref,text=self.text,line_count=3,artifact_sha256=self.digest,markdown_integrity='verified')
    def create_evidence(self,position):
        content=self.get_markdown(position.document_id)
        return EvidenceReference.model_validate(dict(document_reference=content.document_reference,position=position,
            artifact_sha256=self.digest,excerpt='\n'.join(self.text.splitlines()[position.start_line-1:position.end_line])),
            context={'verified_evidence':_EVIDENCE_TOKEN})

def query(count=5,width=800,title_width=20):
    app=FixtureQuery();app.repository=repo=Repository(count,width,title_width)
    class Search:
        limits=SearchLimits(default_top_k=5,max_top_k=20)
        supported_strategies=frozenset({'bm25'})
        def search(self,text,top_k,*,strategy=None):
            repo.validate_access();refs=list(repo.refs.values())[:top_k]
            return RetrievalResult(query=text,top_k=top_k,total=len(repo.refs),retrieval_method='bm25',score_type='bm25',
                effective_mode='basic',enabled_fields=['text'],hits=[RetrievalHit(document_id=r.document_id,rank=i+1,
                    score=100-i,document_reference=r) for i,r in enumerate(refs)])
    app.search_tool=SearchDocumentsTool(Search(),repo)
    app.read_tool=ReadDocumentTool(repo);app.find_tool=FindInDocumentTool(repo)
    return app

@pytest.mark.parametrize('top_k',[5,20])
def test_giant_refs_and_titles_bounded_without_mutating_backend(top_k):
    app=query(top_k,20000,20000);dispatcher=published_dispatcher(app)
    before=app.search_tool.execute(dict(query='needle',top_k=top_k)).model_dump(mode='json')
    assert len(dispatcher.safe.json(dict(ok=True,data=before)))>12000
    result=dispatcher.dispatch(mock_call('search_documents',dict(query='needle',top_k=top_k),'s'))
    assert result.status=='success' and len(result.payload_json)<=12000
    data=json.loads(result.payload_json)['data']
    assert data['returned']==data['available']==top_k and not data['truncated'] and data['metadata_truncated']
    assert [r['document_id'] for r in data['results']]==list(app.repository.refs)
    assert [r['rank'] for r in data['results']]==list(range(1,top_k+1))
    for text in ['PRIVATE_SOURCE','PRIVATE_MARKDOWN','PRIVATE_ASSET','needle one','evidence_receipts','storage_ref','session_id']:
        assert text not in result.payload_json
    after=app.search_tool.execute(dict(query='needle',top_k=top_k)).model_dump(mode='json')
    assert before==after and len(after['results'][0]['document_reference']['source_path'])>20000
    assert data['is_evidence'] is False


def test_small_limit_drops_ranked_suffix_and_preserves_counts():
    app=query(20,0,2000);result=published_dispatcher(app,max_result_chars=1024).dispatch(
        mock_call('search_documents',dict(query='needle',top_k=20),'s'))
    assert result.status=='success' and len(result.payload_json)<=1024
    data=json.loads(result.payload_json)['data']
    assert 0<data['returned']<20 and data['available']==data['total']==20 and data['truncated']
    assert [h['document_id'] for h in data['results']]==list(app.repository.refs)[:data['returned']]


def test_exact_serialized_unicode_boundary_and_no_fit():
    data=query(1,0,0).search_tool.execute(dict(query='needle',top_k=1)).model_dump(mode='json')
    data['results'][0]['document_reference']['title']='标题\\"'
    safe=SafeData();value=bounded_search_payload(data,safe=safe,max_chars=12000)
    encoded=safe.json(value);assert len(encoded.encode())>len(encoded)
    assert bounded_search_payload(data,safe=safe,max_chars=len(encoded))==value
    smaller=bounded_search_payload(data,safe=safe,max_chars=len(encoded)-1)
    assert smaller is not None and len(safe.json(smaller))<len(encoded)
    low,high=0,len(encoded)
    while low<high:
        mid=(low+high)//2
        if bounded_search_payload(data,safe=safe,max_chars=mid) is None:low=mid+1
        else:high=mid
    minimum=bounded_search_payload(data,safe=safe,max_chars=low)
    assert len(safe.json(minimum))==low
    assert bounded_search_payload(data,safe=safe,max_chars=low-1) is None


def test_oversized_display_identity_stays_in_backend():
    app=query(1,0);ref=app.repository.refs['generic-0'].model_dump(mode='json')
    ref['published']['unit']['unit_id']='u'*15000
    app.repository.refs['generic-0']=DocumentReference.model_validate(ref)
    result=published_dispatcher(app).dispatch(mock_call('search_documents',dict(query='needle'),'s'))
    data=json.loads(result.payload_json)['data']
    assert result.status=='success' and len(result.payload_json)<=12000
    assert data['returned']==1 and data['metadata_truncated'] and data['identity_in_backend']
    assert data['results'][0]['document_id']=='generic-0' and 'unit_id' not in data['results'][0]
    assert app.repository.refs['generic-0'].published.unit.unit_id=='u'*15000


def test_minimal_response_not_fitting_returns_bounded_error(monkeypatch):
    app=query(1,0);data=app.search_tool.execute(dict(query='needle')).model_dump(mode='json')
    # Count metadata is unbounded by the tool schema. Exercise a valid but huge
    # synthetic count that cannot fit even after all display metadata is removed.
    data['total']=10**1500
    monkeypatch.setattr(app.search_tool,'execute',lambda request:data)
    result=published_dispatcher(app,max_result_chars=1024).dispatch(mock_call('search_documents',dict(query='needle'),'s'))
    body=json.loads(result.payload_json)
    assert result.error_code=='TOOL_RESULT_LIMIT_EXCEEDED' and len(result.payload_json)<=1024
    assert body['returned']==0 and body['available']==1 and body['truncated']
    assert 'retry_hint' in body and 'results' not in body


@pytest.mark.parametrize('mode',['wrong_id','wrong_kb','mixed_publication'])
def test_malformed_refs_are_rejected_before_projection(monkeypatch,mode):
    app=query(2,0);data=app.search_tool.execute(dict(query='needle')).model_dump(mode='json')
    if mode=='wrong_id':data['results'][0]['document_reference']['document_id']='forged'
    if mode=='wrong_kb':data['results'][0]['document_reference']['published']['unit']['version']['kb_id']='other'
    if mode=='mixed_publication':data['results'][0]['document_reference']['published']['publication_id']='other'
    monkeypatch.setattr(app.search_tool,'execute',lambda request:data)
    result=published_dispatcher(app).dispatch(mock_call('search_documents',dict(query='needle'),'s'))
    assert result.status=='error' and result.error_code=='SEARCH_RESPONSE_INVALID'
    assert 'results' not in json.loads(result.payload_json)


def test_stale_session_and_provider_identity_mismatch_still_fail(monkeypatch):
    app=query(1,0);provider=app.search_tool.provider;original=provider.search
    def poisoned(*a,**k):
        value=original(*a,**k);raw=value.model_dump(mode='json')
        raw['hits'][0]['document_reference']['published']['publication_id']='other'
        return RetrievalResult.model_validate(raw)
    monkeypatch.setattr(provider,'search',poisoned)
    result=published_dispatcher(app).dispatch(mock_call('search_documents',dict(query='needle'),'s'))
    assert result.error_code=='INDEX_REPOSITORY_MISMATCH'
    app.repository.active=False
    result=published_dispatcher(app).dispatch(mock_call('read_document',dict(document_id='generic-0'),'r'))
    assert result.status!='success'

class Planner:
    def __init__(self,forged=False,top_k=5):self.forged=forged;self.top_k=top_k;self.requests=[];self.closed=False
    def close(self):self.closed=True
    def complete(self,request):
        self.requests.append(request)
        tools=[json.loads(m.content) for m in request.messages if m.role=='tool']
        if not tools:return mock_response(mock_call('search_documents',dict(query='needle',top_k=self.top_k),'s'))
        if any(t.get('verified_excerpts') for t in tools):
            ids=list(dict.fromkeys(r['evidence_id'] for t in tools for r in t.get('evidence_receipts',[])))
            assert ids
            return mock_response(content=json.dumps(dict(answers=[dict(text='The guide has two needle examples.',evidence_ids=['ev_forged'] if self.forged else ids)])))
        candidate=tools[0]['data']['results'][0]
        assert 'document_reference' not in candidate and tools[0]['data']['returned']==self.top_k
        if len(tools)==1:return mock_response(mock_call('read_document',dict(document_id=candidate['document_id'],start_line=1,stop_line=3),'r'))
        if len(tools)==2:return mock_response(mock_call('find_in_document',dict(document_id=candidate['document_id'],query='needle',max_matches=1),'f'))
        ids=list(dict.fromkeys(r['evidence_id'] for t in tools for r in t.get('evidence_receipts',[])))
        assert ids and not tools[0].get('evidence_receipts')
        return mock_response(content=json.dumps(dict(answers=[dict(text='The guide has two needle examples.',evidence_ids=['ev_forged'] if self.forged else ids)])))

@pytest.mark.parametrize('forged',[False,True])
def test_native_agent_search_read_find_and_checked_citations(forged):
    app=query();model=Planner(forged)
    basic=app.search_tool.execute(dict(query='needle',top_k=5)).model_dump(mode='json')
    assert len(json.dumps(basic,ensure_ascii=False))>12000
    answer=PublishedResearch(app,provider_factory=lambda:model).answer('Explain guide')
    assert model.closed and len(model.requests)==4
    if forged:
        assert answer['status']=='failed' and answer['sources']==[] and answer['stop_reason']=='LITE_EVIDENCE_UNKNOWN'
    else:
        assert answer['status']=='completed',answer
        assert answer['tool_calls']==3 and answer['sources']
        for ref in answer['sources']:
            assert ref['kb_id']=='c' and ref['publication_id']=='p1' and ref['generation_id']=='g1'
            assert ref['document_id']=='generic-0' and ref['unit_id']=='u0' and ref['version_id']=='v0'
            assert ref['asset_sha256']==app.repository.digest
        assert answer['usage']['research']['token_usage']['total_tokens']==60

def test_preview_shortening_and_empty_results_are_explicit():
    data=query(5,0,1000).search_tool.execute(dict(query='needle')).model_dump(mode='json')
    for hit in data['results']:
        hit['classification_preview']=dict(summary='summary '*35,review_status='approved',is_evidence=False)
    safe=SafeData();value=bounded_search_payload(data,safe=safe,max_chars=2000)
    assert value is not None and len(safe.json(value))<=2000
    assert value['data']['metadata_truncated'] and value['data']['is_evidence'] is False
    assert all(len(h['title'])<=240 and len(h.get('snippet',''))<=160 for h in value['data']['results'])
    empty=query(0,0).search_tool.execute(dict(query='needle')).model_dump(mode='json')
    value=bounded_search_payload(empty,safe=safe,max_chars=1024)
    assert value['data']['returned']==value['data']['available']==value['data']['total']==0
    assert not value['data']['truncated'] and value['data']['results']==[]


def test_read_find_keep_full_expected_reference_validation():
    from agentic_rag.tools.document_errors import DocumentToolError
    app=query(1,0);full=app.repository.refs['generic-0']
    row=json.loads(published_dispatcher(app).dispatch(mock_call('search_documents',dict(query='needle'),'s')).payload_json)['data']['results'][0]
    assert app.read_tool.execute(dict(document_id=row['document_id'],start_line=1,stop_line=3,expected_reference=full)).evidence.document_reference==full
    assert app.find_tool.execute(dict(document_id=row['document_id'],query='needle',max_matches=1,expected_reference=full)).matches
    bad=full.model_dump(mode='json');bad['published']['publication_id']='other'
    for tool,args in [(app.read_tool,dict(start_line=1,stop_line=3)),(app.find_tool,dict(query='needle',max_matches=1))]:
        with pytest.raises(DocumentToolError) as error:
            tool.execute(dict(document_id=row['document_id'],expected_reference=bad,**args))
        assert error.value.code=='DOCUMENT_VERSION_CHANGED'

@pytest.mark.parametrize('locator,allowed',[
    ('https://docs.example.test/guide',True),
    ('http://docs.example.test/guide',True),
    ('https://user:password@docs.example.test/guide',False),
    ('https://docs.example.test/guide?api_key=private',False),
    ('https://docs.example.test/guide#private',False),
    ('http://127.0.0.1/guide',False),
    ('http://localhost/guide',False),
    ('file:///C:/private/guide.md',False),
    ('javascript:alert(1)',False),
    ('C:/private/guide.md',False),
])
def test_source_links_are_display_only_and_safe(locator,allowed):
    app=query(1,0);data=app.search_tool.execute(dict(query='needle')).model_dump(mode='json')
    data['results'][0]['document_reference']['source_path']=locator
    payload=bounded_search_payload(data,safe=SafeData(),max_chars=12000)
    row=payload['data']['results'][0]
    assert ('source_url' in row)==allowed
    if allowed:assert row['source_url']==locator
    else:assert locator not in SafeData().json(payload)


def test_bounded_snippet_is_optional_and_not_a_read():
    data=query(1,0).search_tool.execute(dict(query='needle')).model_dump(mode='json')
    data['results'][0]['classification_preview']=dict(summary='Summary '*35,review_status='approved',is_evidence=False)
    payload=bounded_search_payload(data,safe=SafeData(),max_chars=12000)
    row=payload['data']['results'][0]
    assert row['snippet_source']=='classification_preview' and len(row['snippet'])==160
    assert row['snippet_truncated'] and not payload['data']['is_evidence']
    assert 'evidence_receipts' not in payload and 'text' not in payload['data']


@pytest.mark.parametrize('surface',['cli','web'])
@pytest.mark.parametrize('top_k',[5,20])
def test_mock_http_agent_handles_read_find_and_citations(tmp_path,surface,top_k):
    from io import StringIO
    from pydantic import SecretStr
    from fastapi.testclient import TestClient
    from agentic_rag.llm.config import LLMConfig
    from agentic_rag.llm.adapters.openai_compatible import OpenAICompatibleClient
    from agentic_rag.llm.chat import Message,ToolCall
    from agentic_rag.research_cli import run
    from agentic_rag.web.app import create_app
    from agentic_rag.web.service import WebQueryService
    model=Planner(top_k=top_k);requests=[];created=[];receipts=[]
    def handler(request):
        body=json.loads(request.content);requests.append(body);messages=[]
        for raw in body['messages']:
            data=dict(raw)
            if data.get('tool_calls'):
                data['tool_calls']=[ToolCall(id=c['id'],name=c['function']['name'],arguments=c['function']['arguments']) for c in data['tool_calls']]
            messages.append(Message.model_validate(data))
            if data['role']=='tool':
                assert len(data['content'])<=12000
                payload=json.loads(data['content']);assert payload['ok'],payload
                if payload.get('verified_excerpts'):
                    assert payload.get('evidence_receipts')
                    receipts.extend(r['evidence_id'] for r in payload['evidence_receipts'])
                    continue
                if payload['data'].get('result_kind')=='candidate_documents':
                    assert payload['data']['returned']==top_k
                    assert all('document_reference' not in hit for hit in payload['data']['results'])
                else:
                    assert payload.get('evidence_receipts')
                    for receipt in payload['evidence_receipts']:
                        if payload['data'].get('result_kind')=='read_page':
                            scope=payload['data']['scope'];assert scope['kb_id']=='c' and scope['publication_id']=='p1'
                            assert scope['version_id']=='v0' and payload['data']['identity_in_backend']
                        else:
                            pub=receipt['published'];assert pub['kb_id']=='c' and pub['publication_id']=='p1'
                            assert pub['unit']['version']['version_id']=='v0'
                        receipts.append(receipt['evidence_id'])
        if body.get('tool_choice')=='none' and messages[-1].role=='user':
            assert not body.get('tools')
            accepted=json.loads(messages[-1].content);ids=[c['citation_id'] for c in accepted['citations']]
            assert ids
            reply=mock_response(content=json.dumps(dict(answer_text='Trusted user answer. '+' '.join('['+c+']' for c in ids),citation_ids=ids)))
        else:
            typed=NS(messages=messages,tools=[NS(name=t['function']['name']) for t in body.get('tools',[])])
            reply=model.complete(typed)
        message=dict(role='assistant',content=reply.content)
        if reply.tool_calls:
            message['tool_calls']=[dict(id=c.id,type='function',function=dict(name=c.name,arguments=c.arguments)) for c in reply.tool_calls]
        return httpx.Response(200,json=dict(choices=[dict(message=message,finish_reason=reply.finish_reason)],usage=reply.usage.model_dump()))
    clients=[]
    def provider():
        cfg=LLMConfig(enabled=True,api=dict(provider='deepseek',base_url='https://example.test',model='stub'))
        cfg.api.api_key=SecretStr('synthetic-only-key');cfg._project_root=tmp_path
        client=OpenAICompatibleClient(cfg,transport=httpx.MockTransport(handler));clients.append(client)
        return NS(client=client,complete=client.complete_chat,close=client.close)
    def application(*args,**kwargs):
        app=query(top_k,800);created.append(app)
        assert len(json.dumps(app.search_tool.execute(dict(query='needle',top_k=top_k)).model_dump(mode='json')))>12000
        return app
    try:
        if surface=='cli':
            output=StringIO()
            assert run('synthetic','Explain guide',provider_factory=provider,application_factory=application,
                       answer_mode='structured',output='json',stdout=output)==0,output.getvalue()
            answer=json.loads(output.getvalue())
        else:
            service=WebQueryService({'c':dict(name='Synthetic',query_config='unused')},application_factory=application,research_provider_factory=provider)
            with TestClient(create_app(service),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
                response=client.post('/api/query/ask',json=dict(kb_id='c',question='Explain guide'))
                assert response.status_code==200,response.text
                answer=response.json()['data']
        assert answer['status']=='completed' and answer['sources'] and receipts
        assert len(model.requests)==4 and len(requests)==(4 if surface=='cli' else 5)
        assert len({c['citation_id'] for c in answer['sources']})==len(answer['sources'])
        assert created[-1].status().state=='closed'
    finally:
        for client in clients:client.close()
