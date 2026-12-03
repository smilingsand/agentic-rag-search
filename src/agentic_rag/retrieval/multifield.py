"""Field-driven search and legacy presets, one text query plus soft tag bonus."""

from copy import deepcopy
from dataclasses import dataclass
import time

import httpx

from agentic_rag.classification.taxonomy import DIMENSIONS, load_taxonomy
from agentic_rag.indexing.document_index import IndexingError
from agentic_rag.indexing.opensearch import OpenSearchClient, safe_index
from . import bm25
from .strategies import load_config
from .tag_matching import match_entities, match_tags


class ReadOnlySearchClient(OpenSearchClient):
    """Even inherited index creation/update/refresh methods cannot write."""

    def request(self, method, path, **kwargs):
        allowed = {('GET', '/'), ('GET', '/' + self.index), ('GET', '/' + self.index + '/_count'),
                   ('POST', '/' + self.index + '/_search')}
        if (method, path) not in allowed:
            raise IndexingError('READ_ONLY_OPERATION_REQUIRED')
        return super().request(method, path, **kwargs)

    def index_stats(self):
        # A fixed, GET-only observational endpoint. No mutable URL input.
        try:
            response = self.http.get('/_stats/docs,indexing')
            if response.status_code != 200:
                raise IndexingError('INDEX_STATS_UNAVAILABLE')
            data = response.json()
            return {name: dict(uuid=item['uuid'], docs=item['primaries']['docs'],
                               index_total=item['primaries']['indexing']['index_total'])
                    for name, item in data['indices'].items()}
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            raise IndexingError('INDEX_STATS_UNAVAILABLE') from None


@dataclass
class RetrievalContext:
    config: object
    taxonomy: object
    entity_names: tuple[str, ...] | None = None


def load_context(settings, config_path='src/agentic_rag/_legacy_data/retrieval.yaml'):
    taxonomy = load_taxonomy(settings=settings)
    return RetrievalContext(load_config(settings, taxonomy, config_path), taxonomy)


def load_entity_names(client):
    response = client.request('POST', '/' + client.index + '/_search', body={
        'query': {'match_all': {}}, 'size': 100, '_source': ['entities'], 'track_total_hits': True})
    client.complete_search(response)
    try:
        rows = response['hits']['hits']
        total = response['hits']['total']
        if total['relation'] != 'eq' or total['value'] != len(rows):
            raise ValueError
        names = {entity['name'] for row in rows for entity in row['_source']['entities']}
        if any(not isinstance(name, str) or not name.strip() for name in names):
            raise ValueError
        return tuple(sorted(names))
    except (ValueError, KeyError, TypeError):
        raise IndexingError('ENTITY_CATALOG_INVALID') from None


def build_request(query, top_k, strategy, context, *, explicit_tags=None, explain=False):
    request = bm25.search_request(query, top_k)  # Shared input bounds; exact B0 DSL.
    fields = context.config.resolve_fields(strategy)
    if fields.is_body_baseline:
        if explicit_tags:
            raise IndexingError('B0_DOES_NOT_USE_TAGS')
        return request, [], []
    config = context.config.effective(fields)
    if explicit_tags and not fields.tags.enabled:
        raise IndexingError('STRATEGY_DOES_NOT_USE_TAGS')
    text_fields = [field for field in fields.text_fields if field != 'entities.name']
    text = {'multi_match': {'query': query, 'fields': [f'{field}^{config.field_weights[field]:g}' for field in text_fields],
                            'type': 'best_fields', 'tie_breaker': 0.0}} if text_fields else None
    entities = match_entities(query, context.entity_names or (), config) if fields.entities.enabled else []
    if entities:
        clauses = ([text] if text is not None else []) + [{'match_phrase': {'entities.name': {
            'query': item['name'], 'slop': 0,
            'boost': config.field_weights['entities.name'] * item['weight_factor']}}} for item in entities]
        text = {'dis_max': {'queries': clauses, 'tie_breaker': 0.0}}
    if text is None:
        # Entity-only queries keep the existing exact-name matching contract.
        # No name match means no eligible text hit; tags cannot create one.
        text = {'match_none': {}}
    tags = match_tags(query, context.taxonomy, config, explicit_tags=explicit_tags) if fields.tags.enabled else []
    if tags:
        functions = []
        for dimension in DIMENSIONS:
            ids = [item.tag_id for item in tags if item.dimension == dimension]
            if not ids:
                continue
            selected = {'terms': {f'selected_tag_ids.{dimension}': ids}}
            inherited = {'bool': {'must': [{'terms': {f'expanded_tag_ids.{dimension}': ids}}],
                                   'must_not': [selected]}}
            functions += [{'filter': selected, 'weight': config.tags.selected_boost},
                          {'filter': inherited, 'weight': config.tags.ancestor_boost}]
        # OpenSearch 2.19 returns a neutral function score of 1 even when
        # matched weights sum to zero. Gate the optional bonus on positive
        # matches, and replace the gate's own score with the bounded weights.
        functions = [function for function in functions if function['weight'] > 0]
        bonus = {'function_score': {
            'query': {'bool': {'should': [function['filter'] for function in functions], 'minimum_should_match': 1}},
            'functions': functions, 'score_mode': 'sum', 'boost_mode': 'replace', 'max_boost': config.tags.max_boost}}
        text = {'bool': {'must': [text], 'should': [bonus], 'minimum_should_match': 0}}
    request['query'] = text
    if fields.tags.enabled:
        request['_source'] = [*bm25.RESULT_FIELDS, 'selected_tag_ids', 'expanded_tag_ids']
    if explain:
        request['explain'] = True
    return request, tags, entities


