"""Fixed-enum registration diagnostics; no runtime KB, HTTP or LLM."""
import json
from pathlib import Path
import pytest
import httpx
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.evidence_models import EvidenceError
from agentic_rag.agent.models import AgentSettings,EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.registration_diagnostics import REGISTRATION_SKIP_REASONS
from test_m6_user_presentation import FixtureQuery,MemoryRepository
from test_read_failure_diagnostics import observed_query
from test_debug_run_layout import extractor

@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No real service/model')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)


def binding(q,settings=None):
    d=published_dispatcher(q);events=[]
    ledger=EvidenceLedger(d._tools,settings or EvidenceSettings(enabled=True),run_id='synthetic',safe=SafeData(),record=events.append,delivery_validator=d.validate_delivery,compact_receipts=True)
    return d,ledger,events


@pytest.mark.parametrize('case,reason',[('overview','READ_OVERVIEW'),('empty','READ_EMPTY_TEXT'),
    ('find','FIND_NO_MATCHES'),('limited','RESULT_OUTPUT_LIMITED'),
    ('unsupported','UNSUPPORTED_TOOL'),('failed','RESULT_NOT_SUCCESS'),('search','SEARCH_CANDIDATE')])
def test_earliest_skip_does_not_change_result_or_register(case,reason,monkeypatch):
    if case=='empty':monkeypatch.setattr(MemoryRepository,'text','')
    q=FixtureQuery();d,ledger,events=binding(q)
    call=mock_call('find_in_document',dict(document_id='generic-id',query='absent'),'x') if case=='find' else mock_call('search_documents',dict(query='guide'),'x') if case=='search' else mock_call('read_document',dict(document_id='generic-id',**(dict(mode='overview') if case=='overview' else {})),'x')
    raw=d.dispatch(call)
    if case=='limited':raw=raw.model_copy(update={'output_limited':True})
    if case=='unsupported':ledger.bindings[call.name]=object()
    if case=='failed':raw=d.reject(call,'TOOL_EXECUTION_FAILED',executed=True)
    result=ledger.decorate(call,raw,max_payload_chars=12000)
    assert result is raw and not ledger.items and ledger.registration_validation_probes==0
    assert ledger.registration_skip_reason==reason and ledger.registration_skip_counts=={reason:1}
    event=next(e for e in events if e['event']=='evidence_registration_skipped')
    assert set(event)=={'event','registration_skip_reason'}


def test_positive_read_find_reset_reason_and_tamper_still_fails():
    q=FixtureQuery();d,ledger,_=binding(q)
    overview=mock_call('read_document',dict(document_id='generic-id',mode='overview'),'o')
    ledger.decorate(overview,d.dispatch(overview),max_payload_chars=12000)
    for name,args in [('read_document',dict(document_id='generic-id',start_line=1,stop_line=3)),('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1))]:
        call=mock_call(name,args,name);result=ledger.decorate(call,d.dispatch(call),max_payload_chars=12000)
        assert json.loads(result.payload_json)['evidence_receipts'] and ledger.registration_skip_reason is None
    assert ledger.items and ledger.registration_validation_probes>0
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'tamper')
    raw=d.dispatch(call);payload=json.loads(raw.payload_json);payload['data']['text']='FORGED_PRIVATE_TEXT'
    with pytest.raises(EvidenceError):ledger.decorate(call,raw.model_copy(update={'payload_json':json.dumps(payload)}),max_payload_chars=12000)
    ledger.validate_all()


@pytest.mark.parametrize('setting,reason',[({'max_excerpt_chars':1},'EXCERPT_LIMIT'),({'max_total_excerpt_chars':1},'TOTAL_EXCERPT_LIMIT')])
def test_limits_preserve_drop_semantics(setting,reason):
    d,ledger,_=binding(FixtureQuery(),EvidenceSettings(enabled=True,**setting))
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r')
    result=ledger.decorate(call,d.dispatch(call),max_payload_chars=12000)
    assert result.status=='success' and not ledger.items and ledger.dropped_items==1
    assert ledger.registration_validation_probes==1 and ledger.registration_skip_reason==reason


def test_receipt_and_item_limits_have_fixed_reasons():
    d,ledger,_=binding(FixtureQuery())
    call=mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'receipt')
    raw=d.dispatch(call);ledger.decorate(call,raw,max_payload_chars=len(raw.payload_json)+1)
    assert ledger.registration_skip_reason=='RECEIPT_PAYLOAD_LIMIT' and not ledger.items
    d,ledger,_=binding(FixtureQuery(),EvidenceSettings(enabled=True,max_items=1))
    for line in (1,2):
        call=mock_call('read_document',dict(document_id='generic-id',start_line=line,stop_line=line),str(line))
        ledger.decorate(call,d.dispatch(call),max_payload_chars=12000)
    assert len(ledger.items)==1 and ledger.registration_skip_reason=='ITEM_LIMIT'


