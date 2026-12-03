import json
import pytest
from tests.support.agent import mock_call
from agentic_rag.agent.evidence_models import EvidenceError
from test_registration_diagnostics import binding, offline
from test_m6_user_presentation import FixtureQuery, MemoryRepository


def setup_page(monkeypatch, text):
    monkeypatch.setattr(MemoryRepository, 'text', text)
    q = FixtureQuery()
    get = q.repository.get_markdown
    q.repository.get_markdown = lambda doc: get(doc).model_copy(update={'line_count': len(text.splitlines())})
    return binding(q)


def test_overflow_paginates_and_binds_version(monkeypatch):
    d, ledger, _ = setup_page(monkeypatch, ''.join(f'needle \u4e2d\u6587\U0001f600 {i}' + 'x' * 500 + '\n' for i in range(6)))
    args = dict(document_id='generic-id', query='needle', context_lines=0, max_matches=6)
    call = mock_call('find_in_document', args, 'first')
    raw = d.dispatch(call)
    original = json.loads(raw.payload_json)['data']['matches']
    cap = len(raw.payload_json) + 1
    result = ledger.decorate(call, raw, max_payload_chars=cap)
    body = json.loads(result.payload_json)
    assert len(result.payload_json) <= cap and body['evidence_receipts']
    count = len(body['data']['matches'])
    assert 0 < count < 6 and body['data']['matches'] == original[:count]
    cursor = body['data']['next_cursor']
    assert cursor['match_offset'] == count and cursor['expected_reference'] == body['data']['document_reference']
    following = d.dispatch(mock_call('find_in_document', dict(args, cursor=cursor), 'next'))
    assert json.loads(following.payload_json)['data']['matches'] == original[count:]
    cursor['expected_reference']['published']['publication_id'] = 'forged'
    assert d.dispatch(mock_call('find_in_document', dict(args, cursor=cursor), 'bad')).status != 'success'


def test_invalid_omitted_match_cannot_be_hidden(monkeypatch):
    d, ledger, _ = setup_page(monkeypatch, 'needle one\nneedle two\nneedle three\n')
    call = mock_call('find_in_document', dict(document_id='generic-id', query='needle', context_lines=0), 'bad')
    raw = d.dispatch(call); body = json.loads(raw.payload_json)
    body['data']['matches'][-1]['context_text'] = 'forged'
    raw = raw.model_copy(update={'payload_json': json.dumps(body)})
    with pytest.raises(EvidenceError):
        ledger.decorate(call, raw, max_payload_chars=len(raw.payload_json)+1)
    assert not ledger.items


def test_duplicate_context_and_exact_threshold(monkeypatch):
    d, ledger, _ = setup_page(monkeypatch, 'needle needle needle\n')
    call = mock_call('find_in_document', dict(document_id='generic-id', query='needle', context_lines=0), 'same')
    raw = d.dispatch(call)
    full = ledger.decorate(call, raw, max_payload_chars=12000)
    assert len(json.loads(full.payload_json)['evidence_receipts']) == 1
    d, other, _ = setup_page(monkeypatch, 'needle needle needle\n')
    exact = other.decorate(call, d.dispatch(call), max_payload_chars=len(full.payload_json))
    assert len(json.loads(exact.payload_json)['data']['matches']) == 3



def test_no_complete_receipt_fits_returns_bounded_guidance(monkeypatch):
    from agentic_rag.agent.receipt_presentation import ReceiptPresentation
    d, ledger, events = setup_page(monkeypatch, ''.join('needle ' + 'x' * 500 + '\n' for _ in range(6)))
    presenter = ReceiptPresentation(safe=ledger.safe, record=events.append)
    ledger.record = presenter.ledger_event
    call = mock_call('find_in_document', dict(document_id='generic-id', query='needle', context_lines=0), 'large')
    raw = d.dispatch(call)
    presenter.begin()
    result = ledger.decorate(call, raw, max_payload_chars=1200)
    result = presenter.present(call, result, max_payload_chars=1200, ledger_before=0, ledger_after=len(ledger.items), request_id='synthetic')
    body = json.loads(result.payload_json)
    assert body['reason'] == 'EVIDENCE_RECEIPT_PAYLOAD_LIMIT'
    assert body['evidence_receipts'] == [] and not ledger.items
    assert 'read_document mode=lines' in body['recovery_hint'] and len(result.payload_json) <= 1200
