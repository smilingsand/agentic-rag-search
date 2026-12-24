"""Chat Completions over HTTPX; no SDK, classification logic or CLI execution."""

import time
import math
import json
from typing import Callable
from contextvars import ContextVar

import httpx
from pydantic import ValidationError

from ..base import LLMRequest, LLMResponse, TokenUsage
from ..config import LLMConfig
from ..errors import LLMError
from ..chat import ChatRequest, ChatResponse, ChatTokenUsage, ToolCall, parse_arguments
from ..debug_trace import trace_for_run, observe



def _retry_after(response):
    """Seconds form only; a date or malformed value is ignored."""
    value = response.headers.get('retry-after', '').strip()
    return float(value) if value.isascii() and value.isdigit() and len(value) <= 6 else None


class OpenAICompatibleClient:
    def __init__(self, config: LLMConfig, *, transport: httpx.BaseTransport | None = None,
                 sleep: Callable[[float], None] = time.sleep):
        self._key = config.execution_key()
        self._api = config.api.model_copy(deep=True)
        self._sleep = sleep
        self._debug = None
        self._last_debug_request = ContextVar('last_llm_debug_request', default=None)
        self._last_wire_parameters = ContextVar('last_llm_wire_parameters', default=None)
        if config.debug.requested:
            from agentic_rag import config as platform_config
            from ..diagnostic_policy import TracePolicy
            from ..local_capture import DEBUG_ROOT,secure_capture
            root=config._project_root or platform_config.configuration_root()
            trace=trace_for_run(TracePolicy(enabled=True,local_development=True,output_dir=DEBUG_ROOT,
                **config.debug.model_dump()),root,self._api.provider,self._api.model,self._key)
            secure_capture(trace)
            self._debug=trace
        self._http = httpx.Client(transport=transport, follow_redirects=False, trust_env=False)

    @property
    def debug_status(self):
        return self._debug.status if self._debug else {'enabled': False}

    @property
    def last_debug_request_id(self):
        return self._last_debug_request.get()

    @property
    def last_wire_parameters(self):
        value = self._last_wire_parameters.get()
        return dict(value) if value is not None else None

    def record_validation(self, request_id, **diagnostics):
        if self._debug:
            try:self._debug.record_validation(request_id, **diagnostics)
            except Exception:self._debug._failure('VALIDATION_CAPTURE_FAILED')

    def record_run_diagnostics(self,result,limits):
        if self._debug:
            try:self._debug.run_summary(result,limits)
            except Exception:self._debug._failure('SUMMARY_CAPTURE_FAILED')

    def _capture(self, operation, *args, **kwargs):
        if self._debug:
            try:
                getattr(self._debug, operation)(*args, **kwargs)
            except Exception:
                self._debug._failure('CAPTURE_FAILED')

    def close(self):
        self._http.close()

    @observe
    def complete(self, request: LLMRequest) -> LLMResponse:
        if (request.model != self._api.model or not request.system_prompt or not request.user_prompt
                or not 0 < request.timeout_seconds <= 600
                or (request.temperature is not None and (not math.isfinite(request.temperature) or not 0 <= request.temperature <= 2))
                or (request.max_output_tokens is not None and (type(request.max_output_tokens) is not int or request.max_output_tokens < 1))
                or request.response_format not in {'none', 'json_object', 'json_schema'}):
            raise LLMError('REQUEST_INVALID')
        body = dict(model=request.model, messages=[dict(role='system', content=request.system_prompt),
                                                  dict(role='user', content=request.user_prompt)])
        if request.temperature is not None:
            body['temperature'] = request.temperature
        if request.max_output_tokens is not None:
            body[self._api.max_tokens_parameter] = request.max_output_tokens
        if request.response_format == 'json_object':
            body['response_format'] = dict(type='json_object')
        elif request.response_format == 'json_schema':
            if not request.response_schema:
                raise LLMError('REQUEST_INVALID')
            body['response_format'] = dict(type='json_schema', json_schema=dict(name='response', strict=True, schema=request.response_schema))
        data, elapsed, attempt = self._execute(body, request.timeout_seconds)
        try:
            choice = data['choices'][0]
            message = choice['message']
            if message.get('refusal') or choice.get('finish_reason') in {'length', 'content_filter'}:
                raise LLMError('OUTPUT_INCOMPLETE', retries=attempt)
            content = message['content']
            if not isinstance(content, str) or not content.strip():
                raise ValueError
            usage = TokenUsage.model_validate(data['usage']) if data.get('usage') is not None else None
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, ValidationError) as exc:
            self._capture('parser_error', exc)
            raise LLMError('RESPONSE_INVALID', retries=attempt) from None
        return LLMResponse(content=content, provider=self._api.provider, model=request.model,
                           elapsed_seconds=elapsed, retries=attempt, usage=usage)

    @observe
    def complete_chat(self, request: ChatRequest) -> ChatResponse:
        from jsonschema import Draft202012Validator
        try:
            request = ChatRequest.model_validate(request.model_dump())
        except (ValueError, AttributeError):
            raise LLMError('REQUEST_INVALID') from None
        body = dict(model=self._api.model, messages=[m.wire() for m in request.messages])
        if request.response_format is not None:
            body['response_format'] = dict(type=request.response_format)
        # Its tool rounds fail with thinking on, whatever label the user chose.
        if self._api.provider.casefold() == 'deepseek' or httpx.URL(self._api.base_url).host == 'api.deepseek.com':
            body['thinking'] = {'type': 'disabled'}
        if request.tools:
            body['tools'] = [t.wire() for t in request.tools]
        if request.tool_choice is not None:
            body['tool_choice'] = request.tool_choice
        if request.temperature is not None:
            body['temperature'] = request.temperature
        if request.max_output_tokens is not None:
            body[self._api.max_tokens_parameter] = request.max_output_tokens
        data, elapsed, attempt = self._execute(body, request.timeout_seconds or self._api.timeout_seconds)
        try:
            choices = data['choices']
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError
            choice = choices[0]
            message = choice['message']
            content = message.get('content')
            if content is not None and not isinstance(content, str):
                raise ValueError
            reason = choice['finish_reason']
            if reason not in {'stop', 'tool_calls', 'length', 'content_filter', 'aborted',
                              'insufficient_system_resource'}:
                raise ValueError
            if message.get('refusal'):
                reason = 'content_filter'
            raw_calls = message.get('tool_calls', [])
            if raw_calls is None:
                raw_calls = []
            if not isinstance(raw_calls, list):
                raise ValueError
            calls = []
            schemas = {t.name: t.parameters for t in request.tools}
            for raw in raw_calls:
                if raw['type'] != 'function':
                    raise ValueError
                fn = raw['function']
                if not all(isinstance(v, str) and v for v in (raw['id'], fn['name'])) or not isinstance(fn['arguments'], str):
                    raise ValueError
                parsed, error = parse_arguments(fn['arguments'])
                if not error:
                    if fn['name'] not in schemas:
                        error = 'UNKNOWN_TOOL'
                    elif not Draft202012Validator(schemas[fn['name']]).is_valid(parsed):
                        error = 'SCHEMA_INVALID'
                calls.append(ToolCall(id=raw['id'], name=fn['name'], arguments=fn['arguments'],
                                      parsed_arguments=parsed if not error else None, arguments_error=error))
            if len({c.id for c in calls}) != len(calls):
                raise ValueError
            if reason == 'tool_calls' and not calls:
                raise ValueError
            if calls and reason not in {'tool_calls', 'length', 'aborted'}:
                raise ValueError
            if not content and not calls and reason == 'stop':
                raise ValueError
            return ChatResponse(content=content, tool_calls=calls, finish_reason=reason,
                provider=self._api.provider, model=self._api.model, response_model=data.get('model'),
                request_id=data.get('id'), elapsed_seconds=elapsed, retries=attempt,
                usage=ChatTokenUsage.model_validate(data['usage']) if data.get('usage') is not None else None)
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
            self._capture('parser_error', exc)
            raise LLMError('RESPONSE_INVALID', retries=attempt) from None

    def _execute(self, body: dict, timeout: float):
        timeout = min(timeout, self._api.timeout_seconds)
        """The single authenticated request/retry path used by both A2 and A5."""
        headers = {'Accept': 'application/json'}
        if self._key:
            headers['Authorization'] = 'Bearer ' + self._key
        started = time.monotonic()
        for attempt in range(self._api.max_retries + 1):
            failure = None
            self._last_wire_parameters.set(None)
            endpoint = self._api.base_url.rstrip('/') + '/chat/completions'
            self._capture('request', body, endpoint, attempt)
            try:
                response = self._http.post(endpoint,
                                           json=body, headers=headers, timeout=timeout)
            except httpx.TimeoutException:
                self._capture('diagnostic', transport_status='TIMEOUT', response_status='NOT_RECEIVED')
                failure = LLMError('TIMEOUT', retries=attempt)
            except httpx.TransportError as exc:
                self._capture('diagnostic', transport_status='NETWORK_ERROR', response_status='NOT_RECEIVED')
                failure = LLMError('NETWORK_ERROR', retries=attempt, unsent=isinstance(exc, httpx.ConnectError))
            else:
                self._last_wire_parameters.set(dict(response_format=body.get('response_format'),
                                                    http_status=response.status_code))
                self._capture('response', response, time.monotonic() - started)
                self._capture('diagnostic', http_status=response.status_code, transport_status='RECEIVED')
                if response.status_code == 429 or 500 <= response.status_code <= 599:
                    failure = LLMError('HTTP_ERROR', retries=attempt, http_status=response.status_code,
                                       retry_after=_retry_after(response))
                elif not 200 <= response.status_code < 300:
                    raise LLMError('HTTP_ERROR', retries=attempt, http_status=response.status_code)
                else:
                    try:
                        data = response.json()
                        if not isinstance(data, dict):
                            raise ValueError
                        if self._key and self._key in json.dumps(data, ensure_ascii=False):
                            raise LLMError('SENSITIVE_RESPONSE', retries=attempt)
                    except (ValueError, TypeError, KeyError, IndexError, AttributeError, ValidationError) as exc:
                        self._capture('parser_error', exc)
                        raise LLMError('RESPONSE_INVALID', retries=attempt) from None
                    return data, time.monotonic() - started, attempt
            if attempt == self._api.max_retries:
                raise failure from None
            self._sleep(min(0.25 * 2 ** attempt, 2.0))
