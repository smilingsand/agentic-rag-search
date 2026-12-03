from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError

from agentic_rag.classification.models import validate_classification
from agentic_rag.classification.taxonomy import load_taxonomy, DIMENSIONS
from agentic_rag.ingestion.manifest import document_id, file_sha256
from agentic_rag.indexing.document_index import IndexDocument, IndexingError, prepare_corpus, build_index
from agentic_rag.indexing.mapping import document_mapping, index_definition
from agentic_rag.indexing.opensearch import OpenSearchClient, safe_index
from agentic_rag.retrieval.bm25 import search, search_request, parse_response

pytestmark = pytest.mark.usefixtures('offline_http')
ROOT = Path(__file__).resolve().parents[2]
INDEX = 'arp-dev-tangerine-documents-v1'


@pytest.fixture
def corpus(automation_workspace, model_payload):
    ws = automation_workspace
    taxonomy = load_taxonomy(settings=ws.settings)
    template = ws.sources[0]
    ws.sources = []
    target = ws.settings.output_dir / 'classification/tangerine'
    target.mkdir(parents=True)
    for number in range(16):
        source = deepcopy(template)
        original = ws.settings.source_web_dir / f'Tangerine/pages/synthetic{number}.html'
        original.write_text(f'<p>Fixture {number}</p>', encoding='utf-8')
        markdown = ws.settings.output_dir / f'docling/tangerine/pages/synthetic{number}.md'
        markdown.write_bytes(f'# Synthetic {number}\r\nCancel a mobile service.\r\n'.encode())
        source.update(document_id=document_id(f'pages/synthetic{number}.html'), sha256=file_sha256(original),
                      source_project_path=original.relative_to(ws.root).as_posix())
        source['artifacts']['markdown'] = markdown.relative_to(ws.root).as_posix()
        source['artifact_metadata']['markdown']['sha256'] = file_sha256(markdown)
        classification = dict(document_id=source['document_id'], source_sha256=source['sha256'],
                              taxonomy_version=taxonomy.version, title=model_payload['title'],
                              summary=model_payload['summary'], classification={
                                  'selected_tag_ids': model_payload['selected_tag_ids']},
                              entities=model_payload['entities'], search_hints=model_payload['search_hints'])
        value = validate_classification(classification, taxonomy, manifest_record=source)
        (target / (source['document_id'] + '.json')).write_text(value.model_dump_json(), encoding='utf-8')
        ws.sources.append(source)
    ws.manifest.write_text(json.dumps(ws.sources), encoding='utf-8')
    links = [dict(source_document_id=ws.sources[0]['document_id'], target_document_id=ws.sources[1]['document_id'])] * 2
    (ws.manifest.parent / 'document_links.json').write_text(json.dumps(links), encoding='utf-8')
    return ws


class MemoryServer:
    """Real client HTTP protocol, deterministic in-memory server, no Docker."""
    def __init__(self, settings):
        self.settings, self.definition = settings, None
        self.records, self.requests = {}, []
        self.failure_id = None

    def factory(self, settings, *, index):
        return OpenSearchClient(settings, index=index, transport=httpx.MockTransport(self.handle))

    def handle(self, request):
        self.requests.append(request)
        path, method = request.url.path, request.method
        data = json.loads(request.content) if request.content else None
        def response(value, status=200):
            return httpx.Response(status, json=value)
        if path == '/':
            return response(dict(name='rag-opensearch', cluster_name='fixture', cluster_uuid='fixture-uuid',
                                 version={'distribution': 'opensearch', 'number': '2.19.0'}))
        if path == '/' + INDEX:
            if method == 'PUT':
                self.definition = data
                return response({'acknowledged': True})
            if self.definition is None:
                return response({}, 404)
            return response({INDEX: {'aliases': {}, 'mappings': self.definition['mappings'],
                                     'settings': {'index': self.definition['settings']}}})
        if '/_doc/' in path:
            doc_id = path.rsplit('/', 1)[-1]
            if method == 'GET':
                if doc_id not in self.records:
                    return response({}, 404)
                return response({'_source': self.records[doc_id], '_seq_no': 1, '_primary_term': 1})
            if doc_id == self.failure_id:
                return response({'error': 'PRIVATE_ERROR_BODY'}, 500)
            status = 'updated' if doc_id in self.records else 'created'
            self.records[doc_id] = data
            return response({'_id': doc_id, 'result': status, '_shards': {'failed': 0}})
        if path.endswith('/_refresh'):
            return response({'_shards': {'failed': 0}})
        if path.endswith('/_count'):
            return response({'count': len(self.records), '_shards': {'failed': 0}})
        if path.endswith('/_search'):
            if data['size'] == 0:
                expected = data['query']['bool']['must_not'][0]['ids']['values']
                hits, count = [], len(set(self.records) - set(expected))
            else:
                hits = [{'_id': doc_id, '_index': INDEX, '_score': 1.25,
                         '_source': {key: value[key] for key in data['_source']}}
                        for doc_id, value in list(self.records.items())[:data['size']]]
                count = len(self.records)
            return response({'timed_out': False, '_shards': {'failed': 0},
                             'hits': {'total': {'value': count, 'relation': 'eq'}, 'hits': hits}})
        raise AssertionError(f'Unexpected request {method} {path}')


