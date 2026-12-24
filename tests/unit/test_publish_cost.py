"""Publishing cost stays linear, while every complete check around a publication remains."""

import pytest

from agentic_rag.indexing import generation_http
from agentic_rag.ingestion import pending_c
from agentic_rag.registry.pending import PendingService
from test_default_production_cli import default_cli  # noqa: F401
from test_failure_recovery import kb  # noqa: F401
from test_m2_a_publication import forbid_network  # noqa: F401
from test_r2a8_production_pending import http_state  # noqa: F401
from test_r2a8_production_registry import production  # noqa: F401


def files(kb, count, prefix='f'):  # noqa: F811
    return [kb.write(f'{prefix}{n}.md', f'# {prefix} {n}') for n in range(count)]


def searches(kb, monkeypatch, change=lambda body, reply: reply):  # noqa: F811
    """Record every readback request and optionally alter the reply."""
    seen, original = [], generation_http.M3AOpenSearch._send

    def send(self, method, path, **kwargs):
        reply = original(self, method, path, **kwargs)
        if path.endswith('/_search'):
            seen.append(kwargs['body'])
            return change(kwargs['body'], reply)
        return reply
    monkeypatch.setattr(generation_http.M3AOpenSearch, '_send', send)
    return seen


def test_readback_is_paged_and_complete(kb, monkeypatch):  # noqa: F811
    monkeypatch.setattr(generation_http, 'MAX_BULK_DOCUMENTS', 2)
    seen = searches(kb, monkeypatch)
    assert kb.insert(*files(kb, 5))['status'] == 'activated'
    first = [body for body in seen if 'search_after' not in body]
    assert len(seen) == 3 * len(first) and all(body['size'] <= 2 for body in seen)
    assert len(kb.names()) == 5


@pytest.mark.parametrize('fault', ['missing', 'repeated', 'total', 'changed'])
def test_a_wrong_later_page_blocks_the_publication(kb, monkeypatch, fault):  # noqa: F811
    monkeypatch.setattr(generation_http, 'MAX_BULK_DOCUMENTS', 2)

    def change(body, reply):
        hits = reply['hits']
        if 'search_after' in body:
            if fault == 'missing':
                hits['hits'] = hits['hits'][:-1]
            elif fault == 'total':
                hits['total']['value'] += 1
            elif fault == 'changed':
                hits['hits'][0]['_source'] = {**hits['hits'][0]['_source'], 'text': 'other'}
            else:
                hits['hits'] = [dict(hits['hits'][0]) for _ in hits['hits']]
        return reply
    searches(kb, monkeypatch, change)
    result = kb.insert(*files(kb, 4))
    assert result['status'] == 'failed' and result['stage'] == 'build' and result['released'] is True
    assert kb.pub.get_head('demo').active_publication_id is None


def test_more_bulk_requests_do_not_repeat_the_candidate_check(kb, monkeypatch):  # noqa: F811
    calls, original = [], generation_http.materialize
    monkeypatch.setattr(generation_http, 'materialize', lambda *a, **k: (calls.append(1), original(*a, **k))[1])
    counts = []
    for limit, prefix in ((500, 'a'), (1, 'b')):
        monkeypatch.setattr(generation_http, 'MAX_BULK_DOCUMENTS', limit)
        calls.clear()
        kb.state['bulk_sizes'].clear()
        assert kb.insert(*files(kb, 3, prefix))['status'] == 'activated'
        counts.append((len(calls), len(kb.state['bulk_sizes'])))
    assert counts[0][0] == counts[1][0] and counts[0][1] == 1 and counts[1][1] == 6


def test_write_rejects_documents_that_differ_from_the_candidate(kb, monkeypatch):  # noqa: F811
    from agentic_rag.publication import pending_workflow
    original = pending_workflow._materialize

    def altered(manifest, store):
        documents = original(manifest, store)
        next(iter(documents.values()))['text'] = 'not registered'
        return documents
    monkeypatch.setattr(pending_workflow, '_materialize', altered)
    result = kb.insert(*files(kb, 1))
    assert result['status'] == 'failed' and not kb.state['bulk_sizes']


def test_preparation_checks_each_item_a_fixed_number_of_times(kb, monkeypatch):  # noqa: F811
    calls, original = [], pending_c._validate_change
    monkeypatch.setattr(pending_c, '_validate_change', lambda *a, **k: (calls.append(1), original(*a, **k))[1])
    counts = []
    for size, prefix in ((3, 'a'), (6, 'b')):
        calls.clear()
        assert kb.insert(*files(kb, size, prefix))['status'] == 'activated'
        counts.append(len(calls))
    assert counts[1] <= 2 * counts[0]


def test_a_changed_sibling_item_is_still_refused_before_the_freeze(kb, monkeypatch):  # noqa: F811
    """Per-file steps look at one item; the complete check still guards the publication."""
    original, seen = pending_c.PendingCPreparation.parse_item, []

    def parse(self, pin):
        original(self, pin)
        seen.append(pin)
        if len(seen) == 2:
            with kb.pub.registry.connection() as db:  # locator metadata is mutable
                db.execute('UPDATE documents SET source_locator=? WHERE kb_id=? AND document_id=?',
                           ('renamed.md', pin.kb_id, seen[0].document_id))
    monkeypatch.setattr(pending_c.PendingCPreparation, 'parse_item', parse)
    result = kb.insert(*files(kb, 2))
    assert result['status'] == 'failed' and kb.pub.get_head('demo').active_publication_id is None


@pytest.mark.parametrize('count,minutes', [(1, 60), (60, 60), (100, 100)])
def test_large_batches_get_a_longer_window(kb, count, minutes):  # noqa: F811
    changes = [dict(action='insert', name=f'{n}.md', source_sha256='a' * 64, processing_profile='markdown')
               for n in range(count)]
    cs = kb.prep.pending.register('demo', expected_head=kb.pub.get_head('demo'), changes=changes)
    with kb.pub.registry.connection() as db:
        start, end = db.execute('SELECT created_at_us,expires_at_us FROM change_sets WHERE change_set_id=?', (cs,)).fetchone()
    assert type(kb.prep.pending) is PendingService and end - start == minutes * 60_000_000
