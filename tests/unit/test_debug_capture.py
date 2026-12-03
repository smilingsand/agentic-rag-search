"""Independent capture flags, safe local guard, native Lite diagnostics; Mock HTTP only."""
from pathlib import Path
from itertools import product
import json
import os
import base64
import subprocess
import httpx
import pytest
from pydantic import SecretStr
from agentic_rag.llm.config import LLMConfig
from agentic_rag.llm.adapters.openai_compatible import OpenAICompatibleClient
from agentic_rag.llm.chat import ChatRequest,Message
from agentic_rag.llm.errors import LLMError
from agentic_rag.llm.providers import DeepSeekAdapter
from agentic_rag.debug_run import diagnostic_run
from agentic_rag.query_debug import QueryDebug
from agentic_rag.research import PublishedResearch
from test_m6_user_presentation import FixtureQuery

KEY='synthetic-capture-key-only'


def config(root,flags=(True,True,True)):
    c=LLMConfig(enabled=True,api=dict(provider='deepseek',base_url='https://example.test',model='mock'),
        debug=dict(zip(('capture_requests','capture_responses','capture_validation_errors'),flags)))
    c.api.api_key=SecretStr(KEY);c._project_root=root
    return c


def envelope(content='ok',calls=None):
    message={'role':'assistant','content':content}
    if calls:message['tool_calls']=calls
    return dict(choices=[dict(message=message,finish_reason='tool_calls' if calls else 'stop')],
        usage=dict(prompt_tokens=10,completion_tokens=5,total_tokens=15))


@pytest.fixture
def simulated_private_runtime(monkeypatch):
    # Category tests isolate writer semantics from OS ACL tooling. Separate tests
    # below exercise the real local/ACL policy, including rejection.
    import agentic_rag.llm.local_capture as safety
    import agentic_rag.llm.debug_trace as trace
    monkeypatch.setattr(safety,'check_local_runtime',lambda root:None)
    monkeypatch.setattr(safety,'check_private',lambda paths:None)
    def private(p):p.mkdir(mode=0o700)
    monkeypatch.setattr(safety,'private_directory',private)
    monkeypatch.setattr(trace,'private_directory',private)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*a,**kw):raise AssertionError('Real HTTP is forbidden')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',denied)


@pytest.mark.parametrize('platform,flags',[(p,f) for p in (False,True) for f in product((False,True),repeat=3)])
@diagnostic_run(fresh=True)
def test_flag_matrix_and_secret_projection(tmp_path,simulated_private_runtime,platform,flags):
    c=config(tmp_path,flags)
    payload=envelope('ok');payload['choices'][0]['message']['reasoning_content']='NEVER_REASONING'
    payload['access_token']='NEVER_ACCESS_TOKEN'
    client=OpenAICompatibleClient(c,transport=httpx.MockTransport(lambda r:httpx.Response(200,json=payload)))
    try:
        result=client.complete_chat(ChatRequest(messages=[Message(role='user',content='SYNTHETIC_DOCUMENT '+KEY+' Bearer NEVER_BEARER lease_token=NEVER_LEASE')]))
        assert result.content=='ok'
        client.record_validation(client.last_debug_request_id,phase='final',status='rejected',
            error_code='LITE_EVIDENCE_UNKNOWN',protocol='semantic-lite-v1')
    finally:client.close()
    observer=QueryDebug(platform,root=tmp_path)
    observer.record_tool('agent_tool','failed',stop_reason='LITE_EVIDENCE_UNKNOWN',model_calls=1,tool_calls=0,evidence_count=0)
    capture=tmp_path/'output/debug'
    assert bool(list(capture.rglob('request_*.json')))==flags[0]
    assert bool(list(capture.rglob('response_*.json')))==flags[1]
    assert bool(list(capture.rglob('validation_*.json')))==flags[2]
    assert bool(list((tmp_path/'output/debug').rglob('event_*.json')))==platform
    text=''.join(p.read_text(encoding='utf-8') for p in capture.rglob('*.json'))
    for secret in [KEY,'NEVER_BEARER','NEVER_LEASE','NEVER_ACCESS_TOKEN','NEVER_REASONING','Authorization']:
        assert secret not in text
    assert ('SYNTHETIC_DOCUMENT' in text)==flags[0]
    if any(flags):
        manifest=json.loads(next(capture.rglob('manifest.json')).read_text(encoding='utf-8'))
        assert manifest['integrity_status']=='COMPLETE' and manifest['request_count']==1
    else:assert not list(capture.glob('user_*/run_*/llm'))


