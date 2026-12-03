import pytest
from test_read_presentation import setup_query, delivered, offline

@pytest.mark.parametrize('prefix', ['Bitcoin', 'Ethereum'])
def test_overview_pages(monkeypatch, prefix):
    text=''.join(f'# {prefix} {i} '+('x'*160)+'\nbody\n' for i in range(50))
    _,d,ledger=setup_query(monkeypatch,text,limit=2500)
    args=dict(document_id='generic-id',mode='overview',max_headings=50)
    headings=[]
    for i in range(50):
        result,payload=delivered(d,ledger,args,f'o{i}')
        assert result.status=='success' and len(result.payload_json)<=2500
        page=payload['data'];headings.extend(page['headings'])
        assert page['navigation_only'] and not ledger.items
        if not page['has_more']:break
        assert page['continuation']['heading_offset']==len(headings)
        args=page['continuation']
    assert len(headings)==50
    assert [h['start_line'] for h in headings]==list(range(1,101,2))
    assert all(h['section_id'].endswith('heading-line-'+str(h['start_line'])) for h in headings)

def test_full_pages(monkeypatch):
    text=''.join(f'line {i} '+('x'*100)+'\n' for i in range(150))
    q,d,ledger=setup_query(monkeypatch,text,limit=2000)
    with pytest.raises(Exception):q.read_tool.execute(dict(document_id='generic-id',mode='full'))
    args=dict(document_id='generic-id',mode='full'); pages=[]
    for i in range(150):
        result,payload=delivered(d,ledger,args,f'p{i}')
        assert result.status=='success' and len(result.payload_json)<=2000
        page=payload['data'];pages.append(page['text'])
        receipt=payload['evidence_receipts'][0]
        assert receipt['document_id']=='generic-id'
        assert (receipt['start_line'],receipt['end_line'])==(page['start_line'],page['end_line'])
        if i==0:assert page['original_requested_mode']=='full' and page['effective_mode']=='lines' and page['truncated']
        if not page['has_more']:break
        args=page['continuation']
    assert ''.join(pages)==text and page['end_line']==150
    ledger.validate_all()

def test_huge_heading(monkeypatch):
    _,d,ledger=setup_query(monkeypatch,'# '+('x'*5000)+'\n',limit=1024)
    result,_=delivered(d,ledger,dict(document_id='generic-id',mode='overview'),'huge')
    assert result.error_code=='READ_OUTPUT_LIMIT_EXCEEDED' and len(result.payload_json)<=1024 and not ledger.items

# The positive case must leave room for a complete close plus the 512-token floor.
@pytest.mark.parametrize('bad_id,first_prompt,expect_close', [
    ('generic-id', 10147, False), ('generic-id', 9500, True), ('missing-id', 9500, False)])
def test_close_after_error_classification(bad_id, first_prompt, expect_close):
    import json
    from agentic_rag.agent.assembly import published_dispatcher
    from tests.support.agent import mock_call, mock_response
    from agentic_rag.agent.models import AgentSettings, EvidenceSettings, RetrievalStrategySettings
    from agentic_rag.agent.runtime import DocumentAgent
    from agentic_rag.llm.chat import ChatTokenUsage
    from test_read_failure_diagnostics import observed_query
    q=observed_query()
    class Model:
        calls=0
        def complete(self, request):
            self.calls+=1
            if self.calls==1:
                bad=mock_call('read_document',dict(document_id=bad_id,start_line=999),'bad')
                good=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'good')
                return mock_response(bad,good).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=first_prompt,completion_tokens=100,total_tokens=first_prompt+100)})
            assert expect_close and request.tool_choice=='none'
            ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            return mock_response(content=json.dumps(dict(answers=[dict(text='Verified fact',evidence_ids=ids)]))).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=1200,completion_tokens=100,total_tokens=1300)})
    model=Model()
    settings=AgentSettings(max_total_tokens=16000,evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False))
    result=DocumentAgent(model,published_dispatcher(q),settings,research_protocol='semantic-lite-v1').run('Explain guide')
    if expect_close:
        assert model.calls==2 and result.status=='completed_with_tool_errors'
        assert any(e.get('code')=='INVALID_DOCUMENT_POSITION' for e in result.errors)
        assert result.answer is not None
    else:
        assert model.calls==1 and result.answer is None
        if bad_id=='generic-id':
            assert result.stop_reason=='TOOL_ERRORS_WITH_TOKEN_LIMIT'
            assert any(e.get('code')=='INVALID_DOCUMENT_POSITION' for e in result.errors)
            assert result.evidence_report['ledger']['item_count']==1
            refused=next(e for e in q.debug._trace.events if e.get('budget_stage')=='closing_refused')
            assert refused['closing_min_prompt_reserve']+512>16000-result.known_total_tokens
