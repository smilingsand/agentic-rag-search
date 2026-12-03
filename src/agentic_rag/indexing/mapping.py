"""Versioned, explicit document mapping; no vectors or dynamic metadata."""

from agentic_rag.classification.taxonomy import DIMENSIONS

INDEX_VERSION = 'a3.1-documents-v1'


def document_mapping() -> dict:
    properties = {name: {'type': 'keyword'} for name in (
        'document_id', 'source_type', 'source_sha256', 'source_path', 'markdown_path',
        'markdown_sha256', 'taxonomy_version', 'review_status', 'review_flags',
        'outgoing_document_ids', 'body_transform_version')}
    properties.update({name: {'type': 'text', 'analyzer': 'english'}
                       for name in ('title', 'body', 'summary', 'search_hints')})
    for name in ('selected_tag_ids', 'expanded_tag_ids'):
        properties[name] = {'type': 'object', 'dynamic': 'strict',
                            'properties': {dimension: {'type': 'keyword'} for dimension in DIMENSIONS}}
    properties['entities'] = {'type': 'object', 'dynamic': 'strict', 'properties': {
        'type': {'type': 'keyword'},
        'name': {'type': 'text', 'analyzer': 'english', 'fields': {'keyword': {'type': 'keyword'}}}}}
    properties['classification_source'] = {'type': 'object', 'dynamic': 'strict',
        'properties': {name: {'type': 'keyword'} for name in ('provider', 'model', 'prompt_version')}}
    properties['outgoing_link_count'] = {'type': 'integer'}
    return {'dynamic': 'strict', '_meta': {'schema_version': INDEX_VERSION}, 'properties': properties}


def index_definition() -> dict:
    return {'settings': {'number_of_shards': 1, 'number_of_replicas': 0},
            'mappings': document_mapping()}
