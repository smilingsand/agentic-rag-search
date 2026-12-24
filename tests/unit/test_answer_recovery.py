"""Verified answers survive recoverable hiccups; unsafe failures still reject."""
import json

import httpx
import pytest
from pydantic import SecretStr

from agentic_rag.agent.assembly import published_dispatcher
from agentic_rag.agent.models import AgentSettings, EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.llm.adapters.openai_compatible import OpenAICompatibleClient
from agentic_rag.llm.chat import ChatRequest, Message
from agentic_rag.llm.config import LLMConfig
from agentic_rag.llm.errors import LLMError
from agentic_rag.research import PublishedResearch, web_answer
from test_m6_a_research import Planner, world  # noqa: F401 (fixture)
from tests.support.agent import mock_call, mock_response


def client(provider, handler, base_url='https://example.test/v1'):
    config = LLMConfig.model_validate(dict(enabled=True, api=dict(
        provider=provider, base_url=base_url, model='m')))
    config.api.api_key = SecretStr('synthetic-secret-not-a-real-key')
    return OpenAICompatibleClient(config, transport=httpx.MockTransport(handler))


REQUEST = ChatRequest(messages=[Message(role='user', content='hi')], tool_choice='none', response_format='json_object')
OK = dict(id='r', model='m', choices=[dict(finish_reason='stop', message=dict(content='{}'))])


@pytest.mark.parametrize('provider', ['qwen', 'ollama', 'OpenAI', 'my/gateway'])
def test_provider_is_only_a_label(provider):
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=OK)
    assert client(provider, handler).complete_chat(REQUEST).content == '{}'
    assert bodies[0]['response_format'] == {'type': 'json_object'} and 'thinking' not in bodies[0]


@pytest.mark.parametrize('label,base_url', [('DeepSeek', 'https://example.test/v1'), ('my label', 'https://api.deepseek.com')])
def test_deepseek_keeps_its_wire_option(label, base_url):
    bodies = []
    def handler(request):
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=OK)
    client(label, handler, base_url).complete_chat(REQUEST)
    assert bodies[0]['thinking'] == {'type': 'disabled'}


@pytest.mark.parametrize('failure,expected', [
    (httpx.Response(429, headers={'retry-after': '7'}), (True, 7.0)),
    (httpx.Response(503, headers={'retry-after': 'Wed, 21 Oct 2026 07:28:00 GMT'}), (True, None)),
    (httpx.Response(502), (True, None)), (httpx.Response(500), (False, None)), (httpx.Response(401), (False, None)),
    (httpx.ConnectError('x'), (True, None)), (httpx.ReadError('x'), (False, None)),
    (httpx.ConnectTimeout('x'), (False, None)), (httpx.ReadTimeout('x'), (False, None))])
def test_only_refusals_without_a_completion_are_retryable(failure, expected):
    def handler(request):
        if isinstance(failure, Exception):
            raise failure
        return failure
    with pytest.raises(LLMError) as error:
        client('any', handler).complete_chat(REQUEST)
    assert (error.value.refused_before_completion, error.value.retry_after) == expected


class Flaky(Planner):
    """Fail the numbered provider calls, otherwise plan normally."""
    def __init__(self, failures):
        super().__init__()
        self.failures, self.calls = failures, 0

    def complete(self, request):
        self.calls += 1
        if self.calls in self.failures:
            raise self.failures[self.calls]
        return super().complete(request)


def run(world, model, sleeps, **limits):
    settings = AgentSettings(**dict(dict(max_llm_rounds=6, max_llm_attempts=8, max_tool_calls=8,
                                         evidence=EvidenceSettings(enabled=True)), **limits))
    return DocumentAgent(model, published_dispatcher(world.c1.app), settings, sleep=sleeps.append,
                         research_protocol='semantic-lite-v1').run('What does the guide contain?')


def busy(status=429, **kwargs):
    return LLMError('HTTP_ERROR', http_status=status, **kwargs)


