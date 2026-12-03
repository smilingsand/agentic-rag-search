"""A5.1 offline contract, shared-path, schema and credential regression tests."""
import json
import subprocess
import sys

import httpx
from jsonschema import Draft202012Validator
import pytest

from agentic_rag.llm import factory
from agentic_rag.llm.base import LLMRequest
from agentic_rag.llm.chat import ChatRequest, ChatResponse, FunctionTool, Message
from agentic_rag.llm.config import APIConfig, load_llm_config, resolve_api_key
from agentic_rag.llm.errors import LLMError
from agentic_rag.llm.providers import DeepSeekAdapter, MockProvider
from agentic_rag.llm.tool_schemas import a4_function_tools

pytestmark = pytest.mark.usefixtures('offline_http')


def tool():
    return FunctionTool(name='marker', description='Harmless test schema', parameters={
        'type': 'object', 'properties': {'value': {'type': 'string'}},
        'required': ['value'], 'additionalProperties': False})


def req(**kwargs):
    return ChatRequest(messages=[Message(role='user', content='Fixed test')], **kwargs)


def payload(content='OK', calls=None, reason='stop', **kwargs):
    message = dict(content=content)
    if calls is not None:
        message['tool_calls'] = calls
    return dict(id='request-1', model='server-model', choices=[dict(message=message, finish_reason=reason)], **kwargs)


def call(arguments='{"value":"OK"}', name='marker', id='call-1'):
    return dict(id=id, type='function', function=dict(name=name, arguments=arguments))


def provider(ws, data, **kwargs):
    return DeepSeekAdapter(ws.config, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=data)), **kwargs)


@pytest.mark.parametrize('direct,name,env,expected', [
    ('toml-secret','DEEPSEEK_API_KEY',{'DEEPSEEK_API_KEY':'env-secret'},'toml-secret'),
    ('','DEEPSEEK_API_KEY',{'DEEPSEEK_API_KEY':'env-secret'},'env-secret'),
    ('','OPENAI_API_KEY',{'OPENAI_API_KEY':'env-secret'},'env-secret'),
    ('',None,{'LLM_API_KEY':'env-secret'},'env-secret'),
    ('','',{'LLM_API_KEY':'env-secret'},'env-secret'),
    ('','  ',{'LLM_API_KEY':'env-secret'},'env-secret'),
    ('','DEEPSEEK_API_KEY',{'LLM_API_KEY':'other-secret'},''),
    ('',None,{},''),
    ('  direct  ',' KEY ',{'KEY':'env-secret'},'direct'),
])
def test_key_matrix(direct, name, env, expected):
    values = dict(provider='test', base_url='https://example.test', model='test', api_key=direct)
    if name is not None:
        values['api_key_env'] = name
    assert resolve_api_key(APIConfig(**values), env) == expected


@pytest.mark.parametrize('field,value', [('api_key',3), ('api_key',False), ('api_key_env',3),
    ('api_key_env','BAD-NAME'), ('api_key_env','BAD=NAME'), ('api_key_env',None)])
def test_invalid_key_config_no_fallback(automation_workspace, field, value):
    ws = automation_workspace
    text = ws.config_path.read_text()
    import re
    text = re.sub(r'(?m)^'+field+r'\s*=.*$', field+' = '+json.dumps(value), text)
    ws.config_path.write_text(text)
    with pytest.raises(LLMError) as exc:
        load_llm_config()
    assert exc.value.code == 'CONFIG_INVALID'


def test_disabled_config_without_key_loads_offline(automation_workspace):
    ws = automation_workspace
    text = ws.config_path.read_text().replace(ws.config.api.api_key.get_secret_value(),'').replace('enabled = true','enabled = false')
    ws.config_path.write_text(text)
    config = load_llm_config()
    with pytest.raises(LLMError) as exc: DeepSeekAdapter(config)
    assert exc.value.code == 'DISABLED'
    config.enabled = True
    with pytest.raises(LLMError) as exc: DeepSeekAdapter(config)
    assert exc.value.code == 'KEY_MISSING' and exc.value.category == 'Auth'