def test_corpus_join_preserves_entire_body_and_links(corpus):
    documents = prepare_corpus(corpus.settings)
    assert len(documents) == 16
    assert documents[0].outgoing_link_count == 2
    assert documents[0].outgoing_document_ids == [documents[1].document_id]
    for doc, source in zip(documents, corpus.sources):
        assert doc.document_id == source['document_id'] and doc.source_sha256 == source['sha256']
        assert doc.body == (corpus.root / doc.markdown_path).read_bytes().decode('utf-8-sig')
        assert '\r\n' in doc.body
        assert set(doc.selected_tag_ids.model_dump()) == set(DIMENSIONS)


@pytest.mark.parametrize('damage', ['source', 'classification_hash', 'classification_id', 'classification_missing',
                                   'markdown_missing', 'markdown_hash', 'markdown_utf8', 'markdown_empty', 'path_escape'])
def test_bad_inputs_fail_before_client(corpus, damage):
    source = corpus.sources[0]
    path = corpus.settings.output_dir / 'classification/tangerine' / (source['document_id'] + '.json')
    markdown = corpus.root / source['artifacts']['markdown']
    if damage == 'source':
        (corpus.root / source['source_project_path']).write_bytes(b'changed')
    elif damage.startswith('classification'):
        if damage == 'classification_missing':
            path.unlink()
        else:
            value = json.loads(path.read_text())
            value['source_sha256' if damage.endswith('hash') else 'document_id'] = '0' * 64 if damage.endswith('hash') else 'doc_' + '0' * 20
            path.write_text(json.dumps(value))
    elif damage == 'markdown_missing':
        markdown.unlink()
    elif damage == 'path_escape':
        source['source_project_path'] = '../escape.html'
    else:
        markdown.write_bytes({'markdown_hash': b'changed', 'markdown_utf8': b'\xff', 'markdown_empty': b'   '}[damage])
        if damage != 'markdown_hash':
            source['artifact_metadata']['markdown']['sha256'] = file_sha256(markdown)
    corpus.manifest.write_text(json.dumps(corpus.sources))
    factory = Mock()
    with pytest.raises(IndexingError):
        build_index(corpus.settings, execute=True, client_factory=factory)
    factory.assert_not_called()


def test_dry_run_no_client_or_input_changes(corpus):
    files = [path for path in corpus.root.rglob('*') if path.is_file()]
    before = {path: file_sha256(path) for path in files}
    factory = Mock(side_effect=AssertionError('No client during dry run'))
    report = build_index(corpus.settings, client_factory=factory)
    assert report['total'] == 16 and report['failed'] == 0
    assert before == {path: file_sha256(path) for path in files}
    factory.assert_not_called()


def test_index_idempotence_updates_and_stable_ids(corpus):
    server = MemoryServer(corpus.settings)
    first = build_index(corpus.settings, execute=True, client_factory=server.factory)
    second = build_index(corpus.settings, execute=True, client_factory=server.factory)
    assert first['indexed'] == 16 and first['consistent']
    assert second['skipped'] == 16 and second['actual_count'] == 16
    assert set(server.records) == {source['document_id'] for source in corpus.sources}
    path = corpus.settings.output_dir / 'classification/tangerine' / (corpus.sources[0]['document_id'] + '.json')
    value = json.loads(path.read_text())
    value['summary'] += ' Updated metadata.'
    path.write_text(json.dumps(value))
    third = build_index(corpus.settings, execute=True, client_factory=server.factory)
    assert third['updated'] == 1 and third['skipped'] == 15
    writes = [request for request in server.requests if request.method == 'PUT' and '/_doc/' in request.url.path]
    assert writes[0].url.params['op_type'] == 'create'
    assert writes[-1].url.params['if_seq_no'] == '1'
    assert writes[-1].url.params['if_primary_term'] == '1'


