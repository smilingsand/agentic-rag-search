"""Offline Lite efficiency and proactive admission; no real provider or KB."""
import json
from math import ceil
import httpx
import pytest
from jsonschema import Draft202012Validator
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings, EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import prompt_envelope, prompt_anchor_for
from agentic_rag.llm.chat import ChatRequest, ChatTokenUsage, Message
from agentic_rag.llm.tool_schemas import a4_function_tools
from agentic_rag.research import PublishedResearch
from test_m6_user_presentation import FixtureQuery, Presenter, MemoryRepository

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No real network or model')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)

class EfficientPlanner:
    def __init__(self,searches=1):self.searches=searches;self.requests=[];self.anchor=None;self.used=0
    def close(self):pass
    def complete(self,request):
        reserve=prompt_envelope(request,self.anchor,allow_rewrite=True,allow_close=request.tool_choice=='none')
        assert self.used+reserve+request.max_output_tokens<=16000
        self.requests.append(request)
        results=[json.loads(m.content) for m in request.messages if m.role=='tool']
        if not results:
            calls=[mock_call('search_documents',dict(query='needle' if i==0 else 'guide',top_k=1),'s'+str(i)) for i in range(self.searches)]
            response=mock_response(*calls)
        elif len(results)==self.searches:
            response=mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'read'))
        else:
            ids=[r['evidence_id'] for result in results for r in result.get('evidence_receipts',[])]
            assert ids
            response=mock_response(content=json.dumps({'answers':[dict(text='The guide has two needle examples.',evidence_ids=ids)]}))
        # Deterministic synthetic accounting, not DeepSeek token measurements.
        prompt=ceil(len(json.dumps(dict(messages=[m.wire() for m in request.messages],tools=[t.wire() for t in request.tools])).encode())/4)
        completion=ceil(len(json.dumps(response.model_dump(),ensure_ascii=False).encode())/4)
        assert prompt<=reserve and completion<=request.max_output_tokens
        self.anchor=prompt_anchor_for(request,prompt);self.used+=prompt+completion
        return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=prompt,completion_tokens=completion,total_tokens=prompt+completion)})

@pytest.mark.parametrize('searches',[1,2])
def test_simple_question_verified_research_then_user_presentation_under_budget(searches):
    model=EfficientPlanner(searches);presenter=Presenter();created=[]
    def factory():
        created.append(True);return model if len(created)==1 else presenter
    result=PublishedResearch(FixtureQuery(),provider_factory=factory).answer('Explain the guide examples',answer_mode='user')
    assert result['status']=='completed' and result['sources'],result
    assert result['presentation_status']=='success' and len(presenter.requests)==1
    assert len(model.requests)==3 and result['tool_calls']==searches+1
    assert result['usage']['research']['token_usage']['total_tokens']==model.used<16000
    assert all(source['publication_id']=='p1' for source in result['sources'])
    assert presenter.requests[0].tool_choice=='none' and not presenter.requests[0].tools


def test_published_schema_drops_only_server_references_and_unreachable_definitions():
    q=FixtureQuery();dispatcher=published_dispatcher(q)
    old=[t for t in a4_function_tools(find_limits=q.find_tool.limits,read_limits=q.read_tool.limits) if t.name!='follow_document_links']
    new=dispatcher.schemas
    assert len(json.dumps([t.wire() for t in new]))<0.75*len(json.dumps([t.wire() for t in old]))
    for tool in new:
        assert 'expected_reference' not in tool.parameters['properties']
        if tool.name=='read_document':assert 'DocumentReference' not in tool.parameters.get('$defs',{})
        if tool.name=='find_in_document':
            assert 'expected_reference' in tool.parameters['$defs']['FindCursor']['properties']
        args=dict(query='needle') if tool.name=='search_documents' else dict(document_id='generic-id',**(dict(query='needle') if tool.name=='find_in_document' else dict(start_line=1,stop_line=3)))
        Draft202012Validator(tool.parameters).validate(args)
    # Full backend reference validation remains in place despite schema projection.
    bad=q.repository.ref.model_copy(update={'source_sha256':'b'*64})
    result=dispatcher.dispatch(mock_call('read_document',dict(document_id='generic-id',expected_reference=bad.model_dump(mode='json')),'bad'))
    assert result.status!='success'