def tag_contributions(source, tags, config):
    """Mirror the capped server scoring rules for auditable hit diagnostics."""
    contributions = []
    selected, expanded = source.get('selected_tag_ids', {}), source.get('expanded_tag_ids', {})
    for dimension in DIMENSIONS:
        ids = {item.tag_id for item in tags if item.dimension == dimension}
        exact = sorted(ids.intersection(selected.get(dimension, [])))
        inherited = sorted(ids.intersection(expanded.get(dimension, [])) - set(selected.get(dimension, [])))
        if exact:
            contributions.append(dict(dimension=dimension, kind='selected', tag_ids=exact, weight=config.tags.selected_boost))
        elif inherited:
            contributions.append(dict(dimension=dimension, kind='ancestor', tag_ids=inherited, weight=config.tags.ancestor_boost))
    return contributions, min(config.tags.max_boost, sum(item['weight'] for item in contributions))


def search_strategy(settings, query, top_k=None, *, strategy=None, context=None, config_path='src/agentic_rag/_legacy_data/retrieval.yaml',
                    index=None, explicit_tags=None, explain=False, client_factory=ReadOnlySearchClient):
    context = context or load_context(settings, config_path)
    top_k = context.config.top_k if top_k is None else top_k
    preset = strategy
    fields = context.config.resolve_fields(preset)
    effective_config = context.config.effective(fields)
    strategy = preset or ('B0' if fields.is_body_baseline else
                          context.config.default_strategy if context.config.fields is None else 'CUSTOM')
    # Validate before creating clients or fetching the entity catalog.
    bm25.search_request(query, top_k)
    if explicit_tags and not fields.tags.enabled:
        raise IndexingError('STRATEGY_DOES_NOT_USE_TAGS')
    name = safe_index(settings.opensearch_document_index if index is None else index)
    started = time.perf_counter()
    raw = None
    if fields.is_body_baseline:
        # Do not reproduce baseline behavior: actually call the A3.1 function.
        result = bm25.search(settings, query, top_k, index=name, client_factory=client_factory)
        request, tags, entities = build_request(query, top_k, preset, context)
        if explain:
            with client_factory(settings, index=name) as client:
                client.verify_instance()
                if not client.validate_index():
                    raise IndexingError('INDEX_NOT_FOUND')
                debug = deepcopy(request)
                debug['explain'] = True
                raw = client.request('POST', '/' + name + '/_search', body=debug)
                debug_result = bm25.parse_response(raw, query=query, top_k=top_k, index=name)
                if debug_result.model_dump() != result.model_dump():
                    raise IndexingError('DEBUG_BASELINE_CHANGED')
                request = debug
    else:
        with client_factory(settings, index=name) as client:
            client.verify_instance()
            if not client.validate_index():
                raise IndexingError('INDEX_NOT_FOUND')
            if fields.entities.enabled and context.entity_names is None:
                context.entity_names = load_entity_names(client)
            request, tags, entities = build_request(query, top_k, preset, context,
                                                     explicit_tags=explicit_tags, explain=explain)
            raw = client.request('POST', '/' + name + '/_search', body=request)
        result = bm25.parse_response(raw, query=query, top_k=top_k, index=name)
    latency_ms = round((time.perf_counter() - started) * 1000, 3)
    value = result.model_dump()
    candidates = [item.to_dict() for item in tags]
    sources = {item['_id']: item['_source'] for item in raw['hits']['hits']} if raw is not None else {}
    for rank, hit in enumerate(value['hits'], 1):
        contributions, bonus = tag_contributions(sources.get(hit['document_id'], {}), tags, effective_config)
        hit.update(rank=rank, strategy=strategy, matched_tags=contributions, tag_bonus=bonus)
        if explain:
            hit['explanation'] = next(item.get('_explanation') for item in raw['hits']['hits'] if item['_id'] == hit['document_id'])
    value.update(strategy=strategy, latency_ms=latency_ms, matched_tags=candidates, entity_matches=entities,
                 query_dsl=request, config_version=context.config.version, effective_fields=fields.model_dump())
    return value
