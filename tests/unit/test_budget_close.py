"""Bounded real-Ledger closing projection and cumulative budget, fully offline."""
import json
from types import SimpleNamespace as NS
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.budget_close import bounded_close
from agentic_rag.agent.token_budget import prompt_envelope,prompt_anchor_for,prompt_components,_validate_links,_controls
from agentic_rag.agent.models import AgentSettings,EvidenceSettings,RetrievalStrategySettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.evidence_models import EvidenceError
from agentic_rag.agent.lite_runtime import ResearchLiteState
from agentic_rag.agent.safety import SafeData
from agentic_rag.llm.chat import ChatRequest,Message,ChatTokenUsage
from test_registration_diagnostics import binding,offline
from test_read_failure_diagnostics import observed_query
from test_debug_run_layout import extractor

SAFE=SafeData()

def registered():
    q=observed_query();d,ledger,_=binding(q)
    read=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'read')
    find=mock_call('find_in_document',dict(document_id='generic-id',query='needle',context_lines=0,max_matches=2),'find')
    replies=[ledger.decorate(c,d.dispatch(c),max_payload_chars=12000) for c in (read,find)]
    messages=[Message(role='system',content='policy'),Message(role='user',content='question'),
        Message(role='assistant',tool_calls=[read,find])]+[Message(role='tool',tool_call_id=c.id,content=r.payload_json) for c,r in zip((read,find),replies)]
    return q,d,ledger,ChatRequest(messages=messages,tools=d.schemas,response_format='json_object')

def test_closing_is_whole_verified_text_with_original_calls_and_receipts(monkeypatch):
    q,d,ledger,request=registered();assert len(ledger.items)==3
    before={eid:item.model_dump() for eid,item in ledger.items.items()}
    def forbidden(*a,**k):pytest.fail('No extra repository audits during projection')
    with monkeypatch.context() as patch:
        patch.setattr(q.repository,'get_markdown',forbidden)
        close,ids=bounded_close(request,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)
    assert close and len(ids)==3 and close.tools==[] and close.tool_choice=='none'
    _validate_links(close.messages)
    assert 'tools' not in _controls(close)
    old={c.id:c for m in request.messages for c in m.tool_calls}
    for message in close.messages:
        for call in message.tool_calls:assert call==old[call.id]
        if message.role=='tool':
            for row in json.loads(message.content)['verified_excerpts']:
                item=ledger.items[row['evidence_id']]
                assert row['text']==item.reference.excerpt
                assert (row['start_line'],row['end_line'])==(item.reference.position.start_line,item.reference.position.end_line)
    assert {eid:item.model_dump() for eid,item in ledger.items.items()}==before
    ledger.note_provider_request(close.messages)
    assert all(i['record_status']=='included_in_provider_request' for i in ledger.audit()['items'])
    state=ResearchLiteState('question',ledger,ledger.settings,record=lambda e:None,max_answer_chars=10000)
    state.validate_final_evidence_output(json.dumps(dict(answers=[dict(text='Source fact',evidence_ids=list(ids))])),allowed_evidence_ids=ids)
    ledger.validate_all()
    q.repository.active=False
    with pytest.raises(EvidenceError):ledger.validate_all()


def test_selection_never_truncates_and_rejects_omitted_citations():
    q,d,ledger,request=registered()
    all_close,all_ids=bounded_close(request,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)
    minimum=None
    for limit in range(500,3000,25):
        close,ids=bounded_close(request,ledger,{},SAFE,prompt_budget=limit,max_chars=10000)
        if close and len(ids)<len(all_ids):minimum=(close,ids);break
    assert minimum
    close,ids=minimum;ledger.note_provider_request(all_close.messages)
    omitted=next(e for e in all_ids if e not in ids)
    state=ResearchLiteState('question',ledger,ledger.settings,record=lambda e:None,max_answer_chars=10000)
    with pytest.raises(EvidenceError,match='LITE_EVIDENCE_UNKNOWN'):
        state.validate_final_evidence_output(json.dumps(dict(answers=[dict(text='Source fact',evidence_ids=[omitted])])),allowed_evidence_ids=ids)
    assert state.output is None
    assert bounded_close(request,ledger,{},SAFE,prompt_budget=1,max_chars=10000)==(None,frozenset())


def test_no_evidence_bad_links_and_scope_fail_closed():
    q,d,ledger,request=registered()
    item=next(iter(ledger.items.values()));eid=item.evidence_id
    ledger.items[eid]=item.model_copy(update={'run_id':'other'})
    with pytest.raises(EvidenceError):bounded_close(request,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)
    ledger.items.clear()
    assert bounded_close(request,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)==(None,frozenset())
    pending=request.model_copy(update={'messages':request.messages[:-1]})
    with pytest.raises(ValueError):bounded_close(pending,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)


