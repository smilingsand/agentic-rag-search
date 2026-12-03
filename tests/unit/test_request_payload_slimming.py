import json
from tests.support.agent import mock_call
from agentic_rag.agent.history_window import compact_consumed_searches
from agentic_rag.agent.receipt_presentation import ReceiptPresentation
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.token_budget import prompt_components
from agentic_rag.llm.chat import ChatRequest, Message
from test_find_receipt_packing import setup_page
from test_registration_diagnostics import offline


def test_consumed_search_keeps_candidates_and_latest():
    safe = SafeData()
    call = mock_call('search_documents', {'query': 'mixed'}, 's')
    latest = mock_call('read_document', {'document_id': 'doc'}, 'r')
    payload = {'ok': True, 'data': {'result_kind': 'candidate_documents', 'total': 1, 'results': [{'document_id': 'doc', 'title': 'title', 'rank': 1, 'snippet': 'preview ' * 300, 'snippet_source': 'classification_preview'}]}}
    messages = [Message(role='system', content='policy'), Message(role='user', content='question'), Message(role='assistant', tool_calls=[call]), Message(role='tool', tool_call_id='s', content=safe.json(payload)), Message(role='assistant', tool_calls=[latest]), Message(role='tool', tool_call_id='r', content='{"ok":true}')]
    compact = compact_consumed_searches(messages, safe)
    assert json.loads(compact[3].content)['data']['results'][0] == {'document_id': 'doc', 'title': 'title', 'rank': 1}
    assert compact[-2:] == messages[-2:] and messages[3].content == safe.json(payload)
    before, after = (prompt_components(ChatRequest(messages=x)) for x in (messages, compact))
    print('synthetic history wire/reserve:', before['prompt_wire_bytes'], after['prompt_wire_bytes'], before['prompt_token_reserve'], after['prompt_token_reserve'])
    assert after['prompt_token_reserve'] < before['prompt_token_reserve']


def test_find_presentation_preserves_cursor_and_verified_content(monkeypatch):
    d, ledger, events = setup_page(monkeypatch, 'needle needle \u4e2d\u6587 \U0001f600\nneedle two\nneedle four\n')
    args = {'document_id': 'generic-id', 'query': 'needle', 'context_lines': 0, 'max_matches': 3}
    call = mock_call('find_in_document', args, 'find')
    verified = ledger.decorate(call, d.dispatch(call), max_payload_chars=12000)
    before = json.loads(verified.payload_json)
    assert len(before['data']['matches']) == 3 and len(before['evidence_receipts']) == 2
    presenter = ReceiptPresentation(safe=ledger.safe, record=events.append)
    presenter.begin()
    result = presenter.present(call, verified, max_payload_chars=12000, ledger_before=0, ledger_after=len(ledger.items), request_id='test', compact_find=True)
    after = json.loads(result.payload_json)
    assert after['data']['matches'] == before['data']['matches']
    assert after['data']['next_cursor'] == before['data']['next_cursor']
    assert [r['evidence_id'] for r in after['evidence_receipts']] == [r['evidence_id'] for r in before['evidence_receipts']]
    assert all('published' not in r for r in after['evidence_receipts'])
    assert len(result.payload_json) <= 12000
    print('synthetic find wire bytes:', len(verified.payload_json.encode()), len(result.payload_json.encode()))
    assert len(result.payload_json.encode()) < len(verified.payload_json.encode())
    ledger.validate_all()
    following = d.dispatch(mock_call('find_in_document', dict(args, cursor=after['data']['next_cursor']), 'next'))
    assert following.status == 'success'
