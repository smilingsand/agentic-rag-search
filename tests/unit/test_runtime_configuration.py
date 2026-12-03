"""Configuration smoke: no real KB Session, service probe or model request."""
from pathlib import Path
from io import StringIO
import json
import os
import httpx
import pytest
from agentic_rag.config import runtime_environment, runtime_value, load_settings
from agentic_rag.llm.config import load_llm_config
from agentic_rag.llm.errors import LLMError
from agentic_rag.query_debug import debug_enabled
from agentic_rag.research import remote_provider_factory, ResearchDisabled

ROOT=Path(__file__).resolve().parents[2]

@pytest.fixture
def local(tmp_path,monkeypatch):
    monkeypatch.setattr('agentic_rag.config.configuration_root',lambda:tmp_path)
    for name in ('RAG_AGENT_ENABLE_REMOTE','DEBUG','RAG_KB_CATALOG','LLM_API_KEY'):
        monkeypatch.delenv(name,raising=False)
    def forbidden(*a,**kw):raise AssertionError('No real network or query Session')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',forbidden)
    monkeypatch.setattr('agentic_rag.query_cli.open_application',forbidden)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',forbidden)
    (tmp_path/'configs').mkdir()
    (tmp_path/'configs/llm.config.toml').write_bytes((ROOT/'configs/llm.config.example.toml').read_bytes())
    return tmp_path

def test_dotenv_process_precedence_no_mutation_or_interpolation(local,monkeypatch):
    (local/'.env').write_text('DEBUG=On\nLLM_API_KEY=synthetic-only\nLITERAL=${LLM_API_KEY}\n')
    before=dict(os.environ)
    assert runtime_value('DEBUG')=='On' and debug_enabled()
    assert runtime_environment()['LITERAL']=='${LLM_API_KEY}'
    assert dict(os.environ)==before
    monkeypatch.setenv('DEBUG','False')
    monkeypatch.setenv('LLM_API_KEY','')
    assert not debug_enabled() and runtime_environment()['LLM_API_KEY']==''
    assert load_llm_config().api.api_key.get_secret_value()==''

@pytest.mark.parametrize('flag',['True','On','False','Off'])
def test_debug_dotenv_spellings(local,flag):
    (local/'.env').write_text('DEBUG='+flag+'\n')
    assert debug_enabled() is (flag in ('True','On'))

def test_missing_dotenv_safe_defaults(local):
    assert not debug_enabled()
    with pytest.raises(ResearchDisabled):remote_provider_factory()
    assert load_settings().project_root==local
    assert load_llm_config().enabled is False

@pytest.mark.parametrize('enabled,key,expected',[(False,'','AGENT_DISABLED'),(False,'synthetic','AGENT_DISABLED'),(True,'','KEY_MISSING'),(True,'synthetic','READY')])
def test_single_activation_gate_and_key(local,monkeypatch,enabled,key,expected):
    (local/'.env').write_text('LLM_API_KEY='+key+'\n')
    p=local/'configs/llm.config.toml'
    p.write_text(p.read_text().replace('enabled = false','enabled = '+str(enabled).lower(),1))
    if expected=='AGENT_DISABLED':
        with pytest.raises(ResearchDisabled):remote_provider_factory()
    elif expected=='KEY_MISSING':
        with pytest.raises(LLMError) as error:remote_provider_factory()
        assert error.value.code=='KEY_MISSING'
    else:
        captured=[]
        monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',lambda config:(captured.append(config),SimpleProvider())[1])
        provider=remote_provider_factory()()
        assert captured and captured[0].api.api_key.get_secret_value()=='synthetic'
        assert captured[0].debug.requested is False


class SimpleProvider:
    def close(self):pass

def test_cli_ask_reads_disabled_dotenv_without_session(local):
    from agentic_rag.research_cli import run
    (local/'.env').write_text('')
    output=StringIO()
    assert run('configs/query-c-stage.json','Explain',stdout=output)==1
    assert json.loads(output.getvalue())['failure_code']=='AGENT_DISABLED'