def test_partial_failure_report_and_resume(corpus):
    server = MemoryServer(corpus.settings)
    server.failure_id = corpus.sources[1]['document_id']
    report = build_index(corpus.settings, execute=True, client_factory=server.factory)
    assert report['indexed'] == 15 and report['failed'] == 1 and not report['consistent']
    assert 'PRIVATE_ERROR_BODY' not in json.dumps(report)
    server.failure_id = None
    report = build_index(corpus.settings, execute=True, client_factory=server.factory)
    assert report['indexed'] == 1 and report['skipped'] == 15 and report['consistent']


def test_mapping_and_record_contract(corpus):
    mapping = document_mapping()
    assert mapping['dynamic'] == 'strict'
    assert mapping['properties']['body'] == {'type': 'text', 'analyzer': 'english'}
    assert mapping['properties']['outgoing_link_count']['type'] == 'integer'
    assert mapping['properties']['entities']['properties']['name']['fields']['keyword']['type'] == 'keyword'
    doc = prepare_corpus(corpus.settings)[0]
    assert set(mapping['properties']) == set(doc.model_dump())
    for change in ({'body': ''}, {'source_path': '../escape'}, {'outgoing_link_count': -1}, {'extra': True}):
        with pytest.raises(ValidationError):
            IndexDocument.model_validate({**doc.model_dump(), **change})


@pytest.mark.parametrize('name', ['_all', '*', 'old-index', 'agentic-rag-test1-documents-v1', 'arp-dev-*', INDEX + ',other',
                                INDEX + '/_delete_by_query', 'arp-dev-', '', 'AGENTIC'])
def test_unsafe_index_refused(name):
    with pytest.raises(IndexingError, match='INDEX_NAME_UNSAFE'):
        safe_index(name)


def test_existing_mapping_mismatch_alias_and_extra_ids(corpus):
    server = MemoryServer(corpus.settings)
    server.definition = index_definition()
    server.definition['mappings']['_meta']['schema_version'] = 'wrong'
    with pytest.raises(IndexingError, match='MAPPING_VERSION'):
        build_index(corpus.settings, execute=True, client_factory=server.factory)
    assert not any(request.method == 'PUT' for request in server.requests)
    server.definition = index_definition()
    server.records['doc_' + '0' * 20] = {}
    with pytest.raises(IndexingError, match='UNEXPECTED_DOCUMENTS'):
        build_index(corpus.settings, execute=True, client_factory=server.factory)


@pytest.mark.parametrize('top_k', [0, -1, 101, True, 1.5, '5'])
def test_invalid_top_k(top_k):
    with pytest.raises(IndexingError, match='TOP_K'):
        search_request('cancel', top_k)


def test_search_only_body_and_response(corpus):
    server = MemoryServer(corpus.settings)
    build_index(corpus.settings, execute=True, client_factory=server.factory)
    count = len(server.requests)
    result = search(corpus.settings, 'How do I cancel?', 5, client_factory=server.factory)
    assert result.total == 16 and len(result.hits) == 5 and result.hits[0].score == 1.25
    request = json.loads(server.requests[-1].content)
    assert request['query'] == {'match': {'body': 'How do I cancel?'}}
    assert all(request.method in {'GET', 'POST'} for request in server.requests[count:])
    assert all(not request.url.path.endswith('/_refresh') for request in server.requests[count:])