def test_rate_limit_is_retried_once_and_counted(world):
    sleeps, model = [], Flaky({2: busy(retry_after=5)})
    result = run(world, model, sleeps)
    assert result.status == 'completed' and result.answer
    assert sleeps == [5] and result.llm_attempts == model.calls == 5 and result.usage_complete is run(world, Planner(), []).usage_complete


@pytest.mark.parametrize('failures,limits,calls', [
    ({2: busy(), 3: busy()}, {}, 3),                    # a second refusal of the same request ends the run
    ({2: LLMError('TIMEOUT')}, {}, 2),                   # may already be billed
    ({2: busy(500)}, {}, 2),
    ({2: busy(retry_after=600)}, {}, 2),                 # not worth waiting for
    ({2: busy()}, dict(max_llm_attempts=2, max_llm_rounds=2), 2)])  # never beyond the configured limit
def test_retry_is_bounded(world, failures, limits, calls):
    model = Flaky(failures)
    result = run(world, model, [], **limits)
    assert result.answer is None and result.status == 'failed' and result.stop_reason.startswith('LLM_')
    assert model.calls == calls == result.llm_attempts


class Stumble(Planner):
    """One refused lookup first, then a correct read and a cited answer."""
    def __init__(self, call):
        super().__init__(direct=True)
        self.call = call

    def complete(self, request):
        if not self.requests:
            self.requests.append(request)
            return mock_response(self.call)
        tools = [json.loads(m.content) for m in request.messages if m.role == 'tool']
        ids = [r['evidence_id'] for t in tools for r in t.get('evidence_receipts', [])]
        if not ids and request.tool_choice != 'none':
            return mock_response(mock_call('read_document', dict(document_id='generic-id', start_line=1, stop_line=3), 'r'))
        return mock_response(content=json.dumps({'answers': [{'text': 'Two needles.', 'evidence_ids': ids}]}))


@pytest.mark.parametrize('call,code', [
    (mock_call('read_document', dict(document_id='generic-id', start_line=999), 'bad'), 'INVALID_DOCUMENT_POSITION'),
    (mock_call('read_document', dict(document_id='generic-id', mode='section', section_id='nope'), 'bad'), None),
    (mock_call('find_in_document', dict(document_id='generic-id', query='needle', max_matches=9999), 'bad'), None)])
def test_verified_answer_survives_a_refused_lookup(world, call, code):
    answer = PublishedResearch(world.c1.app, provider_factory=lambda: Stumble(call)).answer('What does the guide contain?')
    assert answer['status'] == 'completed' and answer['sources'], answer
    assert len(answer['recovered_tool_errors']) == 1 and (code is None or answer['recovered_tool_errors'] == [code])
    assert web_answer(answer)['recovered_tool_errors'] == 1


@pytest.mark.parametrize('code', ['DOCUMENT_INTEGRITY_FAILED', 'DOCUMENT_VERSION_CHANGED', 'INDEX_REPOSITORY_MISMATCH',
                                  'TOOL_EXECUTION_FAILED', 'DOCUMENT_NOT_FOUND', 'RETRIEVAL_UNAVAILABLE'])
def test_unsafe_tool_failures_still_reject_the_answer(world, monkeypatch, code):
    from agentic_rag.agent.dispatcher import ToolDispatcher
    original = ToolDispatcher._dispatch
    def dispatch(self, call, **kwargs):
        return self.reject(call, code, executed=True, validation='valid') if call.id == 'bad' else original(self, call, **kwargs)
    monkeypatch.setattr(ToolDispatcher, '_dispatch', dispatch)
    call = mock_call('read_document', dict(document_id='generic-id', start_line=1, stop_line=1), 'bad')
    answer = PublishedResearch(world.c1.app, provider_factory=lambda: Stumble(call)).answer('What does the guide contain?')
    assert answer['status'] == 'failed' and answer['answer_text'] is None and answer['sources'] == []
    assert answer['failure_code'] == 'AGENT_RUN_REJECTED'
