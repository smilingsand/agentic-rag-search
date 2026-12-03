"""Default ChangeSet KB discovery and query via isolated Registry and mock HTTP."""
import json
from io import StringIO
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry.pending import current_snapshot
from agentic_rag import kb_catalog
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state, prepare


@pytest.fixture(autouse=True)
def forbid_outbound(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError('Outbound HTTP and connections are forbidden')
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)


@pytest.fixture
def default_kb(production, http_state, monkeypatch):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    workflow = PendingPublicationWorkflow(prep)
    pin = prepare(workflow, parent, 'guide.md', b'# Guide\nneedle one\nneedle two\n')
    workflow.build(pin); workflow.publish(pin)
    from agentic_rag.kb_lifecycle import create_kb
    from agentic_rag.indexing.pending_candidate import build_candidate_spec
    from agentic_rag.publication.manifest import digest
    create_kb(pub.registry, pub.store, kb_id='other', namespace=marker['namespace'])
    data = b'# Other\nseparate document\n'
    path = parent/'other.md'; path.write_bytes(data)
    cs = prep.pending.register('other', expected_head=pub.get_head('other'), changes=[dict(action='insert', name='other.md', source_sha256=digest(data), processing_profile='markdown')])
    prep.enable('other', cs)
    prep.parse_item(prep.capture_source(prep.work_item('other', cs, 'other.md'), path))
    other = workflow.prepare('other', cs, build_candidate_spec(prep, 'other', cs))
    workflow.build(other); workflow.publish(other)
    backend.close()
    create_kb(pub.registry, pub.store, kb_id='empty', namespace=marker['namespace'])
    monkeypatch.delenv('RAG_KB_CATALOG', raising=False)
    monkeypatch.setattr(kb_catalog, 'runtime_value', lambda _: None)
    monkeypatch.setattr(kb_catalog, 'DEFAULT_CATALOG', parent/'absent.json')
    monkeypatch.setattr('agentic_rag.production_default._runtime', lambda: {'root': prep.store.root, 'cluster_uuid': marker['cluster_uuid'], 'url': 'http://127.0.0.1:9200'})
    # Patch the OpenSearch module's local client only: TestClient remains intact.
    original = httpx.Client
    def client(*args, **kwargs):
        if kwargs.get('transport') is None:
            kwargs['transport'] = transport
        return original(*args, **kwargs)
    import agentic_rag.indexing.generation_http as m3
    monkeypatch.setattr(m3, 'httpx', SimpleNamespace(**{**vars(httpx), 'Client': client}))
    doc = current_snapshot(pub, 'demo').documents[0]['document_id']
    return parent, marker, pub, state, doc


def fake_factory(doc):
    from test_m6_a_research import Planner
    from test_m6_user_presentation import Presenter
    from tests.support.agent import mock_call, mock_response
    class DynamicPlanner(Planner):
        def complete(self, request):
            if request.tool_choice == 'none':
                return super().complete(request)
            tools = [json.loads(m.content) for m in request.messages if m.role == 'tool']
            if len(tools) == 0:
                return mock_response(mock_call('search_documents', {'query': 'needle', 'top_k': 1}, 's'))
            if len(tools) == 1:
                return mock_response(mock_call('read_document', {'document_id': doc, 'start_line': 1, 'stop_line': 3}, 'r'))
            ids = list(dict.fromkeys(r['evidence_id'] for t in tools for r in t.get('evidence_receipts', [])))
            return mock_response(content=json.dumps({'answers': [{'text': 'Needle examples.', 'evidence_ids': ids}]}))
    calls = []
    def factory():
        calls.append(1)
        return DynamicPlanner() if len(calls) == 1 else Presenter()
    return factory


