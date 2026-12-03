from copy import deepcopy
from pathlib import Path

import pytest
from pydantic import ValidationError
import yaml

from agentic_rag.classification.taxonomy import DIMENSIONS, Taxonomy, TaxonomyError, load_taxonomy

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def vocabulary_data():
    return yaml.safe_load((ROOT / 'src/agentic_rag/_legacy_data/tangerine/taxonomy.yaml').read_text(encoding='utf-8'))


@pytest.fixture
def taxonomy(vocabulary_data):
    return Taxonomy.model_validate(vocabulary_data)


def test_real_vocabulary_load_and_default_path(monkeypatch, tmp_path):
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(ROOT))
    monkeypatch.chdir(tmp_path)
    loaded = load_taxonomy()
    assert loaded.version == '1.0.0'
    assert set(loaded.dimensions) == set(DIMENSIONS)
    assert sum(len(d.nodes) for d in loaded.dimensions.values()) == 49
    assert loaded.ancestors('telecom.internet.nbn') == ('telecom.internet', 'telecom')


def test_relative_custom_path_respects_root(vocabulary_data, tmp_path, monkeypatch):
    (tmp_path / '中文 & 词典.yaml').write_text(yaml.safe_dump(vocabulary_data), encoding='utf-8')
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(tmp_path))
    assert load_taxonomy('中文 & 词典.yaml').version == '1.0.0'


def test_expand_multilabel_parent_and_empty(taxonomy):
    expanded = taxonomy.expand({'business_domain': ['telecom.internet.nbn', 'telecom.mobile'], 'topic': ['pricing']})
    assert expanded['business_domain'] == ['telecom', 'telecom.internet', 'telecom.internet.nbn', 'telecom.mobile']
    assert expanded['topic'] == ['pricing']
    assert expanded['customer_activity'] == expanded['document_type'] == []
    assert taxonomy.expand({}) == {dimension: [] for dimension in DIMENSIONS}


def test_limits_count_selected_frontier_not_inherited(vocabulary_data):
    vocabulary_data['policy']['max_leaf_tags_per_dimension']['business_domain'] = 1
    taxonomy = Taxonomy.model_validate(vocabulary_data)
    assert len(taxonomy.expand({'business_domain': ['telecom.internet.nbn']})['business_domain']) == 3
    assert len(taxonomy.expand({'business_domain': ['telecom', 'telecom.internet.nbn']})['business_domain']) == 3
    assert taxonomy.expand({'business_domain': ['telecom']})['business_domain'] == ['telecom']
    with pytest.raises(TaxonomyError, match='Too many'):
        taxonomy.expand({'business_domain': ['telecom.internet', 'telecom.mobile']})


@pytest.mark.parametrize('selection', [
    {'topic': ['invented']}, {'topic': ['telecom']}, {'product_entity': ['NBN']},
    {'topic': ['pricing', 'pricing']}, {'topic': 'pricing'}, {'topic': [3]},
])
def test_invalid_selections_rejected(taxonomy, selection):
    with pytest.raises(TaxonomyError):
        taxonomy.expand(selection)


@pytest.mark.parametrize('problem', ['duplicate', 'global_duplicate', 'orphan', 'cross_dimension', 'cycle', 'self_cycle'])
def test_bad_graph_rejected(vocabulary_data, problem):
    nodes = vocabulary_data['dimensions']['business_domain']['nodes']
    if problem == 'duplicate':
        nodes.append(deepcopy(nodes[0]))
    elif problem == 'global_duplicate':
        vocabulary_data['dimensions']['topic']['nodes'].append(deepcopy(nodes[0]))
    elif problem == 'orphan':
        nodes[0]['parent'] = 'absent'
    elif problem == 'cross_dimension':
        nodes[0]['parent'] = 'pricing'
    elif problem == 'cycle':
        nodes[0]['parent'] = nodes[2]['id']
    else:
        nodes[0]['parent'] = nodes[0]['id']
    with pytest.raises(ValidationError):
        Taxonomy.model_validate(vocabulary_data)


@pytest.mark.parametrize('limit', [0, -1, True, 1.5, '3'])
def test_limits_positive_strict_integer(vocabulary_data, limit):
    vocabulary_data['policy']['max_leaf_tags_per_dimension']['topic'] = limit
    with pytest.raises(ValidationError):
        Taxonomy.model_validate(vocabulary_data)


@pytest.mark.parametrize('problem', ['version', 'dimension', 'limit_dimension', 'unknown_dimension', 'allow_unknown', 'empty_version'])
def test_required_definitions_and_policy(vocabulary_data, problem):
    if problem == 'version':
        del vocabulary_data['version']
    elif problem == 'empty_version':
        vocabulary_data['version'] = ' '
    elif problem == 'dimension':
        del vocabulary_data['dimensions']['topic']
    elif problem == 'limit_dimension':
        del vocabulary_data['policy']['max_leaf_tags_per_dimension']['topic']
    elif problem == 'unknown_dimension':
        vocabulary_data['dimensions']['product_entity'] = vocabulary_data['dimensions']['topic']
    else:
        vocabulary_data['policy']['allow_unknown_ids'] = True
    with pytest.raises(ValidationError):
        Taxonomy.model_validate(vocabulary_data)


def test_depth_uses_parent_not_dots(vocabulary_data):
    nodes = [{'id': 'node0', 'label': 'Root.with.dots'}]
    nodes.extend({'id': f'node{i}', 'label': str(i), 'parent': f'node{i-1}'} for i in range(1, 1100))
    vocabulary_data['dimensions']['business_domain']['nodes'] = nodes
    loaded = Taxonomy.model_validate(vocabulary_data)
    assert len(loaded.ancestors('node1099')) == 1099
    assert len(loaded.expand({'business_domain': ['node1099']})['business_domain']) == 1100


@pytest.mark.parametrize('raw', ['version: "1"\nversion: "2"', '!!python/object/apply:os.system ["echo forbidden"]', '[one, two]', 'version: ['])
def test_invalid_or_unsafe_yaml(tmp_path, raw):
    path = tmp_path / 'bad.yaml'
    path.write_text(raw, encoding='utf-8')
    with pytest.raises((TaxonomyError, ValidationError)):
        load_taxonomy(path)


def test_unknown_ancestor_id_rejected(taxonomy):
    with pytest.raises(TaxonomyError):
        taxonomy.ancestors('unknown')
