from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import httpx
import pytest
import yaml

from agentic_rag.classification.taxonomy import load_taxonomy
from agentic_rag.indexing.document_index import IndexingError
from agentic_rag.indexing.mapping import index_definition
from agentic_rag.retrieval import bm25
from agentic_rag.retrieval.multifield import (ReadOnlySearchClient, RetrievalContext, build_request,
                                           load_context, search_strategy, tag_contributions)
from agentic_rag.retrieval.strategies import load_config, STRATEGY_FIELDS
from agentic_rag.retrieval.tag_matching import match_entities, match_tags

ROOT = Path(__file__).resolve().parents[2]
INDEX = 'arp-dev-tangerine-documents-v1'
pytestmark = pytest.mark.usefixtures('offline_http')


@pytest.fixture
def retrieval_ws(automation_workspace):
    ws = automation_workspace
    path = ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml'
    path.write_bytes((ROOT / 'tests/fixtures/retrieval_legacy.yaml').read_bytes())
    return ws


@pytest.fixture
def context(retrieval_ws):
    result = load_context(retrieval_ws.settings)
    result.entity_names = ('Value', 'Speedy Max', 'UltraSpeedy', '30GB SIM-only plan', 'Example Mobile')
    return result


class SearchServer:
    def __init__(self, ws):
        self.ws, self.requests = ws, []
        document_ids = [f'doc_{number:020x}' for number in range(16)]
        hits = [dict(document_id=doc_id, score=float(16 - number))
                for number, doc_id in enumerate(document_ids)]
        self.baseline = [dict(query=query, hits=hits, total=16)
                         for query in ('synthetic cancellation', 'synthetic service')]
        self.by_query = {item['query']: item for item in self.baseline}
        self.records = {doc_id: dict(document_id=doc_id, title=f'Synthetic {number}', source_sha256='0' * 64,
             source_type='html', source_path=f'source-web/fixture{number}.html', markdown_path=f'output/docling/fixture{number}.md',
             entities=[dict(type='plan', name='Value'), dict(type='plan', name='Speedy Max')],
             selected_tag_ids={'business_domain': ['telecom.mobile']},
             expanded_tag_ids={'business_domain': ['telecom', 'telecom.mobile']})
            for number, doc_id in enumerate(document_ids)}
        self.reverse_baseline = False

    def factory(self, settings, *, index):
        return ReadOnlySearchClient(settings, index=index, transport=httpx.MockTransport(self.handle))

    def query_text(self, query):
        if 'bool' in query:
            return self.query_text(query['bool']['must'][0])
        if 'match' in query:
            return query['match']['body']
        if 'multi_match' in query:
            return query['multi_match']['query']
        if 'function_score' in query:
            return self.query_text(query['function_score']['query'])
        return self.query_text(query['dis_max']['queries'][0])

    def handle(self, request):
        self.requests.append(request)
        assert request.method in {'GET', 'POST'}
        path = request.url.path
        if path == '/':
            return httpx.Response(200, json=dict(name='rag-opensearch', cluster_name='fixture', cluster_uuid='fixture',
                                               version={'distribution': 'opensearch', 'number': '2.19.0'}))
        if path == '/' + INDEX:
            return httpx.Response(200, json={INDEX: dict(aliases={}, mappings=index_definition()['mappings'],
                                                        settings={'index': index_definition()['settings']})})
        if path.endswith('/_count'):
            return httpx.Response(200, json={'count': 16, '_shards': {'failed': 0}})
        if path == '/_stats/docs,indexing':
            return httpx.Response(200, json={'indices': {INDEX: dict(uuid='fixture', primaries={
                'docs': {'count': 16, 'deleted': 0}, 'indexing': {'index_total': 16}})}})
        assert path == '/' + INDEX + '/_search'
        body = json.loads(request.content)
        if 'match_all' in body['query']:
            rows = [{'_id': doc_id, '_index': INDEX, '_seq_no': 1, '_primary_term': 1,
                     '_source': deepcopy(source) if '_source' not in body else {key: source[key] for key in body['_source']}}
                    for doc_id, source in self.records.items()]
            total = 16
        else:
            text = self.query_text(body['query'])
            previous = self.by_query.get(text, self.baseline[0])
            old_hits = list(previous['hits'])
            if self.reverse_baseline:
                old_hits.reverse()
            rows = [{'_id': item['document_id'], '_index': INDEX, '_score': item['score'],
                     '_source': {key: self.records[item['document_id']][key] for key in body['_source']},
                     **({'_explanation': {'value': item['score'], 'description': 'synthetic score'}} if body.get('explain') else {})}
                    for item in old_hits[:body['size']]]
            total = previous['total']
        return httpx.Response(200, json={'timed_out': False, '_shards': {'failed': 0},
                                       'hits': {'total': {'value': total, 'relation': 'eq'}, 'hits': rows}})


