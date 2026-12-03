"""Offline protocol smoke by default; --live is a separate, explicit paid action."""
import argparse
import json

import httpx

from agentic_rag.llm.chat import ChatRequest, FunctionTool, Message
from agentic_rag.llm.config import APIConfig, LLMConfig, load_llm_config
from agentic_rag.llm.errors import LLMError
from agentic_rag.llm.providers import DeepSeekAdapter


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='Explicitly authorize one non-sensitive API request (no retries)')
    parser.add_argument('--mode', choices=['chat', 'tool-protocol'], default='chat')
    parser.add_argument('--json', action='store_true', help='Emit machine-readable diagnostics (also the default)')
    args = parser.parse_args(argv)
    tool = FunctionTool(name='echo_marker', description='Return a harmless fixed marker; no execution.',
        parameters=dict(type='object', properties={'marker': {'type': 'string'}},
                        required=['marker'], additionalProperties=False))
    req = ChatRequest(messages=[Message(role='user', content='Reply with OK.' if args.mode == 'chat'
                      else 'Call echo_marker with marker OK.')], max_output_tokens=64,
                      tools=[tool] if args.mode == 'tool-protocol' else [],
                      tool_choice='required' if args.mode == 'tool-protocol' else None)
    try:
        if args.live:
            config = load_llm_config()
            if config.api.provider != 'deepseek':
                raise LLMError('CONFIG_INVALID')
            config = config.model_copy(deep=True)
            config.api.max_retries = 0
            provider = DeepSeekAdapter(config)
        else:
            config = LLMConfig(enabled=True, mode='api', adapter='openai_compatible', api=APIConfig(
                provider='deepseek', base_url='https://example.test', model='offline-model', api_key='FAKE_SMOKE_KEY'))
            message = {'content': 'OK'}
            if args.mode == 'tool-protocol':
                message = {'content': None, 'tool_calls': [dict(id='call_offline_1', type='function',
                    function=dict(name='echo_marker', arguments='{"marker":"OK"}'))]}
            payload = dict(id='offline_1', model='offline-model', choices=[dict(message=message,
                finish_reason='tool_calls' if args.mode == 'tool-protocol' else 'stop')],
                usage=dict(prompt_tokens=10, completion_tokens=3, total_tokens=13))
            provider = DeepSeekAdapter(config, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=payload)))
        try:
            result = provider.complete(req)
        finally:
            provider.close()
        if args.mode == 'tool-protocol':
            passed = (result.finish_reason == 'tool_calls' and bool(result.tool_calls)
                      and all(c.name == 'echo_marker' and not c.arguments_error for c in result.tool_calls))
        else:
            passed = result.finish_reason == 'stop' and bool(result.content)
        # Remote text/arguments/reasoning are never printed by this CLI.
        report = result.model_dump(exclude={'content', 'tool_calls'})
        report.update(status='PASSED' if passed else 'PROTOCOL_FAILED', live=args.live,
                      has_text=bool(result.content), tool_call_count=len(result.tool_calls), tools_executed=0)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if passed else 1
    except LLMError as exc:
        print(json.dumps(dict(status='LIVE_SMOKE_PENDING' if args.live else 'FAILED', error=exc.to_dict())))
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
