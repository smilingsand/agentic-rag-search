import json
from tests.support.agent import mock_call
from agentic_rag.agent.evidence_acquisition import EvidenceAcquisition
from test_registration_diagnostics import binding
from test_read_failure_diagnostics import observed_query
from test_m6_user_presentation import MemoryRepository


def test_partial_receipt_does_not_suppress_find_guidance(monkeypatch):
    lines = ['# General guide'] + ['background'] * 282
    lines[44] = '**Scoring**: each paper has 100 points; 60 is passing.'
    lines[267] = '**Certificate**: pass all papers to qualify.'
    monkeypatch.setattr(MemoryRepository, 'text', '\n'.join(lines) + '\n')
    query = observed_query()
    get = query.repository.get_markdown
    query.repository.get_markdown = lambda doc: get(doc).model_copy(update={'line_count': len(lines)})
    dispatcher, ledger, _ = binding(query)
    state = EvidenceAcquisition()
    overview = mock_call('read_document', dict(document_id='generic-id', mode='overview', heading_query='Scoring Certificate'), 'o')
    result = dispatcher.dispatch(overview)
    state.observe(overview, result)
    assert json.loads(result.payload_json)['data']['matched_total'] == 0
    note = state.feedback(1, receipt_document_ids={'generic-id'})
    assert note and 'literal Find' in note.content and 'another range' in note.content
    page = mock_call('read_document', dict(document_id='generic-id', mode='lines', start_line=57, stop_line=283, max_lines=100), 'page')
    data = json.loads(dispatcher.dispatch(page).payload_json)['data']
    assert data['end_line'] <= 156 and data['has_more']
    ids = []
    for i, term in enumerate(('Scoring', 'Certificate')):
        call = mock_call('find_in_document', dict(document_id='generic-id', query=term), 'f' + str(i))
        result = ledger.decorate(call, dispatcher.dispatch(call), max_payload_chars=12000)
        ids.extend(row['evidence_id'] for row in json.loads(result.payload_json)['evidence_receipts'])
    assert len(ids) == len(set(ids)) == 2
    ledger.validate_all()


def test_synthetic_split_answer_runtime_finds_both_passages(monkeypatch):
    from agentic_rag.agent.assembly import published_dispatcher
    from tests.support.agent import mock_response
    from agentic_rag.agent.models import AgentSettings, EvidenceSettings
    from agentic_rag.agent.runtime import DocumentAgent
    from agentic_rag.llm.chat import ChatTokenUsage
    lines = ['# General guide'] + ['background'] * 282
    lines[44] = '**Scoring**: each paper has 100 points; 60 is passing.'
    lines[267] = '**Certificate**: pass all papers to qualify.'
    monkeypatch.setattr(MemoryRepository, 'text', '\n'.join(lines) + '\n')
    query = observed_query(); get = query.repository.get_markdown
    query.repository.get_markdown = lambda doc: get(doc).model_copy(update={'line_count': len(lines)})
    class Planner:
        calls = 0
        ids = []
        def complete(self, request):
            self.calls += 1
            if self.calls == 1:
                response = mock_response(mock_call('search_documents', {'query': 'guide'}, 'search'))
            elif self.calls == 2:
                response = mock_response(mock_call('read_document', {'document_id': 'generic-id', 'mode': 'overview', 'heading_query': 'Scoring Certificate'}, 'overview'))
            elif self.calls == 3:
                assert any('Prefer literal Find' in (m.content or '') for m in request.messages if m.role == 'system')
                response = mock_response(mock_call('find_in_document', {'document_id': 'generic-id', 'query': 'Scoring'}, 'first'))
            elif self.calls == 4:
                response = mock_response(mock_call('find_in_document', {'document_id': 'generic-id', 'query': 'Certificate'}, 'second'))
            else:
                self.ids = [row['evidence_id'] for m in request.messages if m.role == 'tool' for row in json.loads(m.content).get('evidence_receipts', [])]
                assert len(set(self.ids)) == 2
                response = mock_response(content=json.dumps({'answers': [
                    {'text': 'Each paper has 100 points; 60 is passing.', 'evidence_ids': [self.ids[0]]},
                    {'text': 'Pass all papers to qualify for a certificate.', 'evidence_ids': [self.ids[1]]}]}))
            return response.model_copy(update={'usage': ChatTokenUsage(prompt_tokens=200, completion_tokens=100, total_tokens=300)})
    planner = Planner()
    limits = AgentSettings(max_total_tokens=30000, max_run_total_tokens=50000, max_wall_time_seconds=600, evidence=EvidenceSettings(enabled=True))
    run = DocumentAgent(planner, published_dispatcher(query), limits, research_protocol='semantic-lite-v1').run('What are the scoring and certificate requirements?')
    assert run.status == 'completed' and run.stop_reason == 'FINAL_ANSWER', run.stop_reason
    assert planner.calls == 5 and run.evidence_report['ledger']['item_count'] == 2
    assert run.retrieval_statistics['budget_package']['initial']['max_llm_rounds'] == 10
