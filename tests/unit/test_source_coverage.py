import json
from types import SimpleNamespace as NS

from agentic_rag.agent.evidence_acquisition import SourceCoverage
from tests.support.agent import mock_call


def setup_coverage(monkeypatch, question, titles):
    import agentic_rag.agent.dispatcher as dispatcher_module
    import agentic_rag.tools.search as search_module
    import agentic_rag.repository.published as repository_module
    from contextlib import nullcontext
    scope=NS(kb_id='kb',publication_id='pub',generation_id='gen',session_id='session',manifest_sha256='hash')
    class Repo:
        _scope=scope
        def query_operation(self): return nullcontext()
        def get_document(self, doc_id):
            return NS(document_reference=NS(document_id=doc_id,title=titles[doc_id],published=scope))
    class Search: pass
    class Dispatcher:
        def _validate_delivery(self,call,data): pass
    monkeypatch.setattr(dispatcher_module,'ToolDispatcher',Dispatcher)
    monkeypatch.setattr(search_module,'SearchDocumentsTool',Search)
    monkeypatch.setattr(repository_module,'PublishedDocumentRepository',Repo)
    search=Search();search.repository=Repo();dispatcher=Dispatcher();dispatcher._tools={'search_documents':search}
    coverage=SourceCoverage(question,dispatcher)
    data=dict(result_kind='candidate_documents',results=[dict(document_id=k,title=v) for k,v in titles.items()])
    result=NS(status='success',executed=True,reused=False,output_limited=False,payload_json=json.dumps(dict(ok=True,data=data)))
    coverage.observe(mock_call('search_documents',dict(query='example'),'s'),result)
    def ledger(*ids):
        return NS(items={i:NS(reference=NS(document_reference=NS(document_id=i,published=scope))) for i in ids})
    return coverage,ledger


def test_day_range_partial_and_ephemeral_guidance(monkeypatch):
    coverage,ledger=setup_coverage(monkeypatch,'Summarize Day2Day5', {str(i):f'Day{i} notes' for i in range(2,6)})
    rows=coverage.snapshot(ledger('2','5'))
    assert [x['state'] for x in rows]==['verified_source_receipt','discovered_unread','discovered_unread','verified_source_receipt']
    prompt=coverage.feedback(ledger('2','5')).content
    assert 'Day3' in prompt and 'Day4' in prompt and 'not evidence' in prompt and 'not verified' in prompt
    assert coverage.feedback(ledger('2','5')) is None
    assert all(x['state']=='verified_source_receipt' for x in coverage.snapshot(ledger('2','3','4','5')))


def test_names_and_ambiguous_requests(monkeypatch):
    coverage,ledger=setup_coverage(monkeypatch,'Compare Bitcoin and Ethereum', {'a':'Bitcoin guide','b':'Ethereum guide'})
    assert all(x['state']=='verified_source_receipt' for x in coverage.snapshot(ledger('a','b')))
    assert coverage.feedback(ledger('a','b')) is None
    for q in ('What happened on day 3?', 'Compare 2 and 5', 'Bitcoin overview'):
        assert SourceCoverage(q,None).targets==[]
    coverage,ledger=setup_coverage(monkeypatch,'Day2-Day5', {'a':'Day2 one','b':'Day2 two'})
    assert coverage.snapshot(ledger('a'))[0]['state']=='candidate_missing'

def test_wrong_scope_and_unverified_results_are_not_counted(monkeypatch):
    coverage,ledger=setup_coverage(monkeypatch,'Day2-Day5', {'2':'Day2 notes'})
    other=NS(kb_id='other',publication_id='pub',generation_id='gen',session_id='session',manifest_sha256='hash')
    foreign=NS(items={'x':NS(reference=NS(document_reference=NS(document_id='2',published=other)))})
    assert coverage.snapshot(foreign)[0]['state']=='discovered_unread'
    coverage.candidates.clear()
    result=NS(status='error',executed=True,reused=False,output_limited=False,payload_json='{}')
    coverage.observe(mock_call('search_documents',dict(query='x'),'bad'),result)
    assert coverage.snapshot(ledger())[0]['state']=='candidate_missing'


def test_status_guidance_reports_all_targets_and_never_claims_absence(monkeypatch):
    coverage, ledger = setup_coverage(monkeypatch, 'Day2-Day5', {str(i): f'Day{i} notes' for i in range(2, 6)})
    text = coverage.status_guidance(ledger('2', '5')).content
    assert all(f'Day{i}' in text for i in range(2, 6))
    assert text.count('verified_source_receipt') == 2
    assert text.count('discovered_unread') >= 2
    assert 'not absent from the KB' in text
    assert all(row['state'] == 'verified_source_receipt' for row in coverage.snapshot(ledger('2','3','4','5')))
