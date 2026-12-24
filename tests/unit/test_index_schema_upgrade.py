"""Older indexes and extraction results stay usable until the next publication."""
from types import SimpleNamespace

import httpx
import pytest

from agentic_rag.indexing import generation_http
from agentic_rag.ingestion import parsers
from agentic_rag.publication import pending_workflow
from agentic_rag.registry.pending import current_snapshot
from test_default_production_cli import default_cli  # noqa: F401
from test_failure_recovery import kb  # noqa: F401
from test_m2_a_publication import forbid_network  # noqa: F401
from test_r2a8_production_pending import http_state  # noqa: F401
from test_r2a8_production_registry import production  # noqa: F401


@pytest.fixture(autouse=True)
def query_uses_the_same_fake_cluster(kb, monkeypatch):  # noqa: F811
    """Query adapters open their own client; route it to the test transport."""
    client = lambda *args, **kwargs: httpx.Client(*args, **{**kwargs, 'transport': kb.transport})
    monkeypatch.setattr(generation_http, 'httpx', SimpleNamespace(**{**vars(httpx), 'Client': client}))


def active(kb):
    head = kb.pub.get_head('demo')
    manifest = kb.pub.get_manifest('demo', head.active_publication_id)
    return manifest, kb.state['indices'][manifest.generation.physical_index_name]


def search(kb, query):
    app = kb.open()
    try:
        found = app.execute({'action': 'search', 'query': query, 'top_k': 20}).model_dump(mode='json')
        return {hit['document_reference']['source_path'] for hit in found['results']}
    finally:
        app.close()


def test_s1_index_stays_searchable_and_next_publication_uses_s2(kb, monkeypatch):  # noqa: F811
    with monkeypatch.context() as patch:
        patch.setattr(pending_workflow, 'INDEX_SCHEMA', 's1')
        assert kb.insert(kb.write('old.md', 'alpha old'))['status'] == 'activated'
    manifest, index = active(kb)
    assert manifest.definition.schema_version == 's1' and 'fields' not in index['mappings']['properties']['text']
    assert search(kb, 'alpha') == {'old.md'}
    result = kb.insert(kb.write('new.md', 'alpha new'))
    assert result['status'] == 'activated', result
    manifest, index = active(kb)
    assert manifest.definition.schema_version == 's2' and index['mappings']['properties']['text']['fields']['cjk']['analyzer'] == 'cjk'
    assert search(kb, 'alpha') == {'old.md', 'new.md'}
    assert len(kb.state['indices']) == 2  # two mapping versions, two index name prefixes
    assert kb.drop()['status'] == 'deleted' and not kb.state['indices']


def test_updating_the_same_file_applies_the_new_extraction(kb, monkeypatch):  # noqa: F811
    page = kb.write('page.html', '<h1>Plans</h1><table><tr><td>10</td><td>25GB</td></tr></table>')
    with monkeypatch.context() as patch:
        patch.setitem(parsers.LOCAL_PROCESSORS, 'html-text', ('native-html-text', '1'))
        patch.setattr(parsers, 'extract_html', lambda source: b'Plans\n1025GB\n')
        assert kb.insert(page)['status'] == 'activated'
    before = current_snapshot(kb.pub, 'demo').documents[0]
    # A later batch keeps the untouched document exactly as it was processed.
    assert kb.insert(kb.write('other.md', 'other'))['status'] == 'activated'
    kept = next(d for d in current_snapshot(kb.pub, 'demo').documents if d['document_id'] == before['document_id'])
    assert kept['revision_id'] == before['revision_id']
    result = kb.insert(page, action='update')
    assert result['status'] == 'activated', result
    after = next(d for d in current_snapshot(kb.pub, 'demo').documents if d['document_id'] == before['document_id'])
    assert after['version_id'] == before['version_id'] and after['revision_id'] != before['revision_id']
    _, index = active(kb)
    assert '# Plans\n10 | 25GB\n' in {doc['text'] for doc in index['docs'].values()}
