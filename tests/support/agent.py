"""Scripted model responses and tool calls for offline Agent tests."""
import json

from agentic_rag.llm.chat import ChatResponse, ChatTokenUsage, ToolCall


def mock_response(*calls, content=None):
    return ChatResponse(content=content,tool_calls=list(calls),finish_reason='tool_calls' if calls else 'stop',
        provider='offline_mock',model='scripted_fixture',elapsed_seconds=0,
        usage=ChatTokenUsage(prompt_tokens=10,completion_tokens=5,total_tokens=15))


def mock_call(name, arguments, call_id):
    return ToolCall(id=call_id,name=name,arguments=json.dumps(arguments,ensure_ascii=False))