def historical_shape():
    q,d,ledger,base_request=registered();latest=base_request.messages[2:]
    base=[Message(role='system',content='policy '+'p'*1993),Message(role='user',content='question')]
    after=base+[Message(role='user',content='archive '+'a'*3992)]+latest
    # Synthetic presentation filler only. Closing obtains text from Ledger,
    # never promotes this untrusted tool payload to evidence.
    latest[1].content=''
    latest[1].content='x'*(22146-len(SAFE.json([m.wire() for m in after])))
    compact=base_request.model_copy(update={'messages':after})
    diff=30602-prompt_envelope(compact);assert diff>=0
    compact.tools[0]=compact.tools[0].model_copy(update={'description':compact.tools[0].description+'d'*diff})
    search=mock_call('search_documents',dict(query='synthetic'),'search')
    old=[Message(role='assistant',tool_calls=[search]),Message(role='tool',tool_call_id=search.id,content='')]
    before=base+old+latest
    old[-1].content='z'*(27684-len(SAFE.json([m.wire() for m in before])))
    original=compact.model_copy(update={'messages':before})
    added=sum(len(SAFE.json(m.wire()).encode()) for m in latest)
    observed=23670-added-64*len(latest)-256;assert observed>0
    anchor=prompt_anchor_for(compact.model_copy(update={'messages':base+old}),observed)
    return ledger,original,compact,anchor


def test_historical_shape_measurement(capsys):
    ledger,original,compact,anchor=historical_shape()
    assert len(SAFE.json([m.wire() for m in original.messages]))==27684
    assert len(SAFE.json([m.wire() for m in compact.messages]))==22146
    assert prompt_envelope(original,anchor)==23670
    assert prompt_envelope(compact,anchor)==30602
    known=10247;remaining=16000-known
    close,ids=bounded_close(original,ledger,{},SAFE,prompt_budget=remaining-512,max_chars=64000)
    assert close and ids and prompt_envelope(close)+512<=remaining
    print(json.dumps(dict(before=23670,after_compaction=30602,closing=prompt_envelope(close),known=known,remaining=remaining,selected_evidence=len(ids))))


@pytest.mark.parametrize('outcome',['success','overspend','forged','tool','missing_usage','retry'])
# 9500 leaves room for the current complete closing envelope and 512-token floor.
@pytest.mark.parametrize('first_prompt,can_close',[(10147,False),(9500,True)],ids=['insufficient','sufficient'])
def test_runtime_one_budgeted_close_and_hard_usage_cap(outcome,first_prompt,can_close):
    q=observed_query()
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:return mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r')).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=first_prompt,completion_tokens=100,total_tokens=first_prompt+100)})
            assert can_close and self.calls==2 and request.tool_choice=='none' and request.tools==[]
            assert prompt_envelope(request)+first_prompt+100+request.max_output_tokens<=16000
            ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            assert ids
            response=mock_response(content=json.dumps(dict(answers=[dict(text='Verified source fact',evidence_ids=['ev_forged'] if outcome=='forged' else ids)])))
            if outcome=='tool':response=mock_response(mock_call('search_documents',dict(query='forbidden'),'bad'))
            usage=None if outcome=='missing_usage' else ChatTokenUsage(prompt_tokens=6500 if outcome=='overspend' else 1200,completion_tokens=100,total_tokens=6600 if outcome=='overspend' else 1300)
            return response.model_copy(update={'usage':usage,'retries':1 if outcome=='retry' else 0})
    model=Model();settings=AgentSettings(max_total_tokens=16000,evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False))
    result=DocumentAgent(model,published_dispatcher(q),settings,research_protocol='semantic-lite-v1').run('Explain guide')
    if not can_close:
        assert model.calls==1 and result.stop_reason=='TOKEN_LIMIT' and result.answer is None
        assert result.known_total_tokens==10247 and result.evidence_report['ledger']['item_count']==1
        refused=next(e for e in q.debug._trace.events if e.get('budget_stage')=='closing_refused')
        assert refused['closing_min_prompt_reserve']+512>16000-result.known_total_tokens
        return
    assert model.calls==2 and result.finalization_requests==0
    assert (result.status=='completed')==(outcome=='success')
    if outcome!='success':assert result.answer is None
    if outcome=='overspend':assert result.stop_reason=='TOKEN_LIMIT' and result.known_total_tokens==16200
    events=q.debug._trace.events
    close=next(e for e in events if e.get('budget_stage')=='closing')
    assert close['prompt_tool_bytes']==0 and close['usage_anchor_used']==0 and close['closing_evidence_count']==1
    if outcome!='missing_usage':assert any(e.get('budget_stage')=='actual_usage' and e['actual_prompt_tokens']>=0 for e in events)
    assert 'generic-id' not in json.dumps(events) and 'Verified source fact' not in json.dumps(events)