def test_config_five_strategies(context):
    assert set(context.config.strategies) == {'B0', 'B1', 'B2', 'B3', 'B4'}
    assert context.config.default_strategy == 'B0'
    assert context.config.field_weights['title'] == 3


@pytest.mark.parametrize('change', ['weight', 'body_weight', 'b0_fields', 'b3_summary', 'alias_dimension',
                                   'alias_tag', 'alias_empty', 'alias_regex', 'duplicate_alias', 'ancestor', 'cap', 'top_k', 'bool'])
def test_invalid_config(retrieval_ws, change):
    path = retrieval_ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml'
    value = yaml.safe_load(path.read_text(encoding='utf-8-sig'))
    if change == 'weight': value['field_weights']['title'] = float('nan')
    if change == 'body_weight': value['field_weights']['body'] = 2
    if change == 'b0_fields': value['strategies']['B0']['fields'].append('summary')
    if change == 'b3_summary': value['strategies']['B3']['fields'].append('summary')
    if change == 'alias_dimension': value['tags']['aliases']['unknown'] = {'cancel': ['cancel']}
    if change == 'alias_tag': value['tags']['aliases']['topic']['cancel'] = ['cancel']
    if change == 'alias_empty': value['tags']['aliases']['topic']['pricing.fees'] = [' ']
    if change == 'alias_regex': value['tags']['aliases']['topic']['pricing.fees'] = ['.*']
    if change == 'duplicate_alias': value['tags']['aliases']['topic']['pricing.fees'] = ['fees', 'FEES']
    if change == 'ancestor': value['tags']['ancestor_boost'] = 1.5
    if change == 'cap': value['tags']['max_boost'] = -1
    if change == 'top_k': value['top_k'] = 0
    if change == 'bool': value['field_weights']['title'] = True
    path.write_text(yaml.safe_dump(value))
    with pytest.raises(IndexingError, match='CONFIG_INVALID'):
        load_config(retrieval_ws.settings, load_taxonomy(settings=retrieval_ws.settings))


@pytest.mark.parametrize('strategy', ['B0', 'B1', 'B2', 'B3', 'B4'])
def test_exact_fields_and_weights(context, strategy):
    request, tags, _ = build_request('quantum turtles', 5, strategy, context)
    if strategy == 'B0':
        assert request == bm25.search_request('quantum turtles', 5)
    else:
        text = request['query']['multi_match']
        assert text['type'] == 'best_fields' and text['tie_breaker'] == 0
        fields = [field for field in STRATEGY_FIELDS[strategy] if field != 'entities.name']
        assert text['fields'] == [f'{field}^{context.config.field_weights[field]:g}' for field in fields]
    assert tags == [] and 'function_score' not in request['query']


def test_matching_labels_aliases_no_child_expansion(context):
    matches = match_tags('mobile and nbn number porting', context.taxonomy, context.config)
    ids = {item.tag_id for item in matches}
    assert {'telecom.mobile', 'telecom.internet.nbn', 'account_management.porting', 'port_number'} <= ids
    assert 'telecom.mobile.sim_only' not in ids
    assert any(item.match_source == 'label' for item in matches)
    assert not match_tags('airport support is excellent', context.taxonomy, context.config)
    assert not any(item.explicit_user_condition for item in matches)


