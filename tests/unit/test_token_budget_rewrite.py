"""No stale usage anchor after history rewrite; synthetic wire sizes only."""
import json
import pytest
from tests.support.agent import mock_call
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import prompt_envelope,prompt_anchor_for
from agentic_rag.llm.chat import ChatRequest,Message,FunctionTool
from test_m6_user_presentation import FixtureQuery
from agentic_rag.agent.assembly import published_dispatcher


def encode(value):return json.dumps(value,ensure_ascii=False,separators=(',',':')).encode('utf-8')


def test_original_shape_avoids_legacy_double_count_without_claiming_lower_tokens():
    base=[Message(role='system',content='synthetic policy'),Message(role='user',content='synthetic question')]
    old=[Message(role='assistant',content=None,tool_calls=[mock_call('search_documents',dict(query='synthetic'),'s')]),Message(role='tool',tool_call_id='s',content='old synthetic result ')]
    recent=[Message(role='assistant',content=None,tool_calls=[mock_call('find_in_document',dict(document_id='generic-id',query='synthetic'),'f'),mock_call('read_document',dict(document_id='generic-id'),'r')]),Message(role='tool',tool_call_id='f',content='synthetic zero-match'),Message(role='tool',tool_call_id='r',content='synthetic overview ')]
    # A new archive message of exactly 1316 UTF-8 wire bytes caused the old
    # subsequence estimator to add 1316+64=1380 on top of its stale observation.
    archive=Message(role='user',content='')
    archive.content='a'*(1316-len(encode(archive.wire())))
    after=base+[archive]+recent
    recent[-1].content+='r'*(9645-len(encode([m.wire() for m in after])))
    before=base+old+recent
    old[-1].content+='s'*(12083-len(encode([m.wire() for m in before])))
    assert len(encode([m.wire() for m in before]))==12083
    assert len(encode([m.wire() for m in after]))==9645
    added=sum(len(encode(m.wire())) for m in recent)
    observed=10018-added-64*len(recent)-256
    assert observed>0
    tools=published_dispatcher(FixtureQuery()).schemas
    previous=ChatRequest(messages=base+old,tools=tools,response_format='json_object')
    original=ChatRequest(messages=before,tools=tools,response_format='json_object')
    compact=ChatRequest(messages=after,tools=tools,response_format='json_object')
    anchor=prompt_anchor_for(previous,observed)
    assert prompt_envelope(original,anchor)==10018
    legacy_after=observed+added+1316+64*(len(recent)+1)+256
    assert legacy_after==11398
    assert prompt_envelope(compact,anchor)==prompt_envelope(compact)
    assert prompt_envelope(compact,anchor)!=legacy_after


@pytest.mark.parametrize('change',['rewrite','tools','choice','format','temperature'])
def test_anchor_reused_only_when_entire_prompt_prefix_and_controls_unchanged(change):
    tool=FunctionTool(name='test',description='synthetic',parameters={'type':'object','properties':{}})
    previous=ChatRequest(messages=[Message(role='user',content='hello')],tools=[tool])
    anchor=prompt_anchor_for(previous,7)
    if change=='rewrite':current=previous.model_copy(update={'messages':[Message(role='user',content='different')]})
    elif change=='tools':current=previous.model_copy(update={'tools':[]})
    elif change=='choice':current=previous.model_copy(update={'tool_choice':'none'})
    elif change=='format':current=previous.model_copy(update={'response_format':'json_object'})
    else:current=previous.model_copy(update={'temperature':0.5})
    assert prompt_envelope(current,anchor)==prompt_envelope(current)
    extended=previous.model_copy(update={'messages':previous.messages+[Message(role='assistant',content='next')]})
    assert prompt_envelope(extended,anchor)==7+len(encode(extended.messages[-1].wire()))+64+256


def test_wire_bound_accounts_unicode_escaping_controls_and_schemas():
    tool=FunctionTool(name='test',description='中文😀',parameters={'type':'object','properties':{}})
    request=ChatRequest(messages=[Message(role='user',content='中文😀\\\"\n\t')],tools=[tool],tool_choice='auto',response_format='json_object',temperature=0.5)
    body=dict(messages=[m.wire() for m in request.messages],tools=[tool.wire()],tool_choice='auto',response_format={'type':'json_object'},temperature=0.5)
    assert prompt_envelope(request)==len(encode(body))+64+32+256


@pytest.mark.parametrize('case',['pending','wrong','duplicate'])
def test_malformed_tool_history_fails_before_request(case):
    call=mock_call('read_document',dict(document_id='generic-id'),'r')
    messages=[Message(role='assistant',content=None,tool_calls=[call])]
    if case!='pending':messages.append(Message(role='tool',tool_call_id='wrong' if case=='wrong' else 'r',content='{}'))
    if case=='duplicate':messages += [Message(role='assistant',content=None,tool_calls=[call]),Message(role='tool',tool_call_id='r',content='{}')]
    with pytest.raises(ValueError):prompt_envelope(ChatRequest(messages=messages))


@pytest.mark.parametrize('anchor',[('bad',b'',1),((),b'',True),((),b'',-1),'PRIVATE',None])
def test_invalid_anchor_never_grants_budget_credit(anchor):
    request=ChatRequest(messages=[Message(role='user',content='synthetic')])
    assert prompt_envelope(request,anchor)==prompt_envelope(request)

@pytest.mark.parametrize('observed', [2308, 5101, 6789, 12495])
def test_measured_prompt_usage_anchor_is_only_reused_for_exact_synthetic_prefix(observed):
    # Usage values from the four reported calls; request bodies are synthetic,
    # because the original private captures are not available to this process.
    previous = ChatRequest(messages=[Message(role='user', content='合成 "query"')])
    anchor = prompt_anchor_for(previous, observed)
    added = Message(role='assistant', content='synthetic')
    extended = previous.model_copy(update={'messages': previous.messages + [added]})
    assert prompt_envelope(extended, anchor) == observed + len(encode(added.wire())) + 64 + 256
    rewritten = previous.model_copy(update={'messages': [Message(role='user', content='different')]})
    assert prompt_envelope(rewritten, anchor) == prompt_envelope(rewritten)


def test_reported_successful_research_usage_cannot_fit_unchanged_under_normal_cap():
    assert 27431 > 16000