def test_unicode_escaping_components_and_metadata_projection(tmp_path):
    _,_,ledger,request=registered()
    request.messages[1].content='中文😀\\\"\n\t'
    components=prompt_components(request)
    assert components['prompt_message_bytes']>len(SAFE.json([m.wire() for m in request.messages]))
    assert components['prompt_token_reserve']==components['prompt_wire_bytes']+components['prompt_overhead_tokens']
    q=observed_query();q.debug.record_tool('agent_tool','ok',phase='budget_admission',budget_stage='closing',**components,raw_body='PRIVATE')
    e=q.debug._trace.events[-1];folder=tmp_path/'user_synthetic'/e['run_id']/'platform';folder.mkdir(parents=True)
    (folder/'event_1.json').write_text(json.dumps(e))
    event=extractor().inspect_run(tmp_path,e['diagnostic_id'],metadata_only=True)['runs'][0]['events'][0]
    assert event['budget_stage']=='closing' and event['prompt_wire_bytes']==components['prompt_wire_bytes']
    assert 'PRIVATE' not in json.dumps(event)

def test_actual_adapter_omits_tool_schema_on_closing_wire():
    import httpx
    from agentic_rag.llm.config import APIConfig,LLMConfig
    from agentic_rag.llm.adapters.openai_compatible import OpenAICompatibleClient
    _,_,ledger,request=registered()
    close,ids=bounded_close(request,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)
    seen=[]
    def handle(req):
        body=json.loads(req.content);seen.append(body)
        assert body['tool_choice']=='none' and 'tools' not in body
        assert body['messages']==[m.wire() for m in close.messages]
        assert body['thinking']=={'type':'disabled'}
        return httpx.Response(200,json=dict(choices=[dict(message=dict(role='assistant',content='{}'),finish_reason='stop')],usage=dict(prompt_tokens=20,completion_tokens=5,total_tokens=25)))
    config=LLMConfig(enabled=True,api=APIConfig(provider='deepseek',base_url='http://127.0.0.1:9999',model='synthetic',api_key='synthetic-test-key'))
    client=OpenAICompatibleClient(config,transport=httpx.MockTransport(handle))
    try:client.complete_chat(close.model_copy(update={'max_output_tokens':512}))
    finally:client.close()
    assert len(seen)==1 and config.api.max_retries==0


def test_runtime_refuses_close_when_actual_remaining_is_insufficient():
    q=observed_query()
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1;assert self.calls==1
            return mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r')).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=15300,completion_tokens=100,total_tokens=15400)})
    model=Model();result=DocumentAgent(model,published_dispatcher(q),AgentSettings(max_total_tokens=16000,evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.stop_reason=='TOKEN_LIMIT' and result.answer is None and model.calls==1
    assert result.evidence_report['ledger']['item_count']==1
    refused=next(e for e in q.debug._trace.events if e.get('budget_stage')=='closing_refused')
    assert refused['closing_min_prompt_reserve']>600 and refused['closing_candidate_count']==1


def test_closing_preserves_unicode_and_escaped_excerpt(monkeypatch):
    from test_m6_user_presentation import MemoryRepository
    monkeypatch.setattr(MemoryRepository,'text','# Guide\nneedle 中文😀 "\\\t\nneedle two\n')
    _,_,ledger,request=registered()
    close,ids=bounded_close(request,ledger,{},SAFE,prompt_budget=5000,max_chars=10000)
    assert close and ids
    for message in close.messages:
        if message.role=='tool':
            for row in json.loads(message.content)['verified_excerpts']:assert row['text']==ledger.items[row['evidence_id']].reference.excerpt
    ledger.note_provider_request(close.messages);ledger.validate_all()


def test_continuation_preserves_real_pairs_tools_and_coverage():
    from agentic_rag.agent.budget_close import research_continuation
    from agentic_rag.agent.evidence_acquisition import AcquisitionGuidance
    q, dispatcher, ledger, request = registered()
    class Coverage:
        def status_guidance(self, ledger):
            return AcquisitionGuidance(role='system', content='Structural source receipt status: Day3 discovered_unread; Day4 discovered_unread')
    continued = research_continuation(request, ledger, {}, SAFE, coverage=Coverage(), max_chars=30000)
    assert continued and continued.tools == request.tools and continued.tool_choice == request.tool_choice
    _validate_links(continued.messages)
    assert 'Day3' in continued.messages[-1].content and 'Day4' in continued.messages[-1].content
    assert 'Budget close: no tools' not in ''.join(m.content or '' for m in continued.messages)
    for message in continued.messages:
        if message.role == 'tool':
            for row in json.loads(message.content)['verified_excerpts']:
                assert row['text'] == ledger.items[row['evidence_id']].reference.excerpt
    assert prompt_envelope(continued) > 0
