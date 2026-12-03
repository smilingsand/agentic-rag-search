"""A3.2.1 arbitrary field combinations and immutable legacy preset overlays."""
from copy import deepcopy
import itertools
import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest
import yaml

from agentic_rag.classification.taxonomy import load_taxonomy
from agentic_rag.indexing.document_index import IndexingError
from agentic_rag.retrieval import bm25
from agentic_rag.retrieval.multifield import RetrievalContext, build_request, load_context, search_strategy
from agentic_rag.retrieval.strategies import FieldSelection, load_config
from test_multifield_retrieval import SearchServer, retrieval_ws

ROOT = Path(__file__).resolve().parents[2]
NAMES = ('body', 'title', 'summary', 'entities', 'tags', 'search_hints')
pytestmark = pytest.mark.usefixtures('offline_http')


@pytest.fixture
def fields_ws(retrieval_ws):
    (retrieval_ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml').write_bytes((ROOT / 'src/agentic_rag/_legacy_data/retrieval.yaml').read_bytes())
    return retrieval_ws


def write_fields(ws, enabled, *, changes=None):
    path = ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml'
    value = yaml.safe_load(path.read_text(encoding='utf-8'))
    for name in NAMES:
        value['fields'][name]['enabled'] = name in enabled
    if changes:
        for name, update in changes.items():
            value['fields'][name].update(update)
    path.write_text(yaml.safe_dump(value, sort_keys=False), encoding='utf-8')
    return load_context(ws.settings)


def query_field_references(query):
    refs = set()
    if isinstance(query, dict):
        for key, value in query.items():
            if key == 'fields':
                refs.update(field.split('^')[0] for field in value)
            elif key in ('body', 'title', 'summary', 'entities.name', 'search_hints'):
                refs.add(key)
            elif key.startswith(('selected_tag_ids.', 'expanded_tag_ids.')):
                refs.add('tags')
            refs |= query_field_references(value)
    elif isinstance(query, list):
        for item in query:
            refs |= query_field_references(item)
    return refs


@pytest.mark.parametrize('switches', list(itertools.product((False, True), repeat=6)))
def test_every_field_combination(fields_ws, switches):
    enabled = {name for name, on in zip(NAMES, switches) if on}
    if not enabled - {'tags'}:
        with pytest.raises(IndexingError, match='RETRIEVAL_CONFIG_INVALID'):
            write_fields(fields_ws, enabled)
        return
    context = write_fields(fields_ws, enabled)
    context.entity_names = ('Speedy Max',)
    request, _, _ = build_request('Speedy Max mobile porting', 5, None, context)
    expected = {('entities.name' if name == 'entities' else name) for name in enabled}
    assert query_field_references(request['query']) == expected
    assert not request.get('explain', False)


@pytest.mark.parametrize('bad', [0, -1, 11, True, '3', float('nan'), float('inf')])
@pytest.mark.parametrize('field', ['body', 'title', 'summary', 'entities', 'search_hints'])
def test_invalid_text_weight_even_when_disabled(fields_ws, field, bad):
    with pytest.raises(IndexingError, match='RETRIEVAL_CONFIG_INVALID'):
        write_fields(fields_ws, {'body'}, changes={field: {'weight': bad}})


@pytest.mark.parametrize('change', [{'enabled': 'true'}, {'selected_boost': 0}, {'ancestor_boost': 1.5},
                                   {'max_boost': -1}, {'selected_boost': True}])
def test_invalid_tags_fields(fields_ws, change):
    with pytest.raises(IndexingError, match='RETRIEVAL_CONFIG_INVALID'):
        write_fields(fields_ws, {'body', 'tags'}, changes={'tags': change})


def test_default_exact_b0_and_dispatch(fields_ws, monkeypatch):
    context = load_context(fields_ws.settings)
    request, tags, entities = build_request('cancel mobile', 5, None, context)
    assert request == bm25.search_request('cancel mobile', 5) and tags == entities == []
    server = SearchServer(fields_ws)
    spy = Mock(wraps=bm25.search)
    monkeypatch.setattr(bm25, 'search', spy)
    result = search_strategy(fields_ws.settings, 'cancel mobile', context=context, client_factory=server.factory)
    spy.assert_called_once()
    assert result['strategy'] == 'B0' and result['effective_fields']['body']['enabled']


def test_custom_body_weight_and_arbitrary_text_pair(fields_ws):
    context = write_fields(fields_ws, {'body'}, changes={'body': {'weight': 2.5}})
    assert build_request('anything', 5, None, context)[0]['query']['multi_match']['fields'] == ['body^2.5']
    context = write_fields(fields_ws, {'summary', 'search_hints'}, changes={'summary': {'weight': 2.2}})
    request, _, _ = build_request('anything', 5, None, context)
    assert request['query']['multi_match']['fields'] == ['summary^2.2', 'search_hints^0.7']


def test_custom_tags_use_custom_weights_and_no_tag_fallback(fields_ws):
    context = write_fields(fields_ws, {'title', 'tags'}, changes={
        'tags': dict(selected_boost=2.0, ancestor_boost=0.2, max_boost=2.2)})
    request, tags, _ = build_request('mobile porting', 5, None, context)
    outer = request['query']['bool']
    assert outer['must'][0]['multi_match']['fields'] == ['title^3']
    function = outer['should'][0]['function_score']
    assert function['max_boost'] == 2.2
    assert {item['weight'] for item in function['functions']} == {2.0, 0.2}
    plain, tags, _ = build_request('quantum turtles', 5, None, context)
    assert plain['query']['multi_match']['fields'] == ['title^3'] and not tags
    assert 'function_score' not in json.dumps(plain['query'])


def test_entity_only_no_match_and_tag_soft_gate(fields_ws):
    context = write_fields(fields_ws, {'entities', 'tags'})
    context.entity_names = ('Speedy Max', 'Value')
    query, _, entities = build_request('mobile porting', 5, None, context)
    assert query['query']['bool']['must'] == [{'match_none': {}}] and entities == []
    query, _, entities = build_request('Speedy Max', 5, None, context)
    assert query['query']['dis_max']['queries'] == [
        {'match_phrase': {'entities.name': {'query': 'Speedy Max', 'slop': 0, 'boost': 2.0}}}]
    assert entities[0]['name'] == 'Speedy Max'


def test_preset_overlay_does_not_change_default_or_file(fields_ws):
    context = write_fields(fields_ws, {'summary', 'search_hints'}, changes={
        'title': {'weight': 9.0}, 'tags': {'selected_boost': 4.0}})
    before = (fields_ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml').read_bytes()
    original = context.config.model_dump()
    legacy = load_context(fields_ws.settings, ROOT / 'tests/fixtures/retrieval_legacy.yaml')
    for preset in ('B0', 'B1', 'B2', 'B3', 'B4'):
        assert build_request('mobile porting', 5, preset, context)[0] == build_request('mobile porting', 5, preset, legacy)[0]
    assert context.config.model_dump() == original
    assert (fields_ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml').read_bytes() == before
    assert context.config.resolve_fields().text_fields == ['summary', 'search_hints']


def test_one_combined_result_request_for_custom_fields(fields_ws):
    context = write_fields(fields_ws, {'title', 'summary'})
    server = SearchServer(fields_ws)
    result = search_strategy(fields_ws.settings, 'cancel', context=context, client_factory=server.factory)
    assert result['strategy'] == 'CUSTOM'
    requests = [request for request in server.requests if request.method == 'POST']
    assert len(requests) == 1 and requests[0].url.path.endswith('/_search')
    assert result['query_dsl']['query']['multi_match']['fields'] == ['title^3', 'summary^1.5']


def test_custom_tag_diagnostics_match_effective_weights(fields_ws):
    context = write_fields(fields_ws, {'title', 'tags'}, changes={
        'tags': dict(selected_boost=2.0, ancestor_boost=0.2, max_boost=2.2)})
    server = SearchServer(fields_ws)
    result = search_strategy(fields_ws.settings, 'mobile', context=context, client_factory=server.factory)
    assert all(hit['tag_bonus'] == 2.0 for hit in result['hits'])


def test_cli_no_strategy_uses_config_and_preset_is_query_local(fields_ws, monkeypatch, capsys):
    write_fields(fields_ws, {'summary', 'search_hints'})
    path = fields_ws.root / 'src/agentic_rag/_legacy_data/retrieval.yaml'
    before = path.read_bytes()
    fake = Mock(return_value=dict(total=0, index='fixture', strategy='CUSTOM', latency_ms=0, hits=[], matched_tags=[]))
    monkeypatch.setattr('agentic_rag.retrieval.multifield.search_strategy', fake)
    main = runpy.run_path(str(ROOT / 'tests/support/legacy_scripts/search_document_index.py'))['main']
    assert main(['--query', 'anything', '--json']) == 0
    assert fake.call_args.kwargs['strategy'] is None
    assert json.loads(capsys.readouterr().out)['strategy'] == 'CUSTOM'
    assert main(['--query', 'anything', '--strategy', 'B1', '--json']) == 0
    assert fake.call_args.kwargs['strategy'] == 'B1'
    assert path.read_bytes() == before
