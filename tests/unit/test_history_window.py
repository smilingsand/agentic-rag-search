"""Bounded complete-round archive; native Ledger remains the evidence authority."""
import json
import pytest
import httpx
from agentic_rag.agent.history_window import HistoryWindow
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.evidence_models import EvidenceError
from agentic_rag.agent.models import AgentSettings,EvidenceSettings,RetrievalStrategySettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import prompt_envelope,prompt_anchor_for
from agentic_rag.llm.chat import Message,ChatRequest,ChatTokenUsage
from agentic_rag.research import PublishedResearch
from test_m6_user_presentation import FixtureQuery,Presenter

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No network/model/KB')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)


def tools_round(call,payload):
    return [Message(role='assistant',content=None,tool_calls=[call]),Message(role='tool',tool_call_id=call.id,content=json.dumps(payload))]


def ledger_for(q):
    d=published_dispatcher(q)
    ledger=EvidenceLedger(d._tools,EvidenceSettings(enabled=True),run_id='synthetic',safe=SafeData(),record=lambda e:None,delivery_validator=d.validate_delivery,compact_receipts=True)
    return d,ledger


def test_old_round_removed_latest_exact_and_quotes_from_ledger_only():
    q=FixtureQuery();d,ledger=ledger_for(q)
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'read')
    receipt=ledger.decorate(call,d.dispatch(call),max_payload_chars=12000)
    assert len(ledger.items)==1  # committed BEFORE any final answer/model request
    base=[Message(role='system',content='policy'),Message(role='user',content='question')]
    old=tools_round(call,json.loads(receipt.payload_json))
    # Add bulky untrusted presentation data. It must not be converted into evidence.
    old[1].content=json.dumps(dict(data={'text':'FAKE_TEXT'*1000}))
    latest=tools_round(mock_call('search_documents',dict(query='other'),'latest'),dict(ok=True,data={'results':[]}))
    messages=base+old+latest;window=HistoryWindow(ledger,SafeData())
    compact,stats=window.compact(messages,ledger,{},max_chars=16000)
    assert stats['changed'] and stats['after_chars']<stats['before_chars']
    assert compact[:2]==base and compact[-2:]==latest
    archive=json.loads(compact[2].content);quote=archive['verified_excerpts'][0]
    assert quote['evidence_id'] in ledger.items and quote['text']=='# Guide\nneedle one\nneedle two'
    assert 'FAKE_TEXT' not in compact[2].content
    assert len(ledger.items)==1
    # Original old call/result disappeared as a complete pair, never dangling IDs.
    assert [m.tool_call_id for m in compact if m.role=='tool']==['latest']


def test_pending_results_are_never_removed_and_malformed_links_reject():
    q=FixtureQuery();_,ledger=ledger_for(q);window=HistoryWindow(ledger,SafeData())
    base=[Message(role='system',content='p'),Message(role='user',content='q')]
    pending=base+[Message(role='assistant',content=None,tool_calls=[mock_call('read_document',dict(document_id='generic-id'),'p')])]
    result,stats=window.compact(pending,ledger,{},max_chars=1000)
    assert result is pending and stats['pending']
    with pytest.raises(EvidenceError):window.compact(pending+[Message(role='tool',content='{}',tool_call_id='wrong')],ledger,{},max_chars=1000)


def test_window_cannot_cross_runs_or_forge_evidence_and_small_archive_is_unchanged():
    q=FixtureQuery();_,ledger=ledger_for(q);_,other=ledger_for(FixtureQuery())
    window=HistoryWindow(ledger,SafeData());base=[Message(role='system',content='p'),Message(role='user',content='q')]
    messages=base+tools_round(mock_call('search_documents',dict(query='q'),'s'),dict(ok=True,data={'results':[dict(document_id='generic-id',title='x'*10000)]}))+tools_round(mock_call('search_documents',dict(query='z'),'z'),dict(ok=True,data={'results':[]}))
    with pytest.raises(EvidenceError):window.compact(messages,other,{},max_chars=16000)
    unchanged,stats=window.compact(messages,ledger,{},max_chars=10)
    assert unchanged is messages and not stats['changed']
    compact,stats=window.compact(messages,ledger,{},max_chars=1000)
    assert stats['changed'] and not json.loads(compact[2].content)['verified_excerpts']
    compact[2].content='forged'
    with pytest.raises(EvidenceError):window.compact(compact,ledger,{},max_chars=1000)


