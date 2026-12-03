import json
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings, EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from test_q4_synthetic_continuation import Query, offline
from test_read_presentation import setup_query


def test_filtered_toc_is_verified_and_survives_delivery(monkeypatch):
    text = '# Book\n## 目录\ncontents\n## 交易确认\nreceipt text\n### Details\nbody\n## Consensus\nproof\n'
    q,d,ledger=setup_query(monkeypatch,text)
    call=mock_call('read_document',dict(document_id='generic-id',mode='overview',heading_query='absent'),'o')
    result=ledger.decorate(call,d.dispatch(call),max_payload_chars=12000)
    data=json.loads(result.payload_json)['data']
    assert [x['title'] for x in data['chapter_index']]==['交易确认','Consensus']
    assert data['chapter_index_complete'] and data['chapter_index_untrusted']
    assert data['headings']==[] and not ledger.items
    chapter=data['chapter_index'][0]
    read=mock_call('read_document',dict(document_id='generic-id',mode='section',section_id=chapter['section_id']),'r')
    receipt=json.loads(ledger.decorate(read,d.dispatch(read),max_payload_chars=12000).payload_json)
    assert receipt['evidence_receipts'] and receipt['data']['start_line']==chapter['start_line']
    ledger.validate_all()


def test_zero_evidence_navigation_reserves_calls_in_actual_model_history():
    q=Query()
    from hashlib import sha256
    from agentic_rag.repository.models import DocumentReference
    for i in (2,3):
        doc=f'doc-{i}'; text='# Guide\n## Chapter\nbody text\n'
        digest=sha256(text.encode()).hexdigest(); ref=q.repository.refs[doc].model_dump(mode='json')
        ref['source_sha256']=digest; ref['published']['unit']['content_asset']['sha256']=digest
        q.repository.refs[doc]=DocumentReference.model_validate(ref); q.repository.texts[doc]=text
    class Model:
        def __init__(self): self.step=0
        def complete(self,request):
            self.step+=1
            if self.step==1:
                return mock_response(*[mock_call('search_documents',dict(query='guides'),f's{i}') for i in range(2)])
            if self.step==2:
                return mock_response(*[mock_call('read_document',dict(document_id=f'doc-{i}',mode='overview',heading_query=query),f'{prefix}{i}') for prefix,query in (('o','unmatched'),('m','another')) for i in (2,3)])
            if self.step==3:
                pages=[json.loads(m.content)['data'] for m in request.messages if m.role=='tool' and m.tool_call_id.startswith('o')]
                assert all(p['chapter_index'] for p in pages)
                return mock_response(mock_call('read_document',dict(document_id='doc-2',mode='overview',heading_query='again'),'blocked'))
            if self.step==4:
                assert any(m.role=='tool' and m.tool_call_id=='blocked' and json.loads(m.content)['error']['code']=='NAVIGATION_BUDGET_RESERVED' for m in request.messages)
                return mock_response(mock_call('read_document',dict(document_id='doc-2',mode='lines',start_line=1,stop_line=2),'read'))
            ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            assert ids
            return mock_response(content=json.dumps({'answers':[{'text':'The guide has content.','evidence_ids':ids}]}))
    result=DocumentAgent(Model(),published_dispatcher(q),AgentSettings(max_total_tokens=30000,max_llm_rounds=8,max_tool_calls=8,evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guides')
    assert result.status=='completed', (result.stop_reason,result.errors)
    assert result.executed_tool_calls==6 and result.requested_tool_calls==8
    assert result.evidence_report['ledger']['item_count']>=1


def test_chapter_continuation_and_headingless(monkeypatch):
    text=''.join(f'# Chapter {i}\nbody\n' for i in range(120))
    _,d,ledger=setup_query(monkeypatch,text,limit=2000)
    args=dict(document_id='generic-id',mode='overview',heading_query='missing')
    titles=[]
    for i in range(120):
        call=mock_call('read_document',args,f'page{i}')
        result=ledger.decorate(call,d.dispatch(call),max_payload_chars=2000)
        assert result.status=='success'
        data=json.loads(result.payload_json)['data']
        titles.extend(h['title'] for h in data.get('chapter_index',[]))
        if data['chapter_index_complete']: break
        args=data['chapter_continuation']
    assert titles==[f'Chapter {i}' for i in range(120)]
    _,d,ledger=setup_query(monkeypatch,'plain text without headings\n')
    call=mock_call('read_document',dict(document_id='generic-id',mode='overview'),'empty')
    data=json.loads(ledger.decorate(call,d.dispatch(call),max_payload_chars=12000).payload_json)['data']
    assert not data.get('chapter_index') and not data['has_sections']