def test_query_frontier_and_limits(context):
    tags = match_tags('mobile sim-only cancellation porting speed data allowance fees promotion', context.taxonomy, context.config)
    ids = {item.tag_id for item in tags}
    assert 'telecom.mobile.sim_only' in ids and 'telecom.mobile' not in ids
    assert all(sum(item.dimension == dimension for item in tags) <= 4 for dimension in context.taxonomy.dimensions)
    disabled = context.config.model_copy(update={'tags': context.config.tags.model_copy(update={'matching_enabled': False})})
    assert match_tags('porting', context.taxonomy, disabled) == []
    explicit = match_tags('anything', context.taxonomy, disabled, explicit_tags={'customer_activity': ['port_number']})
    assert explicit[0].explicit_user_condition and explicit[0].tag_id == 'port_number'


@pytest.mark.parametrize('explicit', [{'topic': ['cancel']}, {'unknown': ['cancel']}, {'topic': ['not-real']},
                                     {'topic': [{}]}, {'topic': 'pricing'}, {'topic': ['pricing', 'pricing']}])
def test_invalid_explicit_tags(context, explicit):
    with pytest.raises(IndexingError, match='EXPLICIT_TAGS_INVALID'):
        match_tags('cancel', context.taxonomy, context.config, explicit_tags=explicit)


def test_soft_tag_dsl_and_selected_ancestor_exclusion(context):
    request, tags, _ = build_request('How do I port my mobile number?', 5, 'B3', context)
    outer = request['query']['bool']
    assert outer['minimum_should_match'] == 0
    function = outer['should'][0]['function_score']
    assert function['score_mode'] == 'sum' and function['boost_mode'] == 'replace'
    assert function['max_boost'] == 3
    assert outer['must'][0]['multi_match']['fields'] == ['body^1', 'title^3']
    assert len(function['functions']) <= 8
    assert function['query']['bool']['minimum_should_match'] == 1
    assert function['query']['bool']['should'] == [item['filter'] for item in function['functions']]
    assert all(item['weight'] > 0 for item in function['functions'])
    for index in range(0, len(function['functions']), 2):
        selected, ancestor = function['functions'][index:index + 2]
        assert selected['weight'] == 1.5 and ancestor['weight'] == 0.4
        assert ancestor['filter']['bool']['must_not'] == [selected['filter']]
    assert {'account_management.porting', 'port_number'} <= {item.tag_id for item in tags}


def test_tag_diagnostics_cap_no_duplicate_dimension(context):
    tags = match_tags('mobile nbn port cancellation fee', context.taxonomy, context.config)
    selected = {dimension: [item.tag_id for item in tags if item.dimension == dimension] for dimension in context.taxonomy.dimensions}
    expanded = context.taxonomy.expand(selected)
    items, bonus = tag_contributions({'selected_tag_ids': selected, 'expanded_tag_ids': expanded}, tags, context.config)
    assert len({item['dimension'] for item in items}) == len(items)
    assert bonus == 3 and all(item['kind'] == 'selected' for item in items)
    broad = match_tags('mobile', context.taxonomy, context.config)
    items, bonus = tag_contributions({'selected_tag_ids': {'business_domain': ['telecom.mobile.sim_only']},
        'expanded_tag_ids': {'business_domain': ['telecom', 'telecom.mobile', 'telecom.mobile.sim_only']}}, broad, context.config)
    assert bonus == 0.4 and items[0]['kind'] == 'ancestor'
    assert tag_contributions({}, broad, context.config) == ([], 0)


