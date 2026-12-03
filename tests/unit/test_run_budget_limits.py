import json
import pytest
from pydantic import ValidationError
from agentic_rag.agent.models import AgentSettings
from tests.support.agent import mock_call, mock_response
from agentic_rag.llm.chat import ChatTokenUsage
from agentic_rag.research import PublishedResearch
from agentic_rag.user_answer import create_user_answer
from test_m6_user_presentation import FixtureQuery, Presenter


def usage(total, prompt=None):
    prompt = total-100 if prompt is None else prompt
    return ChatTokenUsage(prompt_tokens=prompt, completion_tokens=total-prompt, total_tokens=total)


def test_settings_independent_and_legacy():
    assert AgentSettings(max_total_tokens=30000, max_run_total_tokens=50000).max_total_tokens == 30000
    assert AgentSettings(max_total_tokens=123).max_run_total_tokens is None
    assert AgentSettings(max_total_tokens=1, max_run_total_tokens=1).max_run_total_tokens == 1
    for args in (dict(max_total_tokens=0),dict(max_run_total_tokens=0),dict(max_total_tokens=3,max_run_total_tokens=2)):
        with pytest.raises(ValidationError): AgentSettings(**args)


def test_historical_usage_profile_reaches_presentation():
    class Research:
        def __init__(self): self.requests=[]
        def close(self): pass
        def complete(self, req):
            self.requests.append(req); n=len(self.requests)
            if n <= 2:
                response=mock_response(mock_call('search_documents',{'query':'needle' if n==1 else 'guide','top_k':1},'s'+str(n)))
            elif n==3:
                response=mock_response(mock_call('read_document',{'document_id':'generic-id','start_line':1,'stop_line':3},'r'))
            else:
                bodies=[json.loads(m.content) for m in req.messages if m.role=='tool']
                ids=[row['evidence_id'] for body in bodies for row in body.get('evidence_receipts',[])]
                assert ids
                response=mock_response(content=json.dumps({'answers':[{'text':'Guide examples.','evidence_ids':ids}]}))
            return response.model_copy(update={'usage':usage([3600,3600,3704,1300][n-1])})
    model=Research(); presenter=Presenter(); providers=iter([model,presenter])
    result=PublishedResearch(FixtureQuery(),provider_factory=lambda:next(providers)).answer('Explain guide',answer_mode='user')
    assert result['status']=='completed', result
    assert result['presentation_status']=='success'
    assert result['usage']['research']['token_usage']['total_tokens']==12204
    assert result['usage']['total']['token_usage']['total_tokens']<50000


def test_presentation_preflight_and_postflight(monkeypatch):
    monkeypatch.setattr('agentic_rag.user_answer.presentation_input',lambda run: {'citations':[]})
    run={'run_id':'r','answer_language':'auto','presentation_language':'en','usage_complete':True,'token_usage':{'total_tokens':100}}
    calls=[]
    def factory():
        calls.append(1)
        class Provider:
            def complete(self,req):
                return mock_response(content='{}').model_copy(update={'usage':usage(20000)})
            def close(self): pass
        return Provider()
    refused=create_user_answer(run,factory,max_run_total_tokens=101)
    assert refused['reason']=='RUN_TOKEN_LIMIT' and not calls
    # Prompt admission succeeds; actual provider usage is authoritative even if it exceeds the projection.
    probe=create_user_answer(run,factory,max_run_total_tokens=100000)
    reserve=probe['prompt_token_reserve']
    calls.clear()
    overshoot=create_user_answer(run,factory,max_run_total_tokens=100+reserve+1)
    assert overshoot['reason']=='RUN_TOKEN_LIMIT_EXCEEDED' and calls
    assert overshoot['presentation_status']=='fallback'

def test_proactive_reserve_closes_before_hard_admission_failure():
    from agentic_rag.agent.assembly import published_dispatcher
    from agentic_rag.agent.models import EvidenceSettings
    from agentic_rag.agent.runtime import DocumentAgent
    selected=None
    for consumed in (12000,14000,16000,18000,20000,22000):
        class Model:
            def __init__(self): self.requests=[]
            def complete(self,req):
                self.requests.append(req)
                if len(self.requests)==1:
                    return mock_response(mock_call('read_document',{'document_id':'generic-id','start_line':1,'stop_line':3},'r')).model_copy(update={'usage':usage(consumed)})
                ids=[row['evidence_id'] for m in req.messages if m.role=='tool' for row in json.loads(m.content).get('evidence_receipts',[])]
                return mock_response(content=json.dumps({'answers':[{'text':'Guide example','evidence_ids':ids}]})).model_copy(update={'usage':usage(500)})
        model=Model()
        settings=AgentSettings(max_total_tokens=30000,evidence=EvidenceSettings(enabled=True))
        result=DocumentAgent(model,published_dispatcher(FixtureQuery()),settings,research_protocol='semantic-lite-v1').run('Explain guide')
        if result.finalized_from=='RESERVED_FOR_CLOSING':
            selected=(result,model);break
    assert selected is not None
    result,model=selected
    assert result.status=='completed' and result.stop_reason=='FINAL_ANSWER'
    assert model.requests[-1].tool_choice=='none' and not model.requests[-1].tools
    assert any(e.get('event')=='budget_reserved_for_closing' for e in result.trace)

def test_presentation_exact_total_boundary(monkeypatch):
    monkeypatch.setattr('agentic_rag.user_answer.presentation_input',lambda run: {'citations':[]})
    run={'run_id':'r','answer_language':'auto','presentation_language':'en','usage_complete':True,'token_usage':{'total_tokens':100}}
    class Provider:
        def complete(self,request):
            return mock_response(content='{}').model_copy(update={'usage':usage(10000)})
        def close(self): pass
    result=create_user_answer(run,Provider,max_run_total_tokens=10100)
    assert result['llm_attempts']==1 and result['reason']!='RUN_TOKEN_LIMIT_EXCEEDED'


def test_presentation_at_final_run_cap_does_not_call_provider(monkeypatch):
    monkeypatch.setattr('agentic_rag.user_answer.presentation_input', lambda run: {'citations':[]})
    run = {'run_id':'r','answer_language':'auto','presentation_language':'en',
           'usage_complete':True,'token_usage':{'total_tokens':62000}}
    calls = []
    def forbidden():
        calls.append(True)
        raise AssertionError('No request can be admitted at the Run cap')
    result = create_user_answer(run, forbidden, max_run_total_tokens=62000)
    assert result['reason'] == 'RUN_TOKEN_LIMIT' and not calls


def test_presentation_request_uses_configured_limits(monkeypatch):
    monkeypatch.setattr('agentic_rag.user_answer.presentation_input', lambda run: {'citations':[]})
    run = {'run_id':'r','answer_language':'auto','presentation_language':'en',
           'usage_complete':True,'token_usage':{'total_tokens':100}}
    seen = []
    class Provider:
        def complete(self, request):
            seen.append((request.max_output_tokens, request.timeout_seconds))
            return mock_response(content='{}')
        def close(self): pass
    create_user_answer(run, Provider, max_run_total_tokens=50000,
                       max_output_tokens=777, max_input_chars=1024, timeout_seconds=12)
    assert seen == [(777, 12)]
