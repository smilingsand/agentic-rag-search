"""Offline contracts reproducing Live failures; never contact model/search services."""
import json
import socket

import pytest
from jsonschema import Draft202012Validator

from agentic_rag.agent import AgentSettings, DocumentAgent
from tests.support.agent import mock_call, mock_response
from agentic_rag.llm.providers import MockProvider
from agentic_rag.llm.errors import LLMError
from agentic_rag.tools.document_models import DocumentToolLimits
from test_a5_agent import DOC, tools, call


@pytest.fixture(autouse=True)
def no_network(monkeypatch, offline_http):
    def blocked(*args, **kwargs):
        raise AssertionError('Recovery regressions must remain offline')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)
    monkeypatch.setattr(socket, 'create_connection', blocked)


def settings(**values):
    return AgentSettings(allow_finalization=True, **values)


def test_schema_and_actionable_find_error():
    dispatcher, tool = tools()
    schema = next(t.parameters for t in dispatcher.schemas if t.name == 'find_in_document')
    validator = Draft202012Validator(schema)
    args = dict(document_id=DOC, query='phrase', max_matches=30)
    assert not validator.is_valid(args)
    result = dispatcher.dispatch(mock_call('find_in_document', args, 'bad_find'))
    error = json.loads(result.payload_json)['error']
    assert result.call_id == 'bad_find' and not tool.calls
    assert error['field'] == 'max_matches' and error['received'] == 30
    assert error['maximum'] == DocumentToolLimits().max_matches_per_call
    assert error['code'] == 'INVALID_FIND_REQUEST' and error['hint']


def test_budget_rejections_are_sent_before_single_finalization():
    dispatcher, tool = tools()
    provider = MockProvider([mock_response(call(id='a'), call(id='b')),
                             mock_response(content='Insufficient evidence to confirm.')])
    result = DocumentAgent(provider, dispatcher, settings(max_tool_calls=1, max_llm_attempts=2)).run('Question')
    assert result.stop_reason == 'FINAL_ANSWER' and not result.answer_verified
    assert result.finalization_requests == 1 and result.llm_attempts == result.llm_rounds == 2
    assert result.token_usage.total_tokens == 30 and not tool.calls
    final = provider.requests[-1]
    assert final.tool_choice == 'none'
    assert [m.tool_call_id for m in final.messages if m.role == 'tool'] == ['a', 'b']
    assert all(json.loads(m.content)['error']['code'] == 'TOOL_CALL_LIMIT'
               for m in final.messages if m.role == 'tool')
    assert final.messages[-3].role == 'tool' and final.messages[-1].role == 'system'


def test_finalization_cannot_execute_model_tool_calls():
    dispatcher, tool = tools()
    provider = MockProvider([mock_response(call(id='a')), mock_response(call(id='illegal'))])
    result = DocumentAgent(provider, dispatcher, settings(max_tool_calls=0)).run('Question')
    assert result.stop_reason == 'FINALIZATION_TOOL_CALLS_FORBIDDEN'
    assert result.status == 'failed' and result.answer is None and not tool.calls
    assert len(provider.requests) == 2 and result.finalization_requests == 1


def test_repeated_field_root_cause_does_not_waste_dispatches():
    dispatcher, tool = tools()
    provider = MockProvider([
        mock_response(mock_call('find_in_document', dict(document_id=DOC, query='a', max_matches=30, context_lines=5), 'a')),
        mock_response(mock_call('find_in_document', dict(document_id=DOC, query='b', max_matches=30, context_lines=4), 'b')),
        mock_response(mock_call('find_in_document', dict(document_id=DOC, query='c', max_matches=30, context_lines=3), 'c')),
        mock_response(content='Cannot confirm from the available information.')])
    result = DocumentAgent(provider, dispatcher, settings()).run('Question')
    assert result.finalization_requests == 1 and not tool.calls
    assert result.finalized_from == 'REPEATED_INVALID_TOOL_ARGUMENT'
    assert any(e.get('event') == 'repeated_invalid_arguments' for e in result.trace)
    assert [m.tool_call_id for m in provider.requests[-1].messages if m.role == 'tool'] == ['a', 'b', 'c']


def test_context_diagnostics_have_counts_not_body():
    dispatcher, tool = tools(data={'text': 'UNIQUE_PRIVATE_BODY', 'matches': []})
    provider = MockProvider([mock_response(call()), mock_response(content='Final')])
    result = DocumentAgent(provider, dispatcher).run('Question')
    contexts = [e for e in result.trace if e['event'] == 'llm_request']
    assert len(contexts) == 2
    assert contexts[0]['message_count'] == 2 and contexts[1]['role_counts']['tool'] == 1
    assert contexts[1]['tool_result_chars'] == len(provider.requests[1].messages[-1].content)
    assert contexts[1]['tool_result_chars_by_name']['search_documents'] > 0
    assert 'UNIQUE_PRIVATE_BODY' not in result.model_dump_json()