def test_default_and_legacy_catalog_merge_and_collision(tmp_path, monkeypatch):
    path = tmp_path/'catalog.json'
    row = {'kb_id': 'legacy', 'name': 'Legacy', 'query_config': {'old': 'config'}}
    path.write_text(json.dumps({'knowledge_bases': [row]}), encoding='utf-8')
    monkeypatch.setattr(kb_catalog, 'DEFAULT_CATALOG', path)
    monkeypatch.setattr(kb_catalog, 'runtime_value', lambda _: None)
    monkeypatch.setattr(kb_catalog, '_default_published_catalog', lambda: {'new': {'name': 'New', 'query_config': {}}})
    assert set(kb_catalog.load_catalog()) == {'legacy', 'new'}
    monkeypatch.setattr(kb_catalog, '_default_published_catalog', lambda: {'legacy': {'name': 'Collision', 'query_config': {}}})
    with pytest.raises(kb_catalog.CatalogError):
        kb_catalog.load_catalog()


def test_environment_catalog_merge_requires_exact_binding(tmp_path, monkeypatch):
    root = tmp_path/'store'
    stable = {'kb_id': 'same', 'namespace': 'ns', 'url': 'http://127.0.0.1:9200', 'cluster_uuid': 'cluster'}
    config = {'registry_path': str(root/'registry.sqlite3'), 'asset_root': str(root), 'publication': stable}
    row = {'kb_id': 'same', 'name': 'Manual name', 'query_config': config}
    catalog_file = tmp_path/'catalog.json'
    def write():catalog_file.write_text(json.dumps({'knowledge_bases': [row]}), encoding='utf-8')
    write()
    monkeypatch.setattr(kb_catalog, 'runtime_value', lambda _: str(catalog_file))
    monkeypatch.setattr(kb_catalog, '_default_published_catalog', lambda: {
        'same': {'name': 'Default', 'query_config': config},
        'new': {'name': 'New', 'query_config': {'publication': {}}}})
    result = kb_catalog.load_catalog()
    assert set(result) == {'same', 'new'} and result['same']['name'] == 'Manual name'
    for key in ('namespace', 'url', 'cluster_uuid'):
        row['query_config'] = {**config, 'publication': {**stable, key: 'different'}}
        write()
        with pytest.raises(kb_catalog.CatalogError, match='CATALOG_CONFLICT'):
            kb_catalog.load_catalog()
    row['query_config'] = {**config, 'asset_root': str(tmp_path/'other')}
    write()
    with pytest.raises(kb_catalog.CatalogError, match='CATALOG_CONFLICT'):
        kb_catalog.load_catalog()
    row['kb_id'] = 'SAME'
    row['query_config'] = {**config, 'publication': {**stable, 'kb_id': 'SAME'}}
    write()
    with pytest.raises(kb_catalog.CatalogError, match='CATALOG_CONFLICT'):
        kb_catalog.load_catalog()
    def unavailable():
        raise kb_catalog.CatalogError()
    monkeypatch.setattr(kb_catalog, '_default_published_catalog', unavailable)
    with pytest.raises(kb_catalog.CatalogError, match='CATALOG_UNAVAILABLE'):
        kb_catalog.load_catalog()


def test_fixed_manual_pins_require_current_active_identity(tmp_path, monkeypatch):
    import agentic_rag.query_cli as query_cli
    stable = {'kb_id': 'same', 'namespace': 'ns', 'url': 'http://127.0.0.1:9200', 'cluster_uuid': 'cluster'}
    pins = {**stable, 'publication_id': 'p1', 'generation_id': 'g1', 'index_uuid': 'i1', 'manifest_sha256': 'a'*64}
    base = {'registry_path': str(tmp_path/'registry.sqlite3'), 'asset_root': str(tmp_path), 'publication': stable}
    manual = {'query_config': {**base, 'publication': pins}}
    monkeypatch.setattr(query_cli, 'resolve_active_pins', lambda *_: pins)
    assert kb_catalog._same_default_binding('same', manual, {'query_config': base})
    monkeypatch.setattr(query_cli, 'resolve_active_pins', lambda *_: {**pins, 'publication_id': 'new'})
    assert not kb_catalog._same_default_binding('same', manual, {'query_config': base})