@pytest.mark.parametrize('field,value', [('timeout_seconds',0),('timeout_seconds',601),
    ('max_retries',-1),('max_retries',6),('max_retries',True),
    ('max_tokens_parameter','arbitrary'),('model','')])
def test_invalid_connection_options(automation_workspace, field, value):
    values = automation_workspace.config.api.model_dump()
    values[field] = value
    from pydantic import ValidationError
    with pytest.raises(ValidationError): APIConfig(**values)


@pytest.mark.parametrize('options', [{'base_url':'https://other.test'}, {'max_output_tokens':0},
    {'max_output_tokens':True}, {'temperature':float('nan')}, {'timeout_seconds':0},
    {'tool_choice':'required'}, {'tools':[tool(),tool()]}])
def test_controlled_request_options(options):
    from pydantic import ValidationError
    with pytest.raises(ValidationError): req(**options)


def test_shared_factory_and_transport_a2_a5(automation_workspace, monkeypatch):
    ws = automation_workspace
    records, created = [], []
    real = factory.create_llm_client
    def build(config, **kwargs):
        created.append(config)
        return real(config, **kwargs)
    monkeypatch.setattr(factory, 'create_llm_client', build)
    transport = httpx.MockTransport(lambda r: (records.append(r) or httpx.Response(200, json=payload())))
    a2 = factory.create_llm_client(ws.config, transport=transport)
    a5 = DeepSeekAdapter(ws.config, transport=transport)
    try:
        a2.complete(LLMRequest(system_prompt='sys', user_prompt='test', model='test-model', timeout_seconds=5,
            temperature=0.3, max_output_tokens=123, response_format='json_object'))
        a5.complete(req(max_output_tokens=64))
    finally:
        a2.close(); a5.close()
    assert created == [ws.config, ws.config]
    assert type(a2) is type(a5.client)
    assert len(records) == 2
    assert records[0].headers['Authorization'] == records[1].headers['Authorization']
    bodies = [json.loads(r.content) for r in records]
    assert bodies[0]['response_format'] == {'type':'json_object'}
    assert bodies[0]['temperature'] == 0.3 and bodies[0]['max_tokens'] == 123
    assert bodies[1]['max_tokens'] == 64 and 'response_format' not in bodies[1]


def test_actual_a2_pipeline_shared_transport(automation_workspace, model_payload, monkeypatch):
    from agentic_rag.classification.pipeline import run_pipeline
    ws = automation_workspace
    seen, factories = [], []
    original = factory.create_llm_client
    def handle(r):
        seen.append(json.loads(r.content))
        text = json.dumps(model_payload) if len(seen) == 1 else 'OK'
        return httpx.Response(200,json=payload(text))
    transport = httpx.MockTransport(handle)
    def build(config, **kwargs):
        factories.append(config)
        return original(config, transport=transport, **kwargs)
    monkeypatch.setattr(factory,'create_llm_client',build)
    result = run_pipeline(ws.settings,document_id=ws.sources[0]['document_id'],mode='execute',
                          config=ws.config,client_factory=build)
    assert result['documents'][0]['status'] == 'SUCCESS'
    p = DeepSeekAdapter(ws.config)
    try: assert p.complete(req()).content == 'OK'
    finally: p.close()
    assert len(factories) == len(seen) == 2
    assert seen[0]['max_tokens'] == ws.config.classification.max_output_tokens