@pytest.mark.parametrize('args,valid', [
    ({'mode':'overview'},True), ({'mode':'overview','max_headings':3},True),
    ({'mode':'overview','start_line':1},False),
    ({'mode':'lines','start_line':1,'stop_line':3},True),
    ({'start_line':1,'stop_line':3},True),
    ({'mode':'lines','section_id':'x'},False),
    ({'mode':'full'},True), ({'mode':'full','max_lines':3},False),
    ({'mode':'section','section_id':'x'},True), ({'mode':'section'},False),
    ({'mode':'section','start_line':70,'stop_line':95},False),
    ({'mode':'section','section_id':'x','start_line':1},False),
    ({'mode':'section','section_id':None},False),
    ({'mode':'overview','heading_offset':None,'max_lines':None},True),
])
def test_read_mode_projection_agrees_with_a4_model(args,valid):
    from agentic_rag.tools.document_models import ReadRequest
    from pydantic import ValidationError
    dispatcher, _ = tools()
    params = next(t.parameters for t in dispatcher.schemas if t.name=='read_document')
    args = dict(document_id=DOC, **args)
    assert Draft202012Validator(params).is_valid(args) == valid
    if valid: ReadRequest.model_validate(args)
    else:
        with pytest.raises(ValidationError): ReadRequest.model_validate(args)
        r=dispatcher.dispatch(mock_call('read_document',args,'read_bad'))
        assert r.call_id=='read_bad' and not r.executed
        assert json.loads(r.payload_json)['error']['field']


def test_find_custom_limits_and_context_feedback_have_one_policy_source():
    dispatcher, tool = tools()
    tool.limits = DocumentToolLimits(max_matches_per_call=7,max_context_lines=2,default_context_lines=1)
    schema = next(t.parameters for t in dispatcher.schemas if t.name=='find_in_document')
    for field,value in [('max_matches',8),('context_lines',3)]:
        args = dict(document_id=DOC,query='phrase',**{field:value})
        assert not Draft202012Validator(schema).is_valid(args)
        r=dispatcher.dispatch(mock_call('find_in_document',args,'bad'))
        error=json.loads(r.payload_json)['error']
        assert error['field']==field and error['maximum']==value-1 and not tool.calls


def test_actionable_error_can_be_corrected_without_rewriting_history():
    dispatcher, tool = tools()
    provider=MockProvider([
        mock_response(mock_call('find_in_document',dict(document_id=DOC,query='phrase',max_matches=30),'bad')),
        mock_response(mock_call('find_in_document',dict(document_id=DOC,query='phrase',max_matches=20),'good')),
        mock_response(mock_call('read_document',dict(document_id=DOC,mode='lines',start_line=1,stop_line=2),'read')),
        mock_response(content='Answer from inspected text.')])
    r=DocumentAgent(provider,dispatcher,settings()).run('Question')
    assert r.stop_reason=='FINAL_ANSWER' and r.finalization_requests==0
    assert [m.tool_call_id for m in provider.requests[-1].messages if m.role=='tool']==['bad','good','read']
    assert json.loads(provider.requests[1].messages[-1].content)['error']['maximum']==20
    assert [c.max_matches for c in tool.calls if hasattr(c,'max_matches')]==[20]
    assert r.llm_attempts==4 and r.token_usage.total_tokens==60
    assert len(provider.requests[0].messages)==2


@pytest.mark.parametrize('values,expected', [
    ({'max_llm_attempts':1},'LLM_ATTEMPT_LIMIT'),
    ({'max_finalization_requests':0},'TOOL_CALL_LIMIT'),
    ({'max_total_tokens':15},'TOKEN_LIMIT'),
])
def test_finalization_respects_existing_hard_budgets(values,expected):
    dispatcher, tool = tools()
    provider=MockProvider([mock_response(call()),mock_response(content='Must not be requested')])
    r=DocumentAgent(provider,dispatcher,settings(max_tool_calls=0,**values)).run('Question')
    assert r.stop_reason==expected and r.finalization_requests==0
    assert len(provider.requests)==1 and not tool.calls


def test_finalization_at_research_round_cap_and_usage_accounting():
    dispatcher, tool = tools()
    from agentic_rag.llm.chat import ChatTokenUsage
    response=mock_response(call()).model_copy(update={'usage':ChatTokenUsage(
        prompt_tokens=10,completion_tokens=5,total_tokens=15,prompt_cache_hit_tokens=8,prompt_cache_miss_tokens=2)})
    final=mock_response(content='Cannot confirm from these results.').model_copy(update={'usage':response.usage})
    p=MockProvider([response,final]);r=DocumentAgent(p,dispatcher,settings(max_llm_rounds=1,max_llm_attempts=2)).run('Q')
    assert r.llm_rounds==2 and r.research_llm_rounds==1 and r.finalization_requests==1
    assert r.finalized_from=='LLM_ROUND_LIMIT' and r.stop_reason=='FINAL_ANSWER'
    assert r.token_usage.total_tokens==30 and r.token_usage.prompt_cache_hit_tokens==16
    assert r.token_usage.prompt_cache_miss_tokens==4 and not r.answer_verified
    assert p.requests[-1].tool_choice=='none'


