import json
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings, EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.llm.chat import ChatTokenUsage
from test_read_presentation import setup_query, delivered, offline
from test_m6_user_presentation import FixtureQuery


def test_chapter_priority_and_distinct_continuations(monkeypatch):
    text = '# Book\n' + ''.join('## Chapter %d\n%s' % (i, ''.join('### Detail %d %d %s\nbody\n' % (i,j,'x'*80) for j in range(8))) for i in range(30))
    q,d,ledger=setup_query(monkeypatch,text,limit=3000)
    args=dict(document_id='generic-id',mode='overview')
    seen=[]
    for i in range(40):
        result,payload=delivered(d,ledger,args,'page'+str(i))
        assert result.status=='success' and len(result.payload_json)<=3000
        page=payload['data']; chapters=page['chapter_index']; assert chapters
        seen.extend(c['title'] for c in chapters)
        cursor=page.get('chapter_continuation')
        if not cursor: break
        assert cursor['heading_offset']>(args.get('heading_offset') or 0)
        assert page['continuation']['heading_offset'] != cursor['heading_offset']
        args=cursor
    else: pytest.fail('chapter pagination did not terminate')
    assert len(seen)==30 and len(set(seen))==30 and not ledger.items


def test_too_small_overview_fails_closed(monkeypatch):
    q,d,ledger=setup_query(monkeypatch,'# Book\n## '+('x'*4000)+'\nbody\n',limit=1024)
    result,_=delivered(d,ledger,dict(document_id='generic-id',mode='overview'),'small')
    assert result.status!='success' and not ledger.items


class Replay:
    def __init__(self, exhaust=False): self.requests=[]; self.exhaust=exhaust
    def complete(self,req):
        self.requests.append(req); n=len(self.requests)
        if n==1: calls=[mock_call('search_documents',{'query': 'needle '+str(i)},'s'+str(i)) for i in range(2)]
        elif n in (2,3,4): calls=[mock_call('read_document',{'document_id':'generic-id','mode':'overview','heading_offset':(n-2)*1},'o%d%d'%(n,i)) for i in range(2)]
        elif n==5: calls=[mock_call('read_document',{'document_id':'generic-id','start_line':2,'stop_line':3},'r'+str(i)) for i in range(2)]
        else:
            assert req.tool_choice=='none' and not req.tools
            ids=[r['evidence_id'] for m in req.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            ids=list(dict.fromkeys(ids))
            assert ids
            return mock_response(content=json.dumps({'answers':[{'text':'The guide contains examples.','evidence_ids':ids}]})).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=100,completion_tokens=10,total_tokens=110)})
        total=30000 if self.exhaust and n==5 else 110
        return mock_response(*calls).model_copy(update={'usage':ChatTokenUsage(prompt_tokens=total-10,completion_tokens=10,total_tokens=total)})

@pytest.mark.parametrize('attempts,expected',[(6,'FINAL_ANSWER'),(5,'LLM_ATTEMPT_LIMIT')])
def test_last_round_evidence_gets_bounded_final_opportunity(attempts,expected):
    model=Replay(); settings=AgentSettings(max_llm_rounds=5,max_llm_attempts=attempts,max_tool_calls=8,max_identical_tool_calls=10,max_finalization_requests=0,evidence=EvidenceSettings(enabled=True))
    result=DocumentAgent(model,published_dispatcher(FixtureQuery()),settings,research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.stop_reason==expected, result.model_dump()
    assert result.research_llm_rounds==5 and result.llm_attempts==attempts
    if attempts==6:
        assert result.status=='completed' and result.finalization_requests==1 and result.answer_validation_status=='reference_validated'
    else: assert result.answer is None and result.finalization_requests==0


def test_token_exhaustion_fails_without_answer():
    model=Replay()
    settings=AgentSettings(max_llm_rounds=5,max_llm_attempts=6,max_tool_calls=8,max_total_tokens=100,evidence=EvidenceSettings(enabled=True))
    result=DocumentAgent(model,published_dispatcher(FixtureQuery()),settings,research_protocol='semantic-lite-v1').run('Explain guide')
    assert result.stop_reason=='TOKEN_LIMIT' and result.answer is None
    assert result.llm_attempts==0 and result.finalization_requests==0