def test_web_uses_dotenv_catalog_and_disabled_ask_is_inert(local, monkeypatch):
    from fastapi.testclient import TestClient
    from agentic_rag.web.app import create_app
    monkeypatch.setattr('agentic_rag.kb_catalog.PROJECT_ROOT', local)
    monkeypatch.setattr('agentic_rag.storage_paths.PROJECT_ROOT', local)
    monkeypatch.setattr('agentic_rag.storage_paths.DEFAULT_ROOT', local / 'kb')
    monkeypatch.setattr('agentic_rag.production_default.DEFAULT_ROOT', local / 'kb')
    monkeypatch.setenv('OPENSEARCH_EXPECTED_CLUSTER_UUID', 'synthetic-cluster')
    catalog=local/'configs/catalog.json'
    catalog.write_text(json.dumps({'knowledge_bases':[dict(kb_id='synthetic',name='Only synthetic',query_config='not-opened')]}))
    (local/'.env').write_text('RAG_KB_CATALOG='+catalog.as_posix()+'\n')
    with TestClient(create_app(),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        assert client.get('/api/health').json()['configured'] is True
        assert client.get('/api/knowledge-bases').json()['knowledge_bases'][0]['kb_id']=='synthetic'
        response=client.post('/api/query/ask',json={'kb_id':'synthetic','question':'Explain'})
        assert response.status_code==403 and response.json()['failure_code']=='AGENT_DISABLED'

def test_m6_rejects_inline_toml_key_without_echo(local):
    (local/'.env').write_text('LLM_API_KEY=synthetic-env-only\n')
    path=local/'configs/llm.config.toml'
    text=path.read_text().replace('enabled = false','enabled = true',1)
    text=text.replace('[api]','[api]\napi_key = "synthetic-inline-private"')
    path.write_text(text)
    with pytest.raises(LLMError) as error:remote_provider_factory()
    assert error.value.code=='CONFIG_INVALID'
    assert 'synthetic-inline-private' not in str(error.value)


@pytest.mark.parametrize('section',['debug','cli'])
def test_removed_sections_rejected(local,section):
    p=local/'configs/llm.config.toml'
    p.write_text(p.read_text()+'\n['+section+']\nenabled = false\n')
    with pytest.raises(LLMError) as error:load_llm_config()
    assert error.value.code=='CONFIG_INVALID'


def test_removed_env_switch_has_no_effect(local,monkeypatch):
    monkeypatch.setenv('RAG_AGENT_ENABLE_REMOTE','True')
    with pytest.raises(ResearchDisabled):remote_provider_factory()


def test_raw_capture_cannot_be_enabled_by_client_config(local,monkeypatch):
    p=local/'configs/llm.config.toml';p.write_text(p.read_text().replace('enabled = false','enabled = true',1))
    (local/'.env').write_text('LLM_API_KEY=synthetic-only\n')
    from agentic_rag.llm.adapters.openai_compatible import OpenAICompatibleClient
    client=OpenAICompatibleClient(load_llm_config(),transport=httpx.MockTransport(lambda r:httpx.Response(500)))
    try:assert client.debug_status=={'enabled':False}
    finally:client.close()


def test_agent_profile_is_effective_budget_owner(local):
    from test_m6_user_presentation import FixtureQuery,Factory
    from agentic_rag.research import PublishedResearch
    path=local/'configs/agent.yaml'
    path.write_bytes((ROOT/'configs/agent.yaml').read_bytes())
    import yaml
    profile = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
    profile['agent']['max_tool_calls'] = 0
    profile['agent']['budget_packages']['enabled'] = False
    path.write_text(yaml.safe_dump(profile), encoding='utf-8')
    factory=Factory()
    result=PublishedResearch(FixtureQuery(),provider_factory=factory).answer('Explain')
    assert result['status']=='failed' and result['stop_reason']=='TOOL_CALL_LIMIT'
    assert result['usage']['research']['llm_attempts']==1 and factory.calls==1


def test_legacy_service_env_does_not_break_current_model_loading(local,monkeypatch):
    monkeypatch.setenv('OPENSEARCH_URL','obsolete-not-a-url')
    assert load_llm_config().enabled is False
    with pytest.raises(ResearchDisabled):remote_provider_factory()


def test_request_timeout_is_capped_and_raw_debug_absent(local):
    from agentic_rag.llm.adapters.openai_compatible import OpenAICompatibleClient
    from agentic_rag.llm.chat import ChatRequest,Message
    p=local/'configs/llm.config.toml';p.write_text(p.read_text().replace('enabled = false','enabled = true',1))
    (local/'.env').write_text('LLM_API_KEY=synthetic-only\nDEBUG=True\n')
    config=load_llm_config();config.api.timeout_seconds=5
    seen=[]
    def handler(request):
        seen.append(request.extensions['timeout']['read'])
        return httpx.Response(500,json={'error':'synthetic-only'})
    client=OpenAICompatibleClient(config,transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(LLMError):client.complete_chat(ChatRequest(messages=[Message(role='user',content='synthetic')],timeout_seconds=30))
    finally:client.close()
    assert seen==[5] and not (local/'output').exists()


@pytest.mark.parametrize('retired',['trace_enabled','live_execution_enabled'])
def test_profile_rejects_retired_activation_and_raw_trace_switches(local,retired):
    from agentic_rag.agent.models import load_agent_settings
    path=local/'configs/agent.yaml'
    path.write_text('version: a5.2-v1\nagent:\n  '+retired+': true\n')
    with pytest.raises(ValueError,match='AGENT_CONFIG_INVALID'):load_agent_settings()
