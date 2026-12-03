"""Shared invocation traces and read-only extraction, synthetic/Mock HTTP only."""
from io import StringIO
from types import SimpleNamespace as NS
import importlib.util
import json
from pathlib import Path
import httpx
import pytest
from fastapi.testclient import TestClient
from agentic_rag.debug_run import current_run, run_scope
from agentic_rag.llm.chat import Message, ToolCall
from agentic_rag.llm.providers import DeepSeekAdapter
from agentic_rag.query_debug import QueryDebug
from agentic_rag.research_cli import run
from agentic_rag.web.app import create_app
from agentic_rag.web.service import WebQueryService
from test_debug_capture import config, simulated_private_runtime
from test_m6_user_presentation import Factory, FixtureQuery

@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def denied(*a,**k):raise AssertionError('Real HTTP forbidden')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',denied)

def application(root):
    query=FixtureQuery();query.debug=QueryDebug(True,root=root)
    query.debug.record_tool('open','ok');original=query.close
    def close():
        query.debug.record_tool('close','ok');return original()
    query.close=close
    return query

def model_factory(root):
    models={}
    def create():
        model=models.setdefault(current_run().run_id,Factory())()
        def response(request):
            body=json.loads(request.content)
            messages=[]
            for raw in body['messages']:
                data=dict(raw)
                if data.get('tool_calls'):
                    data['tool_calls']=[ToolCall(id=c['id'],name=c['function']['name'],arguments=c['function']['arguments']) for c in data['tool_calls']]
                messages.append(Message.model_validate(data))
            typed=NS(messages=messages,
                tools=[NS(name=t['function']['name']) for t in body.get('tools',[])],tool_choice=body.get('tool_choice'),
                max_output_tokens=body.get('max_tokens'),timeout_seconds=30)
            reply=model.complete(typed)
            calls=[dict(id=c.id,type='function',function=dict(name=c.name,arguments=c.arguments if isinstance(c.arguments,str) else json.dumps(c.arguments))) for c in reply.tool_calls]
            message=dict(role='assistant',content=reply.content)
            if calls:message['tool_calls']=calls
            return httpx.Response(200,json=dict(choices=[dict(message=message,finish_reason=reply.finish_reason)],usage=reply.usage.model_dump()))
        return DeepSeekAdapter(config(root),transport=httpx.MockTransport(response))
    return create

def assert_runs(root,count):
    folders=list((root/'output/debug').glob('user_*/run_*'));assert len(folders)==count
    identities=set()
    for folder in folders:
        assert {p.name for p in folder.iterdir()}=={'platform','llm'}
        manifest=json.loads((folder/'llm/manifest.json').read_text(encoding='utf-8'))
        assert manifest['run_id']==folder.name and manifest['request_count']==5
        ids={json.loads(p.read_text(encoding='utf-8'))['diagnostic_id'] for p in (folder/'platform').glob('event_*.json')}
        assert ids=={manifest['diagnostic_id']}
        summary=json.loads(next((folder/'llm').glob('run_summary_*.json')).read_text(encoding='utf-8'))
        assert summary['agent_run_id']==manifest['diagnostic_id']
        assert len(list((folder/'llm').glob('request_*.json')))==5
        assert len(list((folder/'llm').glob('response_*.json')))==5
        assert len(list((folder/'platform').glob('event_*.json')))>=3
        identities.update(ids)
    assert len(identities)==count and current_run() is None
    return folders

def test_cli_research_and_presentation_share_run(tmp_path,simulated_private_runtime):
    factory=model_factory(tmp_path)
    for _ in range(2):
        output=StringIO()
        assert run('synthetic','Explain guide',provider_factory=factory,
            application_factory=lambda *a,**k:application(tmp_path),answer_mode='user',output='json',stdout=output)==0,output.getvalue()
    assert_runs(tmp_path,2)