def test_pipeline_reports_reasons_per_tool_without_raw_fields():
    q=observed_query()
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:return mock_response(mock_call('search_documents',dict(query='guide'),'s'))
            assert self.calls==2
            return mock_response(mock_call('find_in_document',dict(document_id='generic-id',query='absent'),'f'),mock_call('read_document',dict(document_id='generic-id',mode='overview'),'r'))
    result=DocumentAgent(Model(),published_dispatcher(q),AgentSettings(max_llm_rounds=2,evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('PRIVATE_QUESTION')
    assert result.answer is None and result.evidence_report['ledger']['item_count']==0
    events=[e for e in q.debug._trace.events if e.get('phase')=='agent_pipeline']
    assert [e.get('registration_skip_reason') for e in events]==['SEARCH_CANDIDATE','FIND_NO_MATCHES','READ_OVERVIEW']
    assert [e['registration_skip_total'] for e in events]==[1,2,3]
    assert 'PRIVATE_QUESTION' not in json.dumps(events) and 'generic-id' not in json.dumps(events)


def test_metadata_only_projects_reasons_and_context_counts(tmp_path,monkeypatch):
    module=extractor();assert module.REGISTRATION_SKIP_REASONS==REGISTRATION_SKIP_REASONS
    diag='a52-'+'1'*32;rid='run_20261111T010000_'+'2'*32
    root=tmp_path/'user_synthetic'/rid/'platform';root.mkdir(parents=True)
    for index,reason in enumerate(['READ_OVERVIEW','PRIVATE_KEY']):
        (root/f'event_{index}.json').write_text(json.dumps(dict(diagnostic_id=diag,run_id=rid,action='read_document',outcome='ok',phase='agent_pipeline',registration_skip_reason=reason,registration_skip_total=index+1,evidence_count=0,receipt_count=0,body='PRIVATE_BODY')))
    (root/'event_3.json').write_text(json.dumps(dict(diagnostic_id=diag,run_id=rid,action='agent_tool',outcome='failed',phase='context_window',context_compactions=1,context_before_chars=12083,context_after_chars=9645,prompt_reserve_before=10018,prompt_reserve_after=11398)))
    raw=root.parent/'llm';raw.mkdir();(raw/'request_1.json').write_text('PRIVATE_RAW')
    read=Path.read_text
    def checked(path,*a,**k):
        assert not path.name.startswith('request_');return read(path,*a,**k)
    monkeypatch.setattr(Path,'read_text',checked)
    report=module.inspect_run(tmp_path,diag,metadata_only=True);events=report['runs'][0]['events']
    assert {e['registration_skip_reason'] for e in events if e['phase']=='agent_pipeline'}=={'READ_OVERVIEW','OTHER'}
    assert next(e for e in events if e['phase']=='context_window')['prompt_reserve_after']==11398
    assert 'PRIVATE' not in json.dumps(report)


def test_skip_log_failure_cannot_change_tool_result():
    d,ledger,_=binding(FixtureQuery())
    def broken(event):raise OSError('PRIVATE_LOG_PATH')
    ledger.record=broken
    call=mock_call('read_document',dict(document_id='generic-id',mode='overview'),'o')
    raw=d.dispatch(call)
    assert ledger.decorate(call,raw,max_payload_chars=12000) is raw
    assert ledger.registration_skip_reason=='READ_OVERVIEW' and not ledger.items