def test_deepseek_wire_options_and_tool_messages(automation_workspace):
    ws = automation_workspace
    ws.config.api.provider = 'deepseek'
    ws.config.api.timeout_seconds = 120
    seen = []
    p = DeepSeekAdapter(ws.config, transport=httpx.MockTransport(lambda r: (seen.append(r) or httpx.Response(200,json=payload()))))
    from agentic_rag.llm.chat import ToolCall
    request = ChatRequest(messages=[Message(role='system', content='sys'), Message(role='user',content='user'),
        Message(role='assistant', tool_calls=[ToolCall(id='c1',name='marker',arguments='{}')]),
        Message(role='tool',content='OK',tool_call_id='c1')], tools=[tool()],tool_choice='required',temperature=0,max_output_tokens=64)
    try:
        p.complete(request)
    finally:
        p.close()
    body = json.loads(seen[0].content)
    assert body['thinking'] == {'type':'disabled'}
    assert body['model'] == 'test-model'
    assert body['messages'][3]['tool_call_id'] == 'c1'
    assert body['messages'][2]['tool_calls'][0]['id'] == 'c1'
    assert body['tools'] == [tool().wire()] and body['tool_choice'] == 'required'
    assert seen[0].extensions['timeout']['read'] == 120


@pytest.mark.parametrize('count', [1,2,4])
def test_tool_calls_empty_text_multiple_ids(automation_workspace, count):
    p = provider(automation_workspace,payload(None,[call(id=f'c{i}') for i in range(count)],'tool_calls'))
    try:
        result = p.complete(req(tools=[tool()]))
    finally:
        p.close()
    assert len(result.tool_calls) == count and result.content is None
    assert result.usage is None
    assert [c.id for c in result.tool_calls] == [f'c{i}' for i in range(count)]
    assert all(c.parsed_arguments == {'value':'OK'} for c in result.tool_calls)
    assert ChatResponse.model_validate_json(result.model_dump_json()) == result


@pytest.mark.parametrize('arguments,name,error', [
    ('broken','marker','INVALID_JSON'), ('[]','marker','NOT_OBJECT'),
    ('{"value":"OK","url":"file:///private"}','marker','SCHEMA_INVALID'),
    ('{"value":"OK"}','unknown','UNKNOWN_TOOL'),
    ('{"value":NaN}','marker','INVALID_JSON'),
    ('{"value":"a","value":"b"}','marker','INVALID_JSON'),
])
def test_untrusted_arguments(automation_workspace, arguments, name, error):
    p = provider(automation_workspace,payload(None,[call(arguments,name)],'tool_calls'))
    try:
        c = p.complete(req(tools=[tool()])).tool_calls[0]
    finally:
        p.close()
    assert c.arguments == arguments and c.arguments_error == error and c.parsed_arguments is None


@pytest.mark.parametrize('reason', ['stop','length','content_filter','aborted','insufficient_system_resource'])
def test_finish_usage_and_metadata(automation_workspace, reason):
    p = provider(automation_workspace,payload(reason=reason,usage=dict(prompt_tokens=10,completion_tokens=2,
        total_tokens=12,prompt_cache_hit_tokens=7,prompt_cache_miss_tokens=3)))
    try:
        result = p.complete(req())
    finally:
        p.close()
    assert result.finish_reason == reason and result.usage.prompt_cache_hit_tokens == 7
    assert result.request_id == 'request-1' and result.response_model == 'server-model'
    assert result.model == 'test-model' and result.elapsed_seconds >= 0 and result.estimated_cost_usd is None


@pytest.mark.parametrize('data', [{}, {'choices':[]}, {'choices':'wrong'}, payload(content=3),
    payload(reason='unknown'), payload(None,[],'tool_calls'), payload(None,[call(),call()],'tool_calls'),
    payload(usage={'total_tokens':-1}), payload(None), payload(None,[call(arguments=42)],'tool_calls')])
def test_malformed_response(automation_workspace, data):
    p = provider(automation_workspace,data)
    try:
        with pytest.raises(LLMError) as exc:
            p.complete(req(tools=[tool()]))
        assert exc.value.code == 'RESPONSE_INVALID'
    finally:
        p.close()


