"""Synthetic history pressure regressions; no provider or external storage."""
import json
import pytest
from tests.support.agent import mock_call
from agentic_rag.agent.history_window import HistoryWindow, compact_recent_navigation
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import prompt_anchor_for, prompt_components, _validate_links
from agentic_rag.llm.chat import ChatRequest, Message
from test_history_window import ledger_for, tools_round
from test_m6_user_presentation import FixtureQuery

SAFE=SafeData()

def overview(doc, count=50):
    return dict(ok=True,data=dict(result_kind='read_overview',navigation_only=True,mode='overview',
        document_id=doc,artifact_sha256='a'*64,heading_offset=0,total_headings=count,
        headings=[dict(section_id='a'*64+':heading-line-'+str(i+1),start_line=i+1,
                       end_line=i+1,level=1,title='heading '+str(i)+'x'*130) for i in range(count)],
        has_more=False,truncated=False,continuation=None))

def test_q3_recent_pages_are_bounded_with_real_continuation():
    base=[Message(role='system',content='policy'*600),Message(role='user',content='question')]
    request=ChatRequest(messages=base)
    anchor=prompt_anchor_for(request,1500)
    calls=[mock_call('read_document',dict(document_id=d,mode='overview',max_headings=50),d) for d in ('bitcoin','ethereum')]
    messages=base+[Message(role='assistant',tool_calls=calls)]+[Message(role='tool',tool_call_id=c.id,content=SAFE.json(overview(c.id))) for c in calls]
    before=prompt_components(request.model_copy(update={'messages':messages}),anchor,allow_rewrite=True)
    reduced,count=compact_recent_navigation(messages,SAFE)
    after=prompt_components(request.model_copy(update={'messages':reduced}),anchor,allow_rewrite=True)
    assert count==2 and after['prompt_token_reserve']<before['prompt_token_reserve']-15000
    assert after['estimator_mode'] in ('wire_bound','observed_overlap','prefix_bound')
    _validate_links(reduced)
    assert reduced[2]==messages[2]
    for message in reduced[3:]:
        page=json.loads(message.content)['data']
        assert len(page['headings'])==8 and page['continuation']['heading_offset']==8
        assert page['continuation']['document_id']==message.tool_call_id
        assert page['has_more'] and page['truncated'] and page['history_page_reduced']
        assert not json.loads(message.content).get('evidence_receipts')
    assert len(json.loads(messages[3].content)['data']['headings'])==50

def test_evidence_receipts_and_unrecognized_payload_never_compacted():
    call=mock_call('read_document',dict(document_id='a',mode='overview'),'a')
    payload=overview('a');payload['evidence_receipts']=[dict(evidence_id='ev_test')]
    messages=[Message(role='system',content='p'),Message(role='user',content='q')]+tools_round(call,payload)
    reduced,count=compact_recent_navigation(messages,SAFE)
    assert count==0 and reduced==messages
    with pytest.raises(ValueError):compact_recent_navigation(messages[:-1],SAFE)

def test_archive_retains_security_and_recoverable_error_codes():
    _,ledger=ledger_for(FixtureQuery());window=HistoryWindow(ledger,SAFE)
    base=[Message(role='system',content='p'),Message(role='user',content='q')]
    a=mock_call('read_document',dict(document_id='a'),'a')
    b=mock_call('read_document',dict(document_id='b'),'b')
    c=mock_call('search_documents',dict(query='next'),'c')
    messages=base+tools_round(a,dict(ok=False,error=dict(code='READ_OUTPUT_LIMIT_EXCEEDED'),padding='x'*4000))+tools_round(b,dict(ok=False,error=dict(code='DOCUMENT_INTEGRITY_FAILED'),padding='x'*4000))+tools_round(c,dict(ok=True,data=dict(results=[])))
    reduced,stats=window.compact(messages,ledger,{},max_chars=16000)
    assert stats['changed']
    archive=json.loads(reduced[2].content)
    assert [e['code'] for e in archive['tool_errors']]==['READ_OUTPUT_LIMIT_EXCEEDED','DOCUMENT_INTEGRITY_FAILED']
    assert archive['verified_excerpts']==[] and not ledger.items
    _validate_links(reduced)