@pytest.mark.parametrize('case', ['missing', 'connection', 'invalid_json', 'wrong_distribution', 'wrong_node', 'wrong_uuid', 'conflict', 'alias'])
def test_client_errors(corpus, case):
    server = MemoryServer(corpus.settings)
    settings = corpus.settings
    if case == 'wrong_node':
        settings = replace(settings, opensearch_expected_node='other')
    if case == 'wrong_uuid':
        settings = replace(settings, opensearch_expected_cluster_uuid='other')
    def handle(request):
        if case == 'connection':
            raise httpx.ConnectError('SECRET', request=request)
        if case == 'invalid_json':
            return httpx.Response(200, content=b'not JSON SECRET')
        if case == 'conflict':
            return httpx.Response(409, json={'error': 'SECRET'})
        if case == 'wrong_distribution':
            return httpx.Response(200, json={'version': {'distribution': 'other'}})
        if case == 'alias' and request.url.path != '/':
            return httpx.Response(200, json={'other-index': {}})
        return server.handle(request)
    with OpenSearchClient(settings, transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(IndexingError) as error:
            if case == 'alias':
                client.validate_index()
            elif case == 'missing':
                client.request('GET', '/' + INDEX)
            else:
                client.verify_instance()
        assert 'SECRET' not in str(error.value)


def test_no_delete_or_arbitrary_route(corpus):
    server = MemoryServer(corpus.settings)
    with server.factory(corpus.settings, index=INDEX) as client:
        for method, path in [('DELETE', '/' + INDEX), ('PUT', '/old-index'), ('POST', '/' + INDEX + '/_delete_by_query')]:
            with pytest.raises(IndexingError, match='OPERATION_NOT_ALLOWED'):
                client.request(method, path)
    assert not server.requests


@pytest.mark.parametrize('response', [{}, {'timed_out': True, '_shards': {'failed': 0}},
                                    {'timed_out': False, '_shards': {'failed': 1}},
                                    {'timed_out': False, '_shards': {'failed': 0}, 'hits': {'hits': [{}]}}])
def test_invalid_or_partial_search_response(response):
    with pytest.raises(IndexingError):
        parse_response(response, query='cancel', top_k=5, index=INDEX)


def test_build_cli_defaults_and_invalid_flags(corpus, capsys):
    main = runpy.run_path(str(ROOT / 'tests/support/legacy_scripts/build_document_index.py'))['main']
    assert main([]) == 0
    assert json.loads(capsys.readouterr().out)['mode'] == 'dry_run'
    assert main(['--dry-run']) == 0
    with pytest.raises(SystemExit) as exc:
        main(['--dry-run', '--execute'])
    assert exc.value.code == 2
    assert main(['--index', '_all']) == 1


@pytest.mark.parametrize('arguments', [['--query', 'cancel', '--top-k', '0'], ['--query', ' '], []])
def test_search_cli_invalid(arguments):
    main = runpy.run_path(str(ROOT / 'tests/support/legacy_scripts/search_document_index.py'))['main']
    with pytest.raises(SystemExit) as exc:
        main(arguments)
    assert exc.value.code == 2


@pytest.mark.parametrize('setting,value', [('similarity', {'default': {'type': 'boolean'}}),
                                         ('number_of_shards', 2), ('number_of_replicas', 1),
                                         ('default_pipeline', 'external-transform'),
                                         ('analysis', {'analyzer': {}})])
def test_existing_custom_settings_refused(corpus, setting, value):
    server = MemoryServer(corpus.settings)
    server.definition = index_definition()
    server.definition['settings'][setting] = value
    with server.factory(corpus.settings, index=INDEX) as client:
        with pytest.raises(IndexingError, match='SETTINGS_MISMATCH'):
            client.ensure_index()
    assert all(request.method == 'GET' for request in server.requests)


@pytest.mark.parametrize('url', ['https://example.com', 'http://localhost.example.com:9210',
                                'http://127.0.0.1:9210/old-index'])
def test_nonlocal_or_path_endpoint_refused(corpus, url):
    with pytest.raises(IndexingError, match='ENDPOINT_UNSAFE'):
        OpenSearchClient(replace(corpus.settings, opensearch_url=url))


def test_config_overrides(corpus, monkeypatch):
    from agentic_rag._legacy_config import load_legacy_settings as load_settings
    monkeypatch.setenv('OPENSEARCH_DOCUMENT_INDEX', 'arp-dev-tangerine-documents-v2')
    monkeypatch.setenv('OPENSEARCH_EXPECTED_CLUSTER_UUID', 'verified-fixture')
    settings = load_settings()
    assert settings.opensearch_document_index.endswith('-v2')
    assert settings.opensearch_expected_cluster_uuid == 'verified-fixture'
    assert settings.opensearch_request_timeout == 30


def test_write_timeout_state_is_explicit(corpus):
    def timeout(request):
        if request.method == 'GET':
            return httpx.Response(404, json={})
        raise httpx.ReadTimeout('SECRET', request=request)
    with OpenSearchClient(corpus.settings, transport=httpx.MockTransport(timeout)) as client:
        with pytest.raises(IndexingError, match='TIMEOUT_STATE_UNCONFIRMED'):
            client.request('PUT', '/' + INDEX, body=index_definition())


def test_search_cli_success_json_and_text(corpus, monkeypatch, capsys):
    server = MemoryServer(corpus.settings)
    build_index(corpus.settings, execute=True, client_factory=server.factory)
    result = search(corpus.settings, 'cancel', client_factory=server.factory)
    monkeypatch.setattr('agentic_rag.retrieval.bm25.search', Mock(return_value=result))
    main = runpy.run_path(str(ROOT / 'tests/support/legacy_scripts/search_document_index.py'))['main']
    assert main(['--query', 'cancel', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['hits'][0]['score'] == 1.25
    assert main(['--query', 'cancel']) == 0
    assert '1.250000' in capsys.readouterr().out