@pytest.mark.parametrize('failure', ['exception','empty','length','missing_usage'])
def test_finalization_failure_is_not_success(failure):
    dispatcher,_=tools()
    class Provider:
        def __init__(self): self.requests=[]
        def complete(self,request):
            self.requests.append(request)
            if len(self.requests)==1: return mock_response(call())
            if failure=='exception': raise LLMError('TIMEOUT')
            if failure=='empty': return mock_response(content=' ')
            if failure=='length': return mock_response(content='Partial').model_copy(update={'finish_reason':'length'})
            return mock_response(content='Text').model_copy(update={'usage':None})
    p=Provider(); r=DocumentAgent(p,dispatcher,settings(max_tool_calls=0,max_total_tokens=100)).run('Q')
    assert r.status=='failed' and r.answer is None and r.finalization_requests==1
    assert r.llm_attempts==2 and len(p.requests)==2
    assert r.stop_reason in {'LLM_TIMEOUT','EMPTY_FINAL_ANSWER','LLM_FINISH_LENGTH','TOKEN_USAGE_UNAVAILABLE'}


def test_finalization_time_guard_and_zero_api_retries():
    from test_a5_agent import Clock
    clock=Clock();dispatcher,_=tools(callback=lambda:clock.advance(10))
    p=MockProvider([mock_response(call()),mock_response(content='Do not request')])
    r=DocumentAgent(p,dispatcher,settings(max_wall_time_seconds=5),clock=clock).run('Q')
    assert r.stop_reason=='WALL_TIME_LIMIT' and len(p.requests)==1 and r.finalization_requests==0


def test_recovery_errors_do_not_echo_sensitive_inputs():
    dispatcher,_=tools()
    for args in [dict(document_id=DOC,query='PRIVATE_QUERY\nOTHER',max_matches=30),
                 dict(document_id='PRIVATE_PATH/OTHER',query='PRIVATE_QUERY'),
                 dict(document_id=DOC,query='x',context_lines=1e100),
                 dict(document_id=DOC,query='x',**{'PRIVATE_FIELD':'PRIVATE_VALUE'})]:
        result=dispatcher.dispatch(mock_call('find_in_document',args,'bad'))
        assert result.status!='success'
        assert not any(value in result.payload_json for value in ['PRIVATE_QUERY','PRIVATE_PATH','PRIVATE_FIELD','PRIVATE_VALUE'])


def test_context_statistics_report_duplicate_and_output_cap():
    dispatcher,_=tools(data=dict(text='BODY'*1000,document_reference=dict(document_id=DOC)))
    p=MockProvider([mock_response(call(id='a')),mock_response(call(id='b')),mock_response(content='Need smaller output')])
    r=DocumentAgent(p,dispatcher,AgentSettings(max_tool_result_chars=1024)).run('Q')
    events=[e for e in r.trace if e['event']=='tool_result']
    assert all(e['output_limited'] and e['original_payload_chars']>1024 for e in events)
    assert all(e['payload_chars']<=1024 for e in events)
    ctx=[e for e in r.trace if e['event']=='llm_request'][-1]
    assert ctx['duplicate_tool_result_count']==1
    assert 'BODY' not in r.model_dump_json()


def test_shared_adapter_sends_bound_schema_and_none_tool_choice(automation_workspace):
    import httpx
    from agentic_rag.llm.providers import DeepSeekAdapter
    cfg=automation_workspace.config;cfg.api.provider='deepseek';cfg.api.max_retries=0
    bodies=[]
    def handle(request):
        body=json.loads(request.content);bodies.append(body)
        if len(bodies)==1:
            schema=next(t['function']['parameters'] for t in body['tools'] if t['function']['name']=='find_in_document')
            assert not Draft202012Validator(schema).is_valid(dict(document_id=DOC,query='x',max_matches=30))
            message={'content':None,'tool_calls':[dict(id='a',type='function',function=dict(name='search_documents',arguments='{"query":"q"}'))]}
            reason='tool_calls'
        else:
            assert body['tool_choice']=='none'
            assert [m['tool_call_id'] for m in body['messages'] if m['role']=='tool']==['a']
            message,reason={'content':'Cannot confirm.'},'stop'
        return httpx.Response(200,json=dict(model='fixture',choices=[dict(message=message,finish_reason=reason)],usage=dict(prompt_tokens=10,completion_tokens=5,total_tokens=15)))
    provider=DeepSeekAdapter(cfg,transport=httpx.MockTransport(handle))
    try: r=DocumentAgent(provider,tools()[0],settings(max_tool_calls=0,max_llm_attempts=2)).run('Q')
    finally: provider.close()
    assert len(bodies)==2 and r.stop_reason=='FINAL_ANSWER' and r.llm_attempts==2
    assert r.token_usage.total_tokens==30


def test_finalization_configuration_is_bounded_and_backwards_compatible():
    from pydantic import ValidationError
    assert AgentSettings().allow_finalization is False
    assert settings().max_finalization_requests==1
    with pytest.raises(ValidationError): settings(max_finalization_requests=2)
    with pytest.raises(ValidationError): settings(max_finalization_requests=True)