@pytest.mark.parametrize('with_evidence',[False,True])
def test_runtime_compacts_before_budget_admission(monkeypatch,with_evidence):
    from tests.support.agent import mock_response
    from agentic_rag.agent.models import AgentSettings, EvidenceSettings, RetrievalStrategySettings
    from agentic_rag.agent.runtime import DocumentAgent
    from agentic_rag.llm.chat import ChatTokenUsage
    from test_read_presentation import setup_query
    text=''.join('# heading '+str(i)+' '+('z'*155)+'\nbody\n' for i in range(50))
    _,dispatcher,_=setup_query(monkeypatch,text)
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:
                args=dict(document_id='generic-id',start_line=2,stop_line=2) if with_evidence else dict(document_id='generic-id',start_line=999)
                response=mock_response(mock_call('read_document',args,'first'))
                usage=ChatTokenUsage(prompt_tokens=1900,completion_tokens=100,total_tokens=2000)
            elif self.calls==2:
                response=mock_response(mock_call('search_documents',dict(query='heading'),'search'))
                usage=ChatTokenUsage(prompt_tokens=1900,completion_tokens=100,total_tokens=2000)
            elif self.calls==3:
                response=mock_response(*[mock_call('read_document',dict(document_id='generic-id',mode='overview',max_headings=50),'overview'+str(i)) for i in range(2)])
                usage=ChatTokenUsage(prompt_tokens=8495,completion_tokens=100,total_tokens=8595)
            else:
                assert self.calls==4 and request.tools and request.tool_choice is None
                _validate_links(request.messages)
                pages=[json.loads(m.content)['data'] for m in request.messages if m.role=='tool' and json.loads(m.content).get('data',{}).get('result_kind')=='read_overview']
                assert len(pages)==2 and all(p['history_page_reduced'] and p['continuation']['heading_offset']==len(p['headings']) and len(p['headings']) in (1,4,8) for p in pages)
                response=mock_response(content=json.dumps(dict(answers=[])))
                usage=ChatTokenUsage(prompt_tokens=1000,completion_tokens=50,total_tokens=1050)
            return response.model_copy(update={'usage':usage})
    model=Model()
    settings=AgentSettings(max_total_tokens=30000,max_run_total_tokens=50000,max_llm_rounds=5,
        evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False))
    result=DocumentAgent(model,dispatcher,settings,research_protocol='semantic-lite-v1').run('Explain the documents')
    assert model.calls==4, (result.stop_reason, result.retrieval_statistics, result.errors)
    assert result.known_total_tokens<=30000
    if not with_evidence:assert result.answer is None





def test_latest_read_evidence_and_accounting_remain_untouched(monkeypatch):
    from test_read_presentation import setup_query, delivered
    text=''.join('line '+str(i)+' '+('x'*100)+'\n' for i in range(90))
    _,dispatcher,ledger=setup_query(monkeypatch,text)
    calls=[mock_call('read_document',dict(document_id='generic-id',mode='lines',start_line=start,stop_line=start+29),f'r{start}') for start in (1,31)]
    replies=[]
    for call in calls:
        raw=dispatcher.dispatch(call)
        assert raw.status=='success'
        decorated=ledger.decorate(call,raw,max_payload_chars=12000)
        replies.append(Message(role='tool',tool_call_id=call.id,content=decorated.payload_json))
    before={key:item.model_dump() for key,item in ledger.items.items()}
    messages=[Message(role='system',content='policy'),Message(role='user',content='question'),Message(role='assistant',tool_calls=calls)]+replies
    reduced,count=compact_recent_navigation(messages,SAFE,max_headings=1)
    assert count==0 and reduced==messages and len(ledger.items)==2
    assert {key:item.model_dump() for key,item in ledger.items.items()}==before
    assert [json.loads(m.content)['evidence_receipts'][0]['start_line'] for m in reduced[-2:]]==[1,31]
    ledger.validate_all()

