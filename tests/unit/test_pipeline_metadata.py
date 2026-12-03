"""Offline native Agent/Ledger completion metadata regressions."""
import json
from contextlib import nullcontext
from types import SimpleNamespace as NS
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.agent.models import AgentSettings,EvidenceSettings
from agentic_rag.agent.registration_diagnostics import tool_output_metadata,completion_metadata,record_completion
from test_read_failure_diagnostics import observed_query
from test_registration_diagnostics import offline
from test_m6_user_presentation import MemoryRepository
from test_debug_run_layout import extractor
from test_diagnose_published_tool import load

CALLS=[('search_documents',dict(query='guide',top_k=1)),
       ('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1)),
       ('read_document',dict(document_id='generic-id',mode='lines',start_line=1,max_lines=5))]

def run_agent(query,calls):
    class Model:
        count=0
        def complete(self,request):
            self.count+=1
            assert self.count==1
            return mock_response(*(mock_call(n,a,str(i)) for i,(n,a) in enumerate(calls)))
    result=DocumentAgent(Model(),published_dispatcher(query),AgentSettings(max_llm_rounds=1,
        evidence=EvidenceSettings(enabled=True)),research_protocol='semantic-lite-v1').run('PRIVATE_QUESTION')
    return result,[e for e in query.debug._trace.events if e.get('phase')=='agent_pipeline']

def test_agent_and_standalone_metadata_parity(monkeypatch):
    result,events=run_agent(observed_query(),CALLS)
    assert result.evidence_report['ledger']['item_count']==1  # Same verified range is deduplicated.
    assert [e['evidence_registration_probes_delta'] for e in events]==[0,1,1]
    assert [e['receipt_count'] for e in events]==[0,1,1]
    assert [e['evidence_count'] for e in events]==[0,1,1]
    assert events[-1]['read_mode']=='lines' and events[-1]['read_text_chars']==len(MemoryRepository.text)
    assert events[1]['find_match_count']==1
    diag=load('diagnose_published_tool');q=observed_query()
    monkeypatch.setattr(diag,'Registry',lambda p:object())
    monkeypatch.setattr(diag,'AssetStore',lambda p:object())
    manifest=NS(sha256='a'*64,generation=NS(generation_id='g1',physical_index_name='synthetic'))
    monkeypatch.setattr(diag,'PublicationService',lambda *a:NS(get_manifest=lambda *a:manifest))
    monkeypatch.setattr(diag,'SessionService',NS(for_verified_publication=lambda *a,**k:NS(create_session=lambda *a,**k:NS(session_id='synthetic'))))
    monkeypatch.setattr(diag,'read_backend',lambda *a,**k:nullcontext())
    def application(*a,**k):q.debug=k['debug'];return q
    monkeypatch.setattr(diag,'QueryApplication',application)
    config=dict(asset_root='synthetic',publication=dict(kb_id='c',publication_id='p1',generation_id='g1',manifest_sha256='a'*64))
    report=diag.run_snapshot(config,'synthetic',dict(mode='chain',query='guide',literal='needle',read_mode='lines',max_lines=5))
    assert report['status']=='success' and report['temporary_session_closed'] and report['model_calls']==0
    keys=set(completion_metadata(NS(payload_json='{}'),None,(0,0,0),output=tool_output_metadata('',NS(payload_json='{}',status='error',output_limited=False))))|{'phase'}
    assert [{k:e[k] for k in keys} for e in events]==[{k:e[k] for k in keys} for e in report['steps']]
    assert 'PRIVATE' not in json.dumps(events) and 'generic-id' not in json.dumps(events)
    assert result.answer is None

@pytest.mark.parametrize('case,reason',[('overview','READ_OVERVIEW'),('empty','READ_EMPTY_TEXT'),
    ('no_match','FIND_NO_MATCHES'),('limited','RESULT_OUTPUT_LIMITED'),('unsupported','UNSUPPORTED_TOOL')])
def test_agent_zero_probe_branches(case,reason,monkeypatch):
    if case=='empty':monkeypatch.setattr(MemoryRepository,'text','')
    if case=='unsupported':
        from agentic_rag.agent.evidence_ledger import EvidenceLedger
        original=EvidenceLedger.decorate
        def decorated(self,call,result,**kwargs):
            self.bindings[call.name]=object()
            return original(self,call,result,**kwargs)
        monkeypatch.setattr(EvidenceLedger,'decorate',decorated)
    if case=='limited':
        from agentic_rag.agent.dispatcher import ToolDispatcher
        dispatch=ToolDispatcher.dispatch
        monkeypatch.setattr(ToolDispatcher,'dispatch',lambda self,*a,**k:dispatch(self,*a,**k).model_copy(update={'output_limited':True}))
    calls=[('find_in_document',dict(document_id='generic-id',query='ABSENT_LITERAL'))] if case=='no_match' else [
        ('read_document',dict(document_id='generic-id',mode='overview' if case=='overview' else 'lines'))]
    result,events=run_agent(observed_query(),calls);event=events[0]
    assert event['registration_skip_reason']==reason
    assert event['evidence_registration_probes_delta']==event['receipt_count']==event['evidence_count']==0
    assert event['output_limited']==(case=='limited') and result.answer is None

def test_pipeline_hook_failure_preserves_registration(monkeypatch):
    q=observed_query();record=q.debug.record_tool
    def broken(*a,**kw):
        if kw.get('phase')=='agent_pipeline':raise OSError('PRIVATE_LOG_PATH')
        return record(*a,**kw)
    monkeypatch.setattr(q.debug,'record_tool',broken)
    result,events=run_agent(q,[CALLS[-1]])
    assert result.evidence_report['ledger']['item_count']==1 and not events

def test_sanitized_metadata_only_projection(tmp_path):
    q=observed_query()
    q.debug.record_tool('read_document','ok',phase='agent_pipeline',read_mode='PRIVATE_MODE',read_text_chars=-1,
        find_match_count=True,output_limited='PRIVATE_TOKEN',body='PRIVATE_BODY')
    bad=q.debug._trace.events[-1]
    assert bad['read_mode'] is None and 'read_text_chars' not in bad and 'output_limited' not in bad
    assert 'find_match_count' not in bad and 'PRIVATE' not in json.dumps(bad)
    q.debug.record_tool('read_document','ok',phase='agent_pipeline',read_mode='lines',read_text_chars=660,
        find_match_count=0,output_limited=False,evidence_count_delta=1,evidence_registration_probes_delta=1,receipt_count=1)
    event=q.debug._trace.events[-1];root=tmp_path/'user_synthetic'/event['run_id']/'platform';root.mkdir(parents=True)
    (root/'event_0001.json').write_text(json.dumps(event))
    report=extractor().inspect_run(tmp_path,event['diagnostic_id'],metadata_only=True)
    projected=report['runs'][0]['events'][0]
    for key in ('phase','read_mode','read_text_chars','find_match_count','output_limited','receipt_count','evidence_count_delta','evidence_registration_probes_delta'):
        assert projected[key]==event[key]
    assert 'PRIVATE' not in json.dumps(report)

def test_malformed_output_observation_and_hook_failure():
    result=NS(payload_json='NOT_JSON_PRIVATE',status='success',output_limited=False,error_code=None)
    observed=tool_output_metadata('read_document',result);before=result.__dict__.copy()
    assert observed==dict(read_mode=None,read_text_chars=0,find_match_count=0,output_limited=False)
    record_completion(NS(record_tool=lambda *a,**k:(_ for _ in ()).throw(RuntimeError('PRIVATE'))),
        'read_document',result,None,(0,0,0),output=observed)
    assert result.__dict__==before