@pytest.mark.parametrize('status,category,attempts', [(401,'Auth',1),(403,'Auth',1),
    (429,'RateLimit',3),(500,'Server',3),(503,'Server',3),(413,'ContextTokenLimits',1),(400,'Request',1)])
def test_error_mapping_and_retries(automation_workspace, status, category, attempts):
    seen, waits = [], []
    p = DeepSeekAdapter(automation_workspace.config,sleep=waits.append,transport=httpx.MockTransport(
        lambda r: (seen.append(r) or httpx.Response(status,text='PRIVATE_REMOTE_ERROR'))))
    try:
        with pytest.raises(LLMError) as exc:
            p.complete(req())
        assert exc.value.category == category and len(seen) == attempts
        assert len(waits) == attempts-1
        assert 'PRIVATE' not in json.dumps(exc.value.to_dict())
    finally:
        p.close()


def test_chat_timeout_bounded(automation_workspace):
    waits = []
    def fail(r): raise httpx.ReadTimeout('PRIVATE_DETAIL',request=r)
    p = DeepSeekAdapter(automation_workspace.config,transport=httpx.MockTransport(fail),sleep=waits.append)
    try:
        with pytest.raises(LLMError) as exc: p.complete(req(timeout_seconds=1))
        assert exc.value.category == 'Timeout' and exc.value.retries == 2 and waits == [0.25,0.5]
    finally:
        p.close()


@pytest.mark.parametrize('where', ['content','arguments','id','reasoning'])
def test_response_secrets_never_escape(automation_workspace, where):
    secret = automation_workspace.config.api.api_key.get_secret_value()
    data = payload()
    if where == 'content': data['choices'][0]['message']['content'] = secret
    if where == 'id': data['id'] = secret
    if where == 'reasoning': data['choices'][0]['message']['reasoning_content'] = secret
    if where == 'arguments': data = payload(None,[call(json.dumps({'value':secret}))],'tool_calls')
    p = provider(automation_workspace,data)
    try:
        with pytest.raises(LLMError) as exc: p.complete(req(tools=[tool()]))
        assert exc.value.code == 'SENSITIVE_RESPONSE' and secret not in json.dumps(exc.value.to_dict())
    finally:
        p.close()


def test_a4_schema_exact_models():
    from agentic_rag.retrieval.providers import SearchRequest
    from agentic_rag.tools.document_models import ReadRequest,FindRequest
    from agentic_rag.tools.link_models import FollowLinksRequest
    tools = a4_function_tools()
    assert len(tools) == 4
    for t, model in zip(tools,[SearchRequest,ReadRequest,FindRequest,FollowLinksRequest]):
        assert t.parameters == model.model_json_schema()
        Draft202012Validator.check_schema(t.parameters)
        assert not {'base_url','path','dsl','api_key'} & t.parameters['properties'].keys()


def test_mock_no_key_and_import_no_connections():
    code = '''
import socket,httpx
def fail(*a,**kw): raise AssertionError('Network forbidden')
socket.socket.connect=fail
httpx.Client.__init__=fail
import agentic_rag.llm.providers
import agentic_rag.llm.tool_schemas
import sys
assert 'agentic_rag.repository' not in sys.modules
'''
    subprocess.run([sys.executable,'-c',code],capture_output=True,text=True,check=True)
    response = ChatResponse(content='OK',finish_reason='stop',provider='mock',model='mock',elapsed_seconds=0)
    mock = MockProvider([response])
    assert mock.complete(req()) == response
    mock.close()


def test_offline_smoke_subprocess():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    for mode in ['chat','tool-protocol']:
        run = subprocess.run([sys.executable,str(root/'scripts/llm_smoke.py'),'--mode',mode,'--json'],
                             cwd=root,capture_output=True,text=True,check=True)
        data = json.loads(run.stdout)
        assert data['status'] == 'PASSED' and data['live'] is False and data['tools_executed'] == 0