def test_archive_preserves_old_navigation_or_refuses_if_it_cannot_fit():
    _,ledger=ledger_for(FixtureQuery());window=HistoryWindow(ledger,SAFE)
    base=[Message(role='system',content='p'),Message(role='user',content='q')]
    old=mock_call('read_document',dict(document_id='a',mode='overview'),'old')
    new=mock_call('search_documents',dict(query='next'),'new')
    page=overview('a',count=10)
    messages=base+tools_round(old,page)+tools_round(new,dict(ok=True,data=dict(results=[])))
    unchanged,info=window.compact(messages,ledger,{},max_chars=100)
    assert unchanged is messages and not info['changed']
    compact,info=window.compact(messages,ledger,{},max_chars=16000)
    # Whole navigation is retained; no evidence is fabricated. If no size is
    # saved, the original complete tool round is retained instead.
    if info['changed']:
        assert json.loads(compact[2].content)['navigation_pages']==[page['data']]
    else:assert compact is messages
    assert not ledger.items


def test_q9_zero_receipt_duplicate_navigation_compacts_before_admission():
    from agentic_rag.agent.history_window import compact_recent_navigation
    base = [Message(role='system', content='policy '*400), Message(role='user', content='对比 Bitcoin 与 Ethereum')]
    searches = [mock_call('search_documents', {'query': 'query '+str(i)}, 's'+str(i)) for i in range(3)]
    rows = [dict(document_id=d, title=d+' guide', rank=i) for i,d in enumerate(('Bitcoin','Ethereum'),1)]
    search_data = dict(ok=True, data=dict(result_kind='candidate_documents', results=rows))
    prior = base + [Message(role='assistant', tool_calls=searches)] + [Message(role='tool', tool_call_id=c.id, content=SAFE.json(search_data)) for c in searches]
    anchor_request = ChatRequest(messages=prior)
    anchor = prompt_anchor_for(anchor_request, 6215)
    calls = [mock_call('read_document', dict(document_id=d, mode='overview'), d) for d in ('Bitcoin','Ethereum')]
    pages = []
    for c in calls:
        page = overview(c.id, count=8)
        page['data']['chapter_index'] = [{k:h[k] for k in ('section_id','start_line','end_line','title')} for h in page['data']['headings']]
        page['data'].update(chapter_total=8, chapter_index_offset=0, chapter_index_complete=True, chapter_index_untrusted=True)
        pages.append(Message(role='tool', tool_call_id=c.id, content=SAFE.json(page)))
    messages = prior + [Message(role='system', content='guidance '*390), Message(role='assistant', tool_calls=calls)] + pages
    request = anchor_request.model_copy(update={'messages': messages})
    before = prompt_components(request, anchor, allow_rewrite=True)
    reduced, count = compact_recent_navigation(messages, SAFE, max_headings=8)
    after = prompt_components(request.model_copy(update={'messages': reduced}), anchor, allow_rewrite=True)
    print('synthetic reserve/bytes:', before['prompt_token_reserve'], after['prompt_token_reserve'], before['prompt_message_bytes'], after['prompt_message_bytes'])
    assert count == 2 and after['prompt_token_reserve'] < before['prompt_token_reserve']
    assert 9130 + before['prompt_token_reserve'] + 512 > 30000
    assert 9130 + after['prompt_token_reserve'] + 512 <= 30000
    _validate_links(reduced)
    for old, new in zip(pages, reduced[-2:]):
        a, b = json.loads(old.content)['data'], json.loads(new.content)['data']
        assert b['headings'] == a['headings'] and b['document_id'] == a['document_id']
        assert b['chapter_index_duplicate_of_headings'] is True
        assert not json.loads(new.content).get('evidence_receipts')