def test_rewritten_context_uses_fresh_wire_reserve():
    old=ChatRequest(messages=[Message(role='system',content='p'),Message(role='user',content='q'),Message(role='assistant',content='x'*5000)])
    anchor=prompt_anchor_for(old,500)
    new=ChatRequest(messages=old.messages[:2]+[Message(role='user',content='carried data')])
    estimate=prompt_envelope(new,anchor)
    assert estimate==prompt_envelope(new)


@pytest.mark.parametrize('overview',[False,True])
def test_budget_close_is_normal_research_round_with_evidence_only(overview):
    q=FixtureQuery();d=published_dispatcher(q)
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:
                response=mock_response(mock_call('read_document',dict(document_id='generic-id',mode='overview' if overview else 'lines',**({} if overview else dict(start_line=1,stop_line=3))),'read'))
                return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=9400,completion_tokens=100,total_tokens=9500)})
            assert not overview and request.tool_choice=='none' and request.tools==[]
            payloads=[json.loads(m.content) for m in request.messages if m.role=='tool']
            ids=[r['evidence_id'] for p in payloads for r in p.get('evidence_receipts',[])]
            assert ids and request.max_output_tokens>=512
            return mock_response(content=json.dumps({'answers':[dict(text='The guide has two examples.',evidence_ids=ids)]}))
    model=Model();result=DocumentAgent(model,d,AgentSettings(max_total_tokens=16000,max_llm_rounds=5,evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False)),research_protocol='semantic-lite-v1').run('Explain guide')
    if overview:assert result.stop_reason=='TOKEN_LIMIT' and model.calls==1 and result.answer is None
    else:
        assert result.status=='completed' and model.calls==2 and result.finalization_requests==0
        assert result.known_total_tokens==9515 and result.retrieval_statistics['context_window']['closed_for_answer']==1


def test_multiround_search_read_find_final_and_presentation_with_pressure(monkeypatch):
    import agentic_rag.agent.models as models
    limits=AgentSettings(max_total_tokens=16000,max_context_chars=9000,evidence=EvidenceSettings(enabled=True))
    monkeypatch.setattr(models,'load_agent_settings',lambda:limits)
    class Model:
        def __init__(self):self.requests=[]
        def close(self):pass
        def complete(self,request):
            self.requests.append(request);step=len(self.requests)
            if step==1:return mock_response(mock_call('search_documents',dict(query='needle'),'s1'),mock_call('search_documents',dict(query='guide'),'s2'))
            if step==2:return mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r'))
            if step==3:return mock_response(mock_call('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1),'f'))
            assert step==4
            ids=[]
            for message in request.messages:
                if message.role=='tool':ids += [r['evidence_id'] for r in json.loads(message.content).get('evidence_receipts',[])]
                if message.role=='user' and message.content.startswith('{'):
                    ids += [r['evidence_id'] for r in json.loads(message.content).get('verified_excerpts',[])]
            assert ids
            return mock_response(content=json.dumps({'answers':[dict(text='The guide has needle examples.',evidence_ids=list(dict.fromkeys(ids)))]}))
    model=Model();presenter=Presenter();created=[]
    def factory():created.append(1);return model if len(created)==1 else presenter
    result=PublishedResearch(FixtureQuery(),provider_factory=factory).answer('Explain guide',answer_mode='user')
    assert result['status']=='completed' and result['sources'],result
    assert result['presentation_status']=='success' and len(model.requests)==4
    assert result['usage']['total']['token_usage']['total_tokens']<16000
    last=model.requests[-1]
    if last.tool_choice=='none':
        assert last.tools==[] and any(m.role=='tool' and json.loads(m.content).get('verified_excerpts') for m in last.messages)
    else:assert any(m.role=='user' and m.content.startswith('{') for m in last.messages)
