import json
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.budget_package import BudgetPackage
from agentic_rag.agent.models import EvidenceSettings, ToolResult, load_agent_settings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.llm.chat import ChatTokenUsage
from test_m6_user_presentation import MemoryRepository
from test_read_failure_diagnostics import observed_query


def receipts(request):
    ids = []
    for message in request.messages:
        if message.role != 'tool':
            continue
        data = json.loads(message.content)
        ids.extend(x['evidence_id'] for x in data.get('evidence_receipts', []))
    return list(dict.fromkeys(ids))


def test_multiple_questions_execute_distinct_finds_before_final(monkeypatch):
    monkeypatch.setattr(MemoryRepository, 'text', 'courses: alpha and beta\nscore: 100 total, 60 pass\nvalidity: four years\n')
    query = observed_query()
    class Model:
        def __init__(self): self.calls = 0
        def complete(self, request):
            self.calls += 1
            if self.calls == 1:
                response = mock_response(mock_call('find_in_document', {'document_id':'generic-id','query':'courses'}, 'f1'))
            elif self.calls == 2:
                response = mock_response(mock_call('find_in_document', {'document_id':'generic-id','query':'score'}, 'f2'))
            else:
                response = mock_response(content=json.dumps({'answers':[{'text':'alpha, beta; 100 total, 60 pass', 'evidence_ids':receipts(request)}]}))
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=100,completion_tokens=100,total_tokens=200)})
    cfg = load_agent_settings().model_copy(update={'evidence':EvidenceSettings(enabled=True)})
    model = Model()
    run = DocumentAgent(model, published_dispatcher(query), cfg, research_protocol='semantic-lite-v1').run('Which courses? What score?')
    assert run.status == 'completed', (run.stop_reason, run.errors)
    assert run.executed_tool_calls == 2 and model.calls == 3
    assert len(run.evidence_report['goals']) == 2
    assert not any(e.get('event') == 'research_goal_nudge' for e in run.trace)
    assert run.known_total_tokens == 600


def test_find_cursor_package_requires_new_verified_receipt():
    cfg = load_agent_settings(); package = BudgetPackage(cfg, enabled=True)
    package.observe_search({'result_kind':'candidate_documents','results':[{'document_id':'d'}]}, question='guide', query='guide')
    call = mock_call('find_in_document', {'document_id':'d','query':'needle'}, 'f')
    result = ToolResult(call_id='f', name='find_in_document', status='success', executed=True,
        validation_status='valid', payload_json=json.dumps({'data':{'has_more':True,'next_cursor':{'match_offset':1}}}))
    package.observe(call, result, receipt_count=1, previous_receipt_count=0, trusted=False)
    assert package.decide(cfg, receipt_count=1, reserve_ok=True, healthy=True) == cfg
    package.observe(call, result, receipt_count=1, previous_receipt_count=0, trusted=True)
    extended = package.decide(cfg, receipt_count=1, reserve_ok=True, healthy=True)
    assert extended.max_total_tokens == cfg.budget_packages.packages[0].max_total_tokens
    assert package.events[-1]['reason'] == 'VERIFIED_FIND_CURSOR'
    package.observe(call, result, receipt_count=1, previous_receipt_count=1, trusted=True)
    assert package.decide(extended, receipt_count=1, reserve_ok=True, healthy=True) == extended


def test_goal_status_is_bounded_to_original_goals_and_existing_receipts():
    from types import SimpleNamespace
    import pytest
    from agentic_rag.agent.evidence_models import EvidenceError
    from agentic_rag.agent.lite_runtime import ResearchLiteState
    ledger = SimpleNamespace(items={'ev_one':object()}, run_id='synthetic')
    state = ResearchLiteState('First? Second?', ledger, EvidenceSettings(enabled=True), record=lambda event: None, max_answer_chars=8000)
    state.handle_research_content(json.dumps({'goal_states':[{'id':'G1','status':'SUPPORTED','evidence_ids':['ev_one']}, {'id':'G2','status':'SUPPORTED','evidence_ids':['ev_one']}]}))
    assert state.goals['G1']['evidence_ids'] == state.goals['G2']['evidence_ids'] == ['ev_one']
    for row in ({'id':'G3','status':'PENDING','evidence_ids':[]}, {'id':'G1','status':'SUPPORTED','evidence_ids':['ev_fake']}):
        with pytest.raises(EvidenceError): state.handle_research_content(json.dumps({'goal_states':[row]}))


def test_new_find_receipt_and_unread_range_are_verified_opportunity():
    from types import SimpleNamespace as N
    cfg = load_agent_settings(); package = BudgetPackage(cfg, enabled=True)
    package.observe_search({'result_kind':'candidate_documents','results':[{'document_id':'d'}]}, question='guide', query='guide')
    call = mock_call('find_in_document', {'document_id':'d','query':'needle'}, 'f')
    result = ToolResult(call_id='f', name='find_in_document', status='success', executed=True,
        validation_status='valid', payload_json=json.dumps({'data':{'has_more':False,'total_lines':283}}))
    item = N(reference=N(position=N(start_line=57,end_line=156), document_reference=N(document_id='d')))
    ledger = N(items={'ev_one':item})
    package.observe(call, result, receipt_count=1, previous_receipt_count=0, trusted=True, ledger=ledger)
    extended = package.decide(cfg, receipt_count=1, reserve_ok=True, healthy=True)
    assert extended.max_total_tokens == cfg.budget_packages.packages[0].max_total_tokens
    assert package.events[-1]['reason'] == 'VERIFIED_FIND_UNREAD_RANGE'