def test_tiny_budget_blocks_first_model_request():
    class Never:
        def complete(self,request):pytest.fail('No budget: request must not be sent')
    result=DocumentAgent(Never(),published_dispatcher(FixtureQuery()),AgentSettings(max_total_tokens=100,evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.stop_reason=='TOKEN_LIMIT' and result.llm_attempts==0 and result.answer is None


def test_remaining_budget_reserves_next_input_before_call():
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            assert self.calls==1
            return mock_response(mock_call('search_documents',dict(query='needle'),'search')).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=12000,completion_tokens=1,total_tokens=12001)})
    model=Model()
    result=DocumentAgent(model,published_dispatcher(FixtureQuery()),AgentSettings(max_total_tokens=16000,evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.stop_reason=='TOKEN_LIMIT' and model.calls==1
    assert result.known_total_tokens==12001 and result.answer is None
    assert result.retrieval_statistics['token_admission']['refused']


def test_envelope_anchor_never_subtracts_removed_context_or_tools():
    a=ChatRequest(messages=[Message(role='user',content='synthetic')])
    anchor=prompt_anchor_for(a,100)
    b=a.model_copy(update={'messages':a.messages+[Message(role='assistant',content='more')]})
    assert prompt_envelope(b,anchor)>100
    different=ChatRequest(messages=[Message(role='user',content='different')])
    assert prompt_envelope(different,anchor)==prompt_envelope(different)


def test_receipt_overflow_can_fit_after_verified_lossless_projection(monkeypatch):
    monkeypatch.setattr(MemoryRepository,'text','# Guide\n'+'needle '*250+'\n')
    q=FixtureQuery();dispatcher=published_dispatcher(q)
    dispatcher.bounded_search=False  # Exercise the legacy full-payload receipt compactor.
    for compact in (False,True):
        call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=2),'read'+str(compact))
        raw=dispatcher.dispatch(call);assert raw.status=='success'
        cap=len(raw.payload_json)+100
        ledger=EvidenceLedger(dispatcher._tools,EvidenceSettings(enabled=True),run_id='synthetic',safe=SafeData(),record=lambda e:None,delivery_validator=dispatcher.validate_delivery,compact_receipts=compact)
        result=ledger.decorate(call,raw,max_payload_chars=cap)
        assert len(result.payload_json)<=cap
        if compact:
            assert len(ledger.items)==1 and json.loads(result.payload_json)['evidence_receipts']
            ledger.validate_all()
        else:assert not ledger.items and ledger.dropped_items==1


def test_overview_without_receipts_cannot_support_answer():
    class Model:
        calls=0
        def close(self):pass
        def complete(self,request):
            self.calls+=1
            if self.calls==1:return mock_response(mock_call('read_document',dict(document_id='generic-id',mode='overview'),'o'))
            return mock_response(content=json.dumps({'answers':[dict(text='Unsupported assertion',evidence_ids=['ev_fake'])]}))
    result=PublishedResearch(FixtureQuery(),provider_factory=Model).answer('Explain guide')
    assert result['status']=='failed' and result['sources']==[]


def test_published_find_cursor_remains_schema_valid_and_fully_bound():
    q=FixtureQuery();dispatcher=published_dispatcher(q)
    first=dispatcher.dispatch(mock_call('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1),'f1'))
    assert first.status=='success'
    cursor=json.loads(first.payload_json)['data']['next_cursor']
    assert cursor['expected_reference']['published']['publication_id']=='p1'
    args=dict(document_id='generic-id',query='needle',max_matches=1,cursor=cursor)
    schema=next(tool.parameters for tool in dispatcher.schemas if tool.name=='find_in_document')
    Draft202012Validator(schema).validate(args)
    second=dispatcher.dispatch(mock_call('find_in_document',args,'f2'))
    assert second.status=='success'
    cursor['expected_reference']['published']['publication_id']='forged'
    assert dispatcher.dispatch(mock_call('find_in_document',args,'forged')).status!='success'
