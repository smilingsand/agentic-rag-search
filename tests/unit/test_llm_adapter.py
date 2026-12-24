from dataclasses import replace
import json

import httpx
import pytest

from agentic_rag.llm.base import LLMRequest
from agentic_rag.llm.errors import LLMError
from agentic_rag.llm.factory import create_llm_client

pytestmark = pytest.mark.usefixtures('offline_http')


def request():
    return LLMRequest(system_prompt='system JSON instruction', user_prompt='private input', model='test-model', timeout_seconds=5)


def response(content='{"ok": true}', **kwargs):
    return dict(choices=[dict(message=dict(content=content), finish_reason='stop')], **kwargs)


def test_request_body_and_usage(automation_workspace):
    ws = automation_workspace
    captured = []
    def handle(req):
        captured.append(req)
        return httpx.Response(200, json=response(usage=dict(prompt_tokens=12, completion_tokens=3, total_tokens=15)))
    client = create_llm_client(ws.config, transport=httpx.MockTransport(handle))
    result = client.complete(request())
    client.close()
    body = json.loads(captured[0].content)
    assert body == dict(model='test-model', messages=[dict(role='system', content='system JSON instruction'), dict(role='user', content='private input')])
    assert str(captured[0].url) == 'https://example.test/v1/chat/completions'
    assert captured[0].extensions['timeout']['read'] == 5
    assert result.usage.total_tokens == 15 and result.retries == 0
    assert result.provider == 'offline-test' and result.model == 'test-model'
    assert 'private input' not in repr(request())
    assert '{"ok"' not in repr(result)


@pytest.mark.parametrize('format_name', ['json_object', 'json_schema'])
def test_optional_supported_options(automation_workspace, format_name):
    ws = automation_workspace
    bodies = []
    client = create_llm_client(ws.config, transport=httpx.MockTransport(lambda req: (bodies.append(json.loads(req.content)) or httpx.Response(200, json=response()))))
    result = client.complete(replace(request(), temperature=0, max_output_tokens=33, response_format=format_name, response_schema={'type': 'object'}))
    client.close()
    assert bodies[0]['temperature'] == 0
    assert bodies[0]['max_tokens'] == 33
    assert bodies[0]['response_format']['type'] == format_name
    assert result.usage is None


@pytest.mark.parametrize('status', [401, 403, 400, 422, 302, 429, 500, 503])
def test_failed_status_is_reported_after_one_request(automation_workspace, status):
    ws = automation_workspace
    seen, sleeps = [], []
    def handle(req):
        seen.append(req)
        return httpx.Response(status, json={'error': ws.config.api.api_key.get_secret_value()}, headers={'Location': 'https://other.test'})
    client = create_llm_client(ws.config, transport=httpx.MockTransport(handle), sleep=sleeps.append)
    with pytest.raises(LLMError) as exc:
        client.complete(request())
    client.close()
    # The Agent runtime alone decides whether to try again; the client never does.
    assert len(seen) == 1
    assert exc.value.retries == 0
    assert exc.value.http_status == status
    assert sleeps == []
    assert ws.config.api.api_key.get_secret_value() not in str(exc.value)


@pytest.mark.parametrize('kind', ['timeout', 'network'])
def test_transport_failure_is_reported_and_the_client_stays_usable(automation_workspace, kind):
    seen, sleeps = [], []
    def handle(req):
        seen.append(req)
        if len(seen) == 1:
            error = httpx.ReadTimeout if kind == 'timeout' else httpx.ConnectError
            raise error('FAKE_PRIVATE_DETAIL', request=req)
        return httpx.Response(200, json=response())
    client = create_llm_client(automation_workspace.config, transport=httpx.MockTransport(handle), sleep=sleeps.append)
    with pytest.raises(LLMError) as exc:
        client.complete(request())
    assert exc.value.category == ('Timeout' if kind == 'timeout' else 'Network')
    assert exc.value.retries == 0 and len(seen) == 1 and 'FAKE_PRIVATE_DETAIL' not in str(exc.value)
    result = client.complete(request())
    client.close()
    assert result.retries == 0 and len(seen) == 2 and sleeps == []


def test_timeout_is_not_retried(automation_workspace):
    def handle(req):
        raise httpx.ReadTimeout('FAKE_PRIVATE_DETAIL', request=req)
    client = create_llm_client(automation_workspace.config, transport=httpx.MockTransport(handle), sleep=lambda _: None)
    with pytest.raises(LLMError) as exc:
        client.complete(request())
    client.close()
    assert exc.value.code == 'TIMEOUT' and exc.value.retries == 0
    assert 'FAKE_PRIVATE_DETAIL' not in str(exc.value)


@pytest.mark.parametrize('body', [dict(), dict(choices=[]), response(content=None), response(content=''),
                                dict(choices=['bad']), dict(choices=[dict(message='bad')]),
                                dict(choices=[dict(message=dict(content='partial', refusal='refused'), finish_reason='stop')]),
                                dict(choices=[dict(message=dict(content='partial'), finish_reason='length')])])
def test_invalid_or_truncated_completion(automation_workspace, body):
    client = create_llm_client(automation_workspace.config, transport=httpx.MockTransport(lambda req: httpx.Response(200, json=body)))
    with pytest.raises(LLMError):
        client.complete(request())
    client.close()


def test_no_auth_header_when_local_explicitly_unauthenticated(automation_workspace):
    ws = automation_workspace
    config = ws.config.model_copy(deep=True)
    config.api.base_url = 'http://127.0.0.1:11434/v1'
    config.api.api_key = __import__('pydantic').SecretStr('')
    config.api.allow_unauthenticated = True
    captured = []
    client = create_llm_client(config, transport=httpx.MockTransport(lambda req: (captured.append(req) or httpx.Response(200, json=response()))))
    client.complete(request())
    client.close()
    assert 'Authorization' not in captured[0].headers


def test_modern_token_parameter_and_secret_response(automation_workspace, caplog):
    config = automation_workspace.config
    config.api.max_tokens_parameter = 'max_completion_tokens'
    bodies = []
    def handle(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200, json=response(content=config.api.api_key.get_secret_value()))
    client = create_llm_client(config, transport=httpx.MockTransport(handle))
    with pytest.raises(LLMError) as exc:
        client.complete(replace(request(), max_output_tokens=20))
    client.close()
    assert bodies[0]['max_completion_tokens'] == 20 and 'max_tokens' not in bodies[0]
    assert exc.value.code == 'SENSITIVE_RESPONSE'
    assert config.api.api_key.get_secret_value() not in caplog.text + str(exc.value)
