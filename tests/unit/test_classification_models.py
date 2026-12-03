import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentic_rag.classification.models import (
    ClassificationResult, classification_json_schema, export_classification_schema, validate_classification,
)
from agentic_rag.classification.taxonomy import load_taxonomy

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def taxonomy():
    return load_taxonomy(ROOT / 'src/agentic_rag/_legacy_data/tangerine/taxonomy.yaml')


@pytest.fixture
def payload():
    return dict(document_id='doc_' + 'a' * 20, source_sha256='b' * 64, taxonomy_version='1.0.0',
                title='Synthetic example', summary='Illustrative classification, not a real document.',
                classification=dict(selected_tag_ids=dict(business_domain=['telecom.mobile.sim_only'], topic=['pricing.promotion'])),
                entities=[dict(type='product_entity', name='An open-vocabulary product')],
                search_hints=['What promotional terms apply?'])


def test_derivation_and_json_roundtrip(payload, taxonomy):
    result = validate_classification(payload, taxonomy)
    assert result.classification.selected_tag_ids.topic == ['pricing.promotion']
    assert result.classification.expanded_tag_ids.topic == ['pricing', 'pricing.promotion']
    assert result.classification.selected_tag_ids.customer_activity == []
    assert result.entities[0].name == payload['entities'][0]['name']
    assert result.classifier.provider == result.classifier.model == result.classifier.prompt_version == 'not_run'
    assert result.review.status == 'pending'
    assert validate_classification(result.model_dump_json(), taxonomy) == result
    assert payload['classification'].get('expanded_tag_ids') is None


def test_no_taxonomy_no_validation(payload):
    with pytest.raises(ValidationError, match='taxonomy context'):
        ClassificationResult.model_validate(payload)


def test_derived_expansion_cannot_be_supplied_arbitrarily(payload, taxonomy):
    payload['classification']['expanded_tag_ids'] = dict(topic=['pricing.promotion'])
    with pytest.raises(ValidationError, match='exactly match'):
        validate_classification(payload, taxonomy)


@pytest.mark.parametrize('problem', ['unknown_tag', 'wrong_dimension', 'version', 'extra_field', 'review', 'partial_not_run', 'empty_summary', 'confidence'])
def test_invalid_result_rejected(payload, taxonomy, problem):
    if problem == 'unknown_tag':
        payload['classification']['selected_tag_ids']['topic'] = ['made_up']
    elif problem == 'wrong_dimension':
        payload['classification']['selected_tag_ids']['topic'] = ['telecom']
    elif problem == 'version':
        payload['taxonomy_version'] = '2.0.0'
    elif problem == 'extra_field':
        payload['classification']['selected_tag_ids']['product_entity'] = ['Open product']
    elif problem == 'review':
        payload['review'] = dict(status='auto_approved')
    elif problem == 'partial_not_run':
        payload['classifier'] = dict(provider='openai', model='not_run', prompt_version='not_run')
    elif problem == 'empty_summary':
        payload['summary'] = ' '
    else:
        payload['confidence'] = 0.99
    with pytest.raises(ValidationError):
        validate_classification(payload, taxonomy)


@pytest.mark.parametrize('digest', ['a' * 63, 'a' * 65, 'g' * 64, 'sha256:' + 'a' * 64, '', 123])
def test_invalid_sha256(payload, taxonomy, digest):
    payload['source_sha256'] = digest
    with pytest.raises(ValidationError):
        validate_classification(payload, taxonomy)


def test_hash_normalized_and_a1_linkage(payload, taxonomy):
    payload['source_sha256'] = 'B' * 64
    source = dict(document_id=payload['document_id'], sha256='b' * 64)
    assert validate_classification(payload, taxonomy, manifest_record=source).source_sha256 == 'b' * 64
    for wrong in (dict(source, sha256='c' * 64), dict(source, document_id='doc_' + 'c' * 20), {}):
        with pytest.raises(ValidationError):
            validate_classification(payload, taxonomy, manifest_record=wrong)


@pytest.mark.parametrize('doc_id', ['../../secret', 'doc_' + 'a' * 19, 'document_123', 'doc_' + 'G' * 20])
def test_document_id_matches_a1_format(payload, taxonomy, doc_id):
    payload['document_id'] = doc_id
    with pytest.raises(ValidationError):
        validate_classification(payload, taxonomy)


def test_parent_only_and_empty_dimensions(payload, taxonomy):
    payload['classification']['selected_tag_ids'] = dict(topic=['pricing'])
    result = validate_classification(payload, taxonomy)
    assert result.classification.expanded_tag_ids.topic == ['pricing']
    payload['classification']['selected_tag_ids'] = {}
    assert not any(validate_classification(payload, taxonomy).classification.expanded_tag_ids.model_dump().values())


def test_schema_export_and_vocabulary_binding(tmp_path, taxonomy):
    generic = classification_json_schema()
    bound = classification_json_schema(taxonomy)
    assert generic['additionalProperties'] is False
    assert bound['properties']['taxonomy_version']['const'] == taxonomy.version
    assert bound['$defs']['TagIds']['properties']['topic']['items']['enum'] == sorted(node.id for node in taxonomy.dimensions['topic'].nodes)
    assert bound['$defs']['ClassificationTags']['properties']['expanded_tag_ids']['readOnly']
    path = export_classification_schema(tmp_path / 'schema.json', taxonomy)
    assert json.loads(path.read_text(encoding='utf-8')) == bound
    assert 'enum' not in generic['$defs']['TagIds']['properties']['topic']['items']


def test_shipped_schema_matches_current_vocabulary(taxonomy):
    schema = json.loads((ROOT / 'src/agentic_rag/_legacy_data/tangerine/classification.schema.json').read_text(encoding='utf-8'))
    assert schema == classification_json_schema(taxonomy)
