import json
import pytest
from tests.support.agent import mock_call
from agentic_rag.agent.history_window import HistoryWindow
from agentic_rag.agent.receipt_presentation import ReceiptPresentation
from agentic_rag.agent.safety import SafeData
from agentic_rag.llm.chat import Message
from test_read_presentation import setup_query, offline


def present(presenter, call, result, cap=12000):
    presenter.begin()
    return presenter.present(call, result, max_payload_chars=cap, ledger_before=0,
                             ledger_after=0, request_id='synthetic')


@pytest.mark.parametrize('lines', [139, 189])
def test_short_headingless_overview_gives_real_bounded_next_step(monkeypatch, lines):
    q, d, ledger = setup_query(monkeypatch, 'body text\n' * lines)
    call = mock_call('read_document', {'document_id': 'generic-id', 'mode': 'overview'}, 'overview')
    raw = d.dispatch(call)
    verified = ledger.decorate(call, raw, max_payload_chars=12000)
    shown = present(ReceiptPresentation(safe=ledger.safe, record=lambda _: None), call, verified)
    data = json.loads(shown.payload_json)
    assert data['data']['total_lines'] == lines and data['data']['headings'] == []
    assert 'start_line=1, stop_line=100' in data['navigation_hint']
    request, error = d.prepare(mock_call('read_document', {'document_id': 'generic-id', 'mode': 'lines', 'start_line': 1, 'stop_line': 100}, 'next'))
    assert error is None and request.stop_line <= lines
    assert ledger.items == {} and not data.get('evidence_receipts')
    print('overview metadata bytes:', len(raw.payload_json.encode()), len(shown.payload_json.encode()))
    assert present(ReceiptPresentation(safe=ledger.safe, record=lambda _: None), call, verified, len(verified.payload_json)).payload_json == verified.payload_json


@pytest.mark.parametrize('text', ['body\n'*201, '# Heading\n'+'body\n'*138, ''])
def test_long_headed_and_empty_overviews_unchanged(monkeypatch, text):
    q, d, ledger = setup_query(monkeypatch, text)
    call = mock_call('read_document', {'document_id': 'generic-id', 'mode': 'overview'}, 'overview')
    raw = d.dispatch(call)
    verified = ledger.decorate(call, raw, max_payload_chars=12000)
    shown = present(ReceiptPresentation(safe=ledger.safe, record=lambda _: None), call, verified)
    assert shown.payload_json == verified.payload_json and not ledger.items


@pytest.mark.parametrize('value', [None, -1, 0, True, '139'])
def test_invalid_line_count_has_no_guidance(monkeypatch, value):
    q, d, ledger = setup_query(monkeypatch, 'body\n'*139)
    call = mock_call('read_document', {'document_id': 'generic-id', 'mode': 'overview'}, 'overview')
    raw = d.dispatch(call)
    payload = json.loads(raw.payload_json)
    payload['data']['total_lines'] = value
    raw = raw.model_copy(update={'payload_json': json.dumps(payload)})
    shown = present(ReceiptPresentation(safe=ledger.safe, record=lambda _: None), call, raw)
    assert shown.payload_json == raw.payload_json


def test_archive_keeps_all_search_candidates_including_seventh():
    from test_history_window import ledger_for, tools_round
    from test_m6_user_presentation import FixtureQuery
    _, ledger = ledger_for(FixtureQuery())
    safe = SafeData(); window = HistoryWindow(ledger, safe)
    rows = [dict(document_id='doc-'+str(i), title='title '+str(i)) for i in range(1, 9)]
    old = tools_round(mock_call('search_documents', {'query': 'q'}, 'search'),
                      {'ok': True, 'data': {'results': rows, 'padding': 'x'*5000}})
    recent = tools_round(mock_call('read_document', {'document_id': 'doc-7'}, 'read'), {'ok': True, 'data': {}})
    messages = [Message(role='system', content='policy'), Message(role='user', content='question')] + old + recent
    result, stats = window.compact(messages, ledger, {}, max_chars=16000)
    assert stats['changed'] and json.loads(result[2].content)['candidates'] == rows
    assert result[-2:] == recent and [m.tool_call_id for m in result if m.role == 'tool'] == ['read']


def test_archive_refuses_when_all_candidates_cannot_fit():
    from test_history_window import ledger_for, tools_round
    from test_m6_user_presentation import FixtureQuery
    _, ledger = ledger_for(FixtureQuery())
    window = HistoryWindow(ledger, SafeData())
    rows = [dict(document_id='doc-'+str(i), title='title '+str(i)) for i in range(30)]
    old = tools_round(mock_call('search_documents', {'query': 'q'}, 'search'), {'ok': True, 'data': {'results': rows}})
    recent = tools_round(mock_call('read_document', {'document_id': 'doc-7'}, 'read'), {'ok': True, 'data': {}})
    messages = [Message(role='system', content='policy'), Message(role='user', content='question')] + old + recent
    result, stats = window.compact(messages, ledger, {}, max_chars=400)
    assert result is messages and not stats['changed']