def test_remote_shell_guard_blocks_before_client_creation(tmp_path,monkeypatch):
    monkeypatch.setenv('SSH_CONNECTION','synthetic remote shell')
    created=[]
    monkeypatch.setattr(httpx,'Client',lambda **kw:created.append(kw))
    with pytest.raises(LLMError) as error:OpenAICompatibleClient(config(tmp_path))
    assert error.value.code=='DEBUG_CAPTURE_UNSAFE' and created==[]


def test_insecure_existing_capture_directory_rejected(tmp_path,monkeypatch):
    import agentic_rag.llm.local_capture as safety
    monkeypatch.setattr(safety,'check_local_runtime',lambda root:None)
    from agentic_rag.debug_run import DebugRun
    run=DebugRun()
    base=tmp_path/'output/debug'/run.user_directory/run.run_id/'llm';base.mkdir(parents=True)
    monkeypatch.setattr('agentic_rag.llm.debug_trace.current_run',lambda:run)
    with pytest.raises(LLMError) as error:
        OpenAICompatibleClient(config(tmp_path),transport=httpx.MockTransport(lambda r:httpx.Response(500)))
    assert error.value.code=='DEBUG_CAPTURE_UNSAFE'


def test_real_private_local_capture_guard(tmp_path):
    client=OpenAICompatibleClient(config(tmp_path),transport=httpx.MockTransport(lambda r:httpx.Response(200,json=envelope())))
    try:
        assert client.complete_chat(ChatRequest(messages=[Message(role='user',content='synthetic')])).content=='ok'
        assert client.debug_status['integrity_status']=='COMPLETE'
    finally:client.close()


def test_post_response_logging_failure_preserves_response(tmp_path,simulated_private_runtime,monkeypatch):
    client=OpenAICompatibleClient(config(tmp_path),transport=httpx.MockTransport(lambda r:httpx.Response(200,json=envelope())))
    original=client._debug._write
    def fail(name,value,**kw):
        if name.startswith('response_'):raise OSError('do not expose private path')
        return original(name,value,**kw)
    monkeypatch.setattr(client._debug,'_write',fail)
    try:
        assert client.complete_chat(ChatRequest(messages=[Message(role='user',content='synthetic')])).content=='ok'
        assert client.debug_status['integrity_status']=='INCOMPLETE'
    finally:client.close()


@pytest.mark.parametrize('outcome',['valid','malformed','forged','metadata','provider'])
def test_native_m6_lite_diagnostics(tmp_path,simulated_private_runtime,outcome):
    requests=[]
    def handler(request):
        body=json.loads(request.content);requests.append(body);step=len(requests)
        if outcome=='provider':return httpx.Response(500,json={'error':'synthetic'})
        if step<=3:
            name,args=[('search_documents',dict(query='needle',top_k=1)),
                ('read_document',dict(document_id='generic-id',start_line=1,stop_line=3)),
                ('find_in_document',dict(document_id='generic-id',query='needle',max_matches=1))][step-1]
            content='{"wrong_metadata":true}' if outcome=='metadata' else None
            data=envelope(content,[dict(id='tool'+str(step),type='function',function=dict(name=name,arguments=json.dumps(args)))])
        else:
            ids=list(dict.fromkeys(r['evidence_id'] for m in body['messages'] if m['role']=='tool'
                for r in json.loads(m['content']).get('evidence_receipts',[])))
            assert ids
            text='{"answers":[' if outcome=='malformed' else json.dumps({'answers':[{'text':'Synthetic answer','evidence_ids':['ev_forged'] if outcome=='forged' else ids}]})
            data=envelope(text)
        return httpx.Response(200,json=data)
    factory=lambda:DeepSeekAdapter(config(tmp_path),transport=httpx.MockTransport(handler))
    query=FixtureQuery();query.debug=QueryDebug(True,root=tmp_path)
    result=PublishedResearch(query,provider_factory=factory).answer('Explain synthetic guide')
    summaries=list((tmp_path/'output/debug').rglob('run_summary_*.json'))
    assert len(summaries)==1
    summary=json.loads(summaries[0].read_text(encoding='utf-8'))
    assert summary['model_calls']==len(requests) and summary['tool_calls']<=3
    if outcome=='valid':
        assert result['status']=='completed' and summary['evidence_count']>0
    else:
        expected={'malformed':'LITE_FORMAT_INVALID','forged':'LITE_EVIDENCE_UNKNOWN','metadata':'LITE_RESEARCH_METADATA_INVALID','provider':'LLM_HTTP_ERROR'}[outcome]
        assert result['status']=='failed' and result['stop_reason']==expected,result
        assert summary['stop_reason']==expected
        events=[json.loads(p.read_text(encoding='utf-8')) for p in (tmp_path/'output/debug').rglob('event_*.json')]
        assert any(e.get('stop_reason')==expected and e.get('model_calls')==len(requests) for e in events)
        if outcome!='provider':
            validations=[json.loads(p.read_text(encoding='utf-8')) for p in (tmp_path/'output/debug').rglob('validation_*.json')]
            assert any(v.get('error_code')==expected for v in validations),validations
            if outcome=='malformed':assert any(v.get('json_error_type')=='JSONDecodeError' for v in validations)
    assert KEY not in ''.join(p.read_text(encoding='utf-8') for p in tmp_path.rglob('*.json'))


