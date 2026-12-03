"""Metadata-only reproduction of failed Reads and conservative budget refusal."""
import json
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from types import SimpleNamespace as NS
import httpx
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.models import AgentSettings,EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import prompt_envelope,prompt_anchor_for
from agentic_rag.llm.chat import ChatRequest,ChatTokenUsage,Message
from agentic_rag.query_debug import QueryDebug
from test_debug_run_layout import extractor
from test_m6_user_presentation import FixtureQuery

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No real service or model')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)

class MemoryTrace:
    def __init__(self):
        self._mutex=RLock();self.event_sequence=0;self.run_id='run_20261111T010000_'+'2'*32
        self.run_context=NS(diagnostic_id='a52-'+'1'*32);self.events=[]
    def _write(self,name,value):self.events.append(value)

def observed_query():
    q=FixtureQuery();q.debug=QueryDebug(False);q.debug._trace=MemoryTrace();return q


def test_hash_only_published_read_is_rejected_schema_now_omits_both_optional_fields():
    q=observed_query();d=published_dispatcher(q)
    schema=next(t.parameters for t in d.schemas if t.name=='read_document')
    assert not {'expected_sha256','expected_reference'} & set(schema['properties'])
    plain=dict(document_id='generic-id',start_line=1,stop_line=3)
    assert d.dispatch(mock_call('read_document',plain,'plain')).status=='success'
    result=d.dispatch(mock_call('read_document',{**plain,'expected_sha256':q.repository.digest},'hash-only'))
    assert result.error_code=='DOCUMENT_VERSION_CHANGED'
    assert q.debug._trace.events[-1]['error_code']==result.error_code
    assert d.dispatch(mock_call('read_document',{**plain,'expected_sha256':q.repository.digest,
        'expected_reference':q.repository.ref.model_dump(mode='json')},'bound-pair')).status=='success'


def test_oversized_read_is_compacted_and_receipt_overflow_is_distinct():
    q=observed_query();q.repository.ref=q.repository.ref.model_copy(update={'title':'synthetic '*2000})
    result=published_dispatcher(q).dispatch(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'huge'))
    assert result.status=='success' and len(result.payload_json)<=12000
    assert json.loads(result.payload_json)['data']['title_truncated']
    q=FixtureQuery();d=published_dispatcher(q);d.bounded_search=False;call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'receipt')
    raw=d.dispatch(call);assert raw.status=='success'
    ledger=EvidenceLedger(d._tools,EvidenceSettings(enabled=True),run_id='synthetic',safe=SafeData(),record=lambda e:None,delivery_validator=d.validate_delivery,compact_receipts=False)
    delivered=ledger.decorate(call,raw,max_payload_chars=len(raw.payload_json)+1)
    assert delivered.status=='success' and not ledger.items and ledger.dropped_items==1


def test_two_read_errors_then_budget_block_keep_both_causes_and_exact_codes():
    q=observed_query();d=published_dispatcher(q)
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:
                response=mock_response(mock_call('search_documents',dict(query='needle'),'s1'),mock_call('search_documents',dict(query='guide'),'s2'))
                usage=ChatTokenUsage(prompt_tokens=3500,completion_tokens=208,total_tokens=3708)
            else:
                assert self.calls==2
                response=mock_response(*[mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=n,expected_sha256=q.repository.digest),'r'+str(n)) for n in (2,3)])
                usage=ChatTokenUsage(prompt_tokens=6635,completion_tokens=179,total_tokens=6814)
            return response.model_copy(update={'usage':usage})
    model=Model()
    result=DocumentAgent(model,d,AgentSettings(max_total_tokens=16000,evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('Explain guide')
    assert model.calls==2 and result.known_total_tokens==10522 and result.answer is None
    assert result.stop_reason=='TOOL_ERRORS_WITH_TOKEN_LIMIT'
    assert [e['code'] for e in result.errors if e['kind']=='tool']==['DOCUMENT_VERSION_CHANGED']*2
    assert any(e['kind']=='budget' and e['code']=='TOKEN_LIMIT' for e in result.errors)
    assert result.evidence_report['ledger']['item_count']==0
    events=q.debug._trace.events
    assert any(e.get('phase')=='budget_admission' and e['known_total_tokens']==10522 for e in events)
    assert [e['error_code'] for e in events if e.get('phase')=='agent_pipeline' and e['action']=='read_document']==['DOCUMENT_VERSION_CHANGED']*2


def test_historical_reservation_math_does_not_equal_actual_usage():
    assert 16000-3708-584==11708
    assert 11708-6635==5073
    assert 16000-10522==5478<6635
    request=ChatRequest(messages=[Message(role='user',content='synthetic')])
    anchor=prompt_anchor_for(request,6635)
    next_request=request.model_copy(update={'messages':request.messages+[Message(role='assistant',content='synthetic failure')]})
    assert prompt_envelope(next_request,anchor)>5478


def test_metadata_only_reads_summary_and_platform_never_request_response(tmp_path,monkeypatch):
    module=extractor();diag='a52-'+'1'*32;rid='run_20261111T010000_'+'2'*32
    folder=tmp_path/'user_synthetic'/rid;platform=folder/'platform';llm=folder/'llm'
    platform.mkdir(parents=True);llm.mkdir()
    (platform/'event_0001.json').write_text(json.dumps(dict(run_id=rid,diagnostic_id=diag,action='read_document',outcome='failed',error_code='DOCUMENT_VERSION_CHANGED',phase='dispatcher')))
    (llm/('run_summary_'+diag+'.json')).write_text(json.dumps(dict(run_id=rid,agent_run_id=diag,error_codes=['TOOL_RESULT_LIMIT_EXCEEDED','DOCUMENT_VERSION_CHANGED','PRIVATE_KEY'],token_admission=dict(known_total_tokens=10522,prompt_token_reserve=7000,refused=True),tool_errors=[dict(tool='read_document',code='DOCUMENT_VERSION_CHANGED')],body='PRIVATE_BODY')))
    for name in ('request_000001.json','response_000001.json'):(llm/name).write_text('PRIVATE_RAW')
    read=Path.read_text
    def guarded(path,*args,**kwargs):
        assert not path.name.startswith(('request_','response_'))
        return read(path,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',guarded)
    report=module.inspect_run(tmp_path,diag,metadata_only=True)
    assert report['matched'] and report['runs'][0]['calls']==[]
    assert report['runs'][0]['agent'][0]['error_codes']==['TOOL_RESULT_LIMIT_EXCEEDED','DOCUMENT_VERSION_CHANGED','OTHER_ERROR']
    assert report['runs'][0]['events'][0]['error_code']=='DOCUMENT_VERSION_CHANGED'
    assert report['runs'][0]['agent'][0]['token_admission']['refused']==1
    assert 'PRIVATE' not in json.dumps(report)


def test_debug_only_accepts_fixed_error_codes_and_phase():
    q=observed_query();q.debug.record_tool('read_document','failed',error_code='PRIVATE_KEY',phase=['PRIVATE_PHASE'],body='PRIVATE_BODY')
    event=q.debug._trace.events[-1]
    assert event['error_code']=='OTHER_ERROR' and 'phase' not in event
    assert 'PRIVATE' not in json.dumps(event)