@pytest.mark.parametrize('mode', ['structured', 'user'])
def test_default_cli_ask_uses_active_published_kb(default_kb, monkeypatch, mode):
    import sys
    from agentic_rag.__main__ import main
    parent, marker, pub, state, doc = default_kb
    catalog = parent/'explicit.json'
    catalog.write_text('{"knowledge_bases":[]}', encoding='utf-8')
    monkeypatch.setattr(kb_catalog, 'runtime_value', lambda _: str(catalog))
    output = StringIO()
    monkeypatch.setattr('agentic_rag.research_cli.remote_provider_factory', lambda: fake_factory(doc))
    monkeypatch.setattr(sys, 'stdout', output)
    assert main(['ask', '--kb', 'demo', '--question', 'What does the guide contain?', '--answer-mode', mode, '--output', 'json']) == 0, output.getvalue()
    result = json.loads(output.getvalue())
    assert result['status'] == 'completed' and result['sources']
    assert result['sources'][0]['kb_id'] == 'demo' and result['sources'][0]['publication_id'] == pub.get_head('demo').active_publication_id
    assert result['sources'][0]['start_line'] >= 1
    assert 'empty' not in kb_catalog.load_catalog()


def test_default_web_query_and_modes(default_kb, monkeypatch):
    from agentic_rag.query_cli import run
    from agentic_rag.web.app import create_app
    from agentic_rag.web.service import WebQueryService
    parent, marker, pub, state, doc = default_kb
    catalog = parent/'explicit.json'
    from agentic_rag.query_cli import resolve_active_pins
    discovered = kb_catalog._default_published_catalog()['demo']['query_config']
    pins = resolve_active_pins(pub.registry, pub.store, discovered['publication'])
    manual = {**discovered, 'publication': pins}
    catalog.write_text(json.dumps({'knowledge_bases': [{'kb_id': 'demo', 'name': 'Manual', 'query_config': manual}]}), encoding='utf-8')
    monkeypatch.setattr(kb_catalog, 'runtime_value', lambda _: str(catalog))
    output = StringIO()
    assert run(kb_id='demo', input_stream=StringIO('{"action":"search","query":"needle"}\n'), output_stream=output) == 0
    assert json.loads(output.getvalue().splitlines()[1])['data']['total'] == 1
    output = StringIO()
    assert run(kb_id='empty', input_stream=StringIO(''), output_stream=output) == 1
    assert 'KB_NOT_AVAILABLE' in output.getvalue()
    web = WebQueryService.from_config()
    web._research_provider_factory = fake_factory(doc)
    with TestClient(create_app(web), client=('127.0.0.1', 50000), base_url='http://127.0.0.1:8002') as browser:
        assert [x['kb_id'] for x in browser.get('/api/knowledge-bases').json()['knowledge_bases']] == ['demo', 'other']
        assert browser.post('/api/query/select', json={'kb_id': 'empty'}).status_code == 404
        selected = browser.post('/api/query/select', json={'kb_id': 'demo'}).json()['data']
        view = selected['view_id']
        hits = browser.post('/api/query/search', json={'view_id': view, 'query': 'needle'}).json()['data']
        assert hits['total'] == 1
        candidate = hits['results'][0]['candidate']
        read = browser.post('/api/query/read', json={'view_id': view, 'candidate': candidate}).json()['data']
        assert 'needle' in read['text']
        found = browser.post('/api/query/find', json={'view_id': view, 'candidate': candidate, 'query': 'needle'}).json()['data']
        assert found['matches'][0]['start_line'] == 2
        other_view = browser.post('/api/query/select', json={'kb_id': 'other'}).json()['data']['view_id']
        assert browser.post('/api/query/search', json={'view_id': other_view, 'query': 'needle'}).json()['data']['total'] == 0
        assert browser.post('/api/query/read', json={'view_id': other_view, 'candidate': candidate}).status_code == 409
        for mode in ('structured', 'user'):
            web._research_provider_factory = fake_factory(doc)
            response = browser.post('/api/query/ask', json={'kb_id': 'demo', 'question': 'Explain guide', 'answer_mode': mode})
            assert response.status_code == 200, response.text
            answer = response.json()['data']
            assert answer['status'] == 'completed' and answer['sources']
        assert browser.post('/api/query/ask', json={'kb_id': 'demo', 'question': 'x', 'answer_mode': 'bad'}).status_code == 422