def test_web_two_asks_share_within_invocation_only(tmp_path,simulated_private_runtime):
    service=WebQueryService({'c':dict(name='Synthetic',query_config='unused')},
        application_factory=lambda *a,**k:application(tmp_path),research_provider_factory=model_factory(tmp_path))
    with TestClient(create_app(service),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        for _ in range(2):
            result=client.post('/api/query/ask',json={'kb_id':'c','question':'Explain guide'})
            assert result.status_code==200 and result.json()['data']['status']=='completed',result.text
    assert_runs(tmp_path,2)

def extractor():
    spec=importlib.util.spec_from_file_location('diagnose_agent_run',Path(__file__).resolve().parents[2]/'scripts/diagnose_agent_run.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module

def test_extractor_new_layout_and_secret_projection(tmp_path,simulated_private_runtime):
    output=StringIO()
    assert run('synthetic','Explain guide',provider_factory=model_factory(tmp_path),
        application_factory=lambda *a,**k:application(tmp_path),answer_mode='user',stdout=output)==0
    folder=next((tmp_path/'output/debug').glob('user_*/run_*'))
    manifest=json.loads((folder/'llm/manifest.json').read_text(encoding='utf-8'))
    report=extractor().inspect_run(tmp_path/'output/debug',manifest['diagnostic_id'])
    assert report['matched'] and len(report['runs'])==1
    assert len(report['runs'][0]['calls'])==5
    assert report['runs'][0]['calls'][0]['response']['usage']['total_tokens']==15
    for secret in ['Explain guide','needle','Readable user answer','synthetic-capture-key-only','opaque-asset']:
        assert secret not in json.dumps(report)

def test_extractor_legacy_ids_and_unrelated_timestamps(tmp_path):
    diag='a52-'+'1'*32;run_id='run_20261111T010000_'+'2'*32
    legacy=tmp_path/'llm/capture/user_synthetic'/run_id;legacy.mkdir(parents=True)
    def write(name,value):(legacy/name).write_text(json.dumps(value),encoding='utf-8')
    write('run_summary_'+diag+'.json',dict(agent_run_id=diag,run_id=run_id,stop_reason='TOKEN_LIMIT',model_calls=3))
    write('response_000001.json',dict(http_status=200,elapsed_seconds=20,body=dict(
        usage=dict(prompt_tokens=5000,completion_tokens=50,total_tokens=5050),choices=[dict(finish_reason='tool_calls',
        message=dict(content='PRIVATE_RAW',tool_calls=[dict(function=dict(name='search_documents',arguments='PRIVATE_KEY'))]))])))
    write('validation_000001.json',dict(phase='research',status='REJECTED',error_code='LITE_FORMAT_INVALID'))
    other=tmp_path/'user_other'/('run_20261111T010000_'+'3'*32)/'llm';other.mkdir(parents=True)
    (other/'manifest.json').write_text(json.dumps(dict(diagnostic_id='a52-'+'4'*32)),encoding='utf-8')
    report=extractor().inspect_run(tmp_path,diag)
    assert report['matched'] and len(report['runs'])==1
    call=report['runs'][0]['calls'][0]['response']
    assert call['usage']['prompt_tokens']==5000 and call['tool_actions']=={'search_documents':1}
    assert 'PRIVATE' not in json.dumps(report)
    assert not extractor().inspect_run(tmp_path,'a52-'+'5'*32)['matched']

def test_extractor_access_denied_is_reported(tmp_path,monkeypatch):
    module=extractor()
    def denied(root,onerror):onerror(PermissionError('PRIVATE_PATH_SECRET'));return iter(())
    monkeypatch.setattr(module.os,'walk',denied)
    report=module.inspect_run(tmp_path,'a52-'+'1'*32)
    assert not report['matched'] and report['access_denied']==1 and 'PRIVATE' not in json.dumps(report)

def test_context_is_reset_after_failure_and_nested_runs():
    with pytest.raises(ValueError):
        with run_scope() as outer:
            with run_scope() as inner:assert inner.run_id!=outer.run_id
            assert current_run() is outer
            raise ValueError('synthetic')
    assert current_run() is None

def test_extractor_private_error_values_and_bad_json_are_bounded(tmp_path):
    diag='a52-'+'6'*32;rid='run_20261111T010000_'+'7'*32
    folder=tmp_path/'user_synthetic'/rid/'llm';folder.mkdir(parents=True)
    (folder/'manifest.json').write_text(json.dumps(dict(diagnostic_id=diag,run_id=rid,integrity_status='COMPLETE')),encoding='utf-8')
    (folder/'diagnostics_000001.json').write_text(json.dumps(dict(sequence=1,error_code='LLM_PRIVATE_KEY',parser_status='PRIVATE_BODY',schema_error_count=1)),encoding='utf-8')
    (folder/'response_000001.json').write_text('{invalid PRIVATE_DOCUMENT',encoding='utf-8')
    report=extractor().inspect_run(tmp_path,diag)
    assert report['matched'] and report['invalid_json']==1
    assert report['runs'][0]['provider_diagnostics'][0]['error_code']=='OTHER_ERROR'
    assert 'PRIVATE' not in json.dumps(report)

def test_extractor_legacy_platform_event_correlates_capture_id(tmp_path):
    diag='a52-'+'8'*32;rid='run_20261111T010000_'+'9'*32
    event=tmp_path/'llm/query/user_synthetic'/('run_20261111T010000_'+'a'*32)
    event.mkdir(parents=True)
    (event/'event_0001.json').write_text(json.dumps(dict(diagnostic_id=diag,capture_id=rid,action='agent_tool',stop_reason='TOKEN_LIMIT')),encoding='utf-8')
    llm=tmp_path/'llm/capture/user_synthetic'/rid;llm.mkdir(parents=True)
    (llm/'response_000001.json').write_text(json.dumps(dict(http_status=200,body=dict(usage=dict(prompt_tokens=5000,completion_tokens=50,total_tokens=5050)))),encoding='utf-8')
    report=extractor().inspect_run(tmp_path,diag)
    assert report['matched'] and len(report['runs'])==2
    assert sum(len(r['calls']) for r in report['runs'])==1