def test_entity_phrases_and_generic_guard(context):
    matches = match_entities('What is the Speedy Max plan?', context.entity_names, context.config)
    assert [item['name'] for item in matches] == ['Speedy Max']
    assert match_entities('valuable speediness', context.entity_names, context.config) == []
    matches = match_entities('Value', context.entity_names, context.config)
    assert matches[0]['generic'] and matches[0]['weight_factor'] == 0.1
    request, _, _ = build_request('Value', 5, 'B3', context)
    clause = request['query']['dis_max']['queries'][1]['match_phrase']['entities.name']
    assert clause['boost'] == 0.2 and clause['slop'] == 0
    request, _, _ = build_request('30GB SIM-only plan', 5, 'B4', context)
    assert 'entities.type' not in json.dumps(request) and 'entities.name' in json.dumps(request)


def test_actual_b0_dispatch_and_readonly_search(retrieval_ws, context, monkeypatch):
    server = SearchServer(retrieval_ws)
    original = bm25.search
    spy = Mock(wraps=original)
    monkeypatch.setattr(bm25, 'search', spy)
    result = search_strategy(retrieval_ws.settings, server.baseline[0]['query'], strategy='B0', context=context, client_factory=server.factory)
    spy.assert_called_once()
    assert result['strategy'] == 'B0' and result['hits'][0]['rank'] == 1
    assert all(request.method in {'GET', 'POST'} and not request.url.path.endswith('/_refresh') for request in server.requests)


def test_all_five_strategies_debug_and_no_writes(retrieval_ws, context):
    server = SearchServer(retrieval_ws)
    for strategy in STRATEGY_FIELDS:
        result = search_strategy(retrieval_ws.settings, server.baseline[1]['query'], strategy=strategy,
                                 context=context, explain=True, client_factory=server.factory)
        assert len(result['hits']) == 5 and result['hits'][0]['explanation'] is not None
        assert result['strategy'] == strategy
    assert all(request.method == 'GET' or request.url.path.endswith('/_search') for request in server.requests)


@pytest.mark.parametrize('method,suffix', [('PUT', ''), ('DELETE', ''), ('POST', '/_refresh'), ('POST', '/_delete_by_query')])
def test_client_rejects_mutation(retrieval_ws, method, suffix):
    server = SearchServer(retrieval_ws)
    with server.factory(retrieval_ws.settings, index=INDEX) as client:
        with pytest.raises(IndexingError, match='READ_ONLY'):
            client.request(method, '/' + INDEX + suffix)
    assert server.requests == []


@pytest.mark.parametrize('status', [404, 500])
def test_search_http_error(retrieval_ws, context, status):
    def factory(settings, *, index):
        return ReadOnlySearchClient(settings, index=index, transport=httpx.MockTransport(lambda request: httpx.Response(status, json={'error': 'SECRET'})))
    with pytest.raises(IndexingError) as exc:
        search_strategy(retrieval_ws.settings, 'cancel', context=context, strategy='B1', client_factory=factory)
    assert 'SECRET' not in str(exc.value)


def test_advanced_cli_dispatch(retrieval_ws, monkeypatch, capsys):
    fake = Mock(return_value=dict(total=1, index=INDEX, strategy='B4', latency_ms=1.0, hits=[], matched_tags=[]))
    monkeypatch.setattr('agentic_rag.retrieval.multifield.search_strategy', fake)
    main = runpy.run_path(str(ROOT / 'tests/support/legacy_scripts/search_document_index.py'))['main']
    assert main(['--query', 'cancel', '--strategy', 'B4', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['strategy'] == 'B4'
    assert fake.call_args.kwargs['strategy'] == 'B4'
    with pytest.raises(SystemExit) as error:
        main(['--query', 'cancel', '--tag', 'invalid'])
    assert error.value.code == 2


@pytest.mark.parametrize('query,top_k', [('', 5), ('cancel', 0), ('cancel', True), ('cancel', 101)])
def test_inputs_before_http(retrieval_ws, context, query, top_k):
    factory = Mock()
    with pytest.raises(IndexingError):
        search_strategy(retrieval_ws.settings, query, top_k, strategy='B4', context=context, client_factory=factory)
    factory.assert_not_called()