def test_q9_runtime_zero_receipt_navigation_can_reach_read(offline):
    from hashlib import sha256
    from agentic_rag.agent.assembly import published_dispatcher
    from tests.support.agent import mock_response
    from agentic_rag.agent.models import AgentSettings, EvidenceSettings, RetrievalStrategySettings
    from agentic_rag.agent.runtime import DocumentAgent
    from agentic_rag.llm.chat import ChatTokenUsage
    from agentic_rag.repository.models import DocumentReference
    from test_q4_synthetic_continuation import Query
    q = Query(); q.debug.bind_run()
    for doc, name in [('doc-2','Bitcoin'),('doc-3','Ethereum')]:
        body = ''.join('# '+name+' chapter '+str(i)+' '+('x'*110)+'\nsubstantive text\n' for i in range(8))
        digest = sha256(body.encode()).hexdigest()
        ref = q.repository.refs[doc].model_dump(mode='json')
        ref['title'] = name+' guide'; ref['source_sha256'] = digest
        ref['published']['unit']['content_asset']['sha256'] = digest
        q.repository.refs[doc] = DocumentReference.model_validate(ref); q.repository.texts[doc] = body
    class Model:
        def __init__(self): self.requests=[]
        def complete(self, request):
            _validate_links(request.messages); self.requests.append(request)
            n=len(self.requests)
            if n==1:
                response=mock_response(*[mock_call('search_documents',dict(query='query '+str(i)), 's'+str(i)) for i in range(3)])
                usage=ChatTokenUsage(prompt_tokens=2491,completion_tokens=100,total_tokens=2591)
            elif n==2:
                response=mock_response(*[mock_call('read_document',dict(document_id=d,mode='overview'), 'o'+str(i)) for i,d in enumerate(('doc-2','doc-3'))])
                usage=ChatTokenUsage(prompt_tokens=6215,completion_tokens=324,total_tokens=6539)
            elif n==3:
                pages=[json.loads(m.content)['data'] for m in request.messages if m.role=='tool' and json.loads(m.content).get('data',{}).get('result_kind')=='read_overview']
                assert len(pages)==2 and any(p.get('chapter_index_duplicate_of_headings') for p in pages)
                assert all(not json.loads(m.content).get('evidence_receipts') for m in request.messages if m.role=='tool')
                response=mock_response(mock_call('read_document',dict(document_id='doc-2',start_line=2,stop_line=2),'read'))
                usage=ChatTokenUsage(prompt_tokens=1000,completion_tokens=100,total_tokens=1100)
            else:
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                response=mock_response(content=json.dumps({'answers':[{'text':'The source was read.', 'evidence_ids':ids}]}))
                usage=ChatTokenUsage(prompt_tokens=1000,completion_tokens=100,total_tokens=1100)
            return response.model_copy(update={'usage':usage})
    model=Model()
    settings=AgentSettings(max_total_tokens=30000,max_run_total_tokens=50000,max_tool_calls=8,max_llm_rounds=3,
        evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False))
    result=DocumentAgent(model,published_dispatcher(q),settings,research_protocol='semantic-lite-v1').run('对比 Bitcoin 与 Ethereum 的设计')
    assert len(model.requests)>=3, (result.stop_reason,result.errors)
    assert result.executed_tool_calls==6 and result.evidence_report['ledger']['item_count']==1
    assert result.known_total_tokens <= 30000
    assert any(e.get('event')=='navigation_history_compacted' for e in result.trace)


from test_q4_synthetic_continuation import offline


def test_duplicate_chapter_compaction_refuses_unmatched_or_receipt():
    call=mock_call('read_document',dict(document_id='a',mode='overview'),'a')
    page=overview('a',count=2)
    chapter={k:page['data']['headings'][0][k] for k in ('section_id','start_line','end_line','title')}
    chapter['end_line'] += 1
    page['data']['chapter_index']=[chapter]
    messages=[Message(role='system',content='p'),Message(role='user',content='q')]+tools_round(call,page)
    assert compact_recent_navigation(messages,SAFE,max_headings=8)==(messages,0)
    page['data']['chapter_index'][0]['end_line'] -= 1
    page['evidence_receipts']=[dict(evidence_id='ev_test')]
    messages=[Message(role='system',content='p'),Message(role='user',content='q')]+tools_round(call,page)
    assert compact_recent_navigation(messages,SAFE,max_headings=8)==(messages,0)