def test_capture_path_is_gitignored():
    result=subprocess.run(['git','check-ignore','output/debug/user_example/run_example/llm/example.json'],capture_output=True,text=True,check=True)
    assert result.stdout.strip()


def windows_acl(script,path):
    env={k:v for k,v in os.environ.items()
         if k.upper() in {'SYSTEMROOT','WINDIR','PATH','TEMP','TMP'}}
    env['ARP_TEST_DIRECTORY']=str(path.absolute())
    return subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',
        base64.b64encode(("$ErrorActionPreference='Stop'\n"+script).encode('utf-16le')).decode()],
        env=env,check=True,capture_output=True,text=True,timeout=15,
        creationflags=subprocess.CREATE_NO_WINDOW).stdout.strip()


@pytest.mark.skipif(os.name!='nt',reason='Windows DACL regression')
def test_windows_capture_under_broad_parent_is_private(tmp_path):
    from agentic_rag.llm.debug_trace import private_directory
    from agentic_rag.llm.local_capture import check_private
    parent=tmp_path/'output/debug';parent.mkdir(parents=True)
    # Synthetic parent: explicit Administrators + inheritable broad Modify.
    subprocess.run(['icacls',str(parent),'/grant','*S-1-5-11:(OI)(CI)M','*S-1-5-32-544:(OI)(CI)M'],
        check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    snapshot=lambda path:windows_acl("(Get-Acl -LiteralPath $env:ARP_TEST_DIRECTORY).Sddl",path)
    original=snapshot(parent)
    runs=[]
    for _ in range(2):
        client=OpenAICompatibleClient(config(tmp_path),transport=httpx.MockTransport(lambda r:httpx.Response(200,json=envelope())))
        try:
            assert client.complete_chat(ChatRequest(messages=[Message(role='user',content='synthetic')])).content=='ok'
            assert client.debug_status['integrity_status']=='COMPLETE'
            run=client._debug.path;runs.append(run)
            check_private([client._debug.owner,run.parent,run])
        finally:client.close()
    assert runs[0]!=runs[1] and snapshot(parent)==original
    base=runs[0];before=snapshot(base)
    with pytest.raises(FileExistsError):private_directory(base)
    assert snapshot(base)==before


@pytest.mark.skipif(os.name!='nt',reason='Windows DACL rejection')
@pytest.mark.parametrize('sid',['S-1-5-11','S-1-5-32-545','S-1-5-32-544','S-1-5-21-111111111-222222222-333333333-1001'])
def test_windows_existing_broad_or_unknown_allow_is_not_rewritten(tmp_path,monkeypatch,sid):
    from agentic_rag.llm.debug_trace import private_directory
    from agentic_rag.debug_run import DebugRun
    run=DebugRun()
    monkeypatch.setattr('agentic_rag.llm.debug_trace.current_run',lambda:run)
    root=tmp_path/'output/debug';root.mkdir(parents=True)
    owner=root/run.user_directory;private_directory(owner)
    run_dir=owner/run.run_id;private_directory(run_dir)
    base=run_dir/'llm';private_directory(base)
    # SID is a synthetic/well-known principal, never a user-selected runtime input.
    setup=subprocess.run(['icacls',str(base),'/grant','*'+sid+':RX'],
        stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if setup.returncode==1332 and sid.startswith('S-1-5-21-111111111-'):
        pytest.skip('Windows refuses unresolved synthetic SID (1332); orphan-SID DACL case not exercised')
    setup.check_returncode()

    snapshot=lambda:windows_acl("(Get-Acl -LiteralPath $env:ARP_TEST_DIRECTORY).Sddl",base)
    before=snapshot();created=[]
    with pytest.raises(LLMError) as error:
        OpenAICompatibleClient(config(tmp_path),transport=httpx.MockTransport(lambda r:created.append(r)))
    assert error.value.code=='DEBUG_CAPTURE_UNSAFE' and created==[]
    assert snapshot()==before and list(base.iterdir())==[]
