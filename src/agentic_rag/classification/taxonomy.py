"""Controlled vocabulary and explicit-parent hierarchy; entirely local and read-only."""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StringConstraints, model_validator
import yaml

from agentic_rag.config import Settings, load_settings

DIMENSIONS = ('business_domain', 'document_type', 'topic', 'customer_activity')
Dimension = Literal['business_domain', 'document_type', 'topic', 'customer_activity']
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
TagId = Annotated[str, StringConstraints(min_length=1, pattern=r'^\S+$')]


class TaxonomyError(ValueError):
    """Invalid vocabulary or selection. Never creates a new ID automatically."""


class VocabularyModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)


class Node(VocabularyModel):
    id: TagId
    label: Text
    parent: TagId | None = None


class DimensionSpec(VocabularyModel):
    label: Text
    description: Text
    nodes: tuple[Node, ...] = Field(min_length=1)


class Policy(VocabularyModel):
    allow_unknown_ids: Literal[False]
    allow_multiple_labels: Literal[True]
    allow_empty_dimensions: Literal[True]
    infer_ancestors: Literal[True]
    max_leaf_tags_per_dimension: dict[Dimension, Annotated[int, Field(strict=True, gt=0)]]
    entity_names_are_open_vocabulary: Literal[True]

    @model_validator(mode='after')
    def all_limits(self):
        if set(self.max_leaf_tags_per_dimension) != set(DIMENSIONS):
            raise ValueError('max_leaf_tags_per_dimension must contain all four dimensions')
        return self


class Taxonomy(VocabularyModel):
    version: Text
    language: Text
    policy: Policy
    dimensions: dict[Dimension, DimensionSpec]
    _nodes: dict[str, Node] = PrivateAttr(default_factory=dict)
    _owners: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode='after')
    def validate_graph(self):
        if set(self.dimensions) != set(DIMENSIONS):
            raise ValueError('Taxonomy must contain exactly the four controlled dimensions')
        nodes, owners = {}, {}
        for dimension, spec in self.dimensions.items():
            for node in spec.nodes:
                if node.id in nodes:
                    raise ValueError(f'Duplicate globally unique tag ID: {node.id}')
                nodes[node.id], owners[node.id] = node, dimension
        for node in nodes.values():
            if node.parent is not None:
                if node.parent not in nodes:
                    raise ValueError(f'Orphan tag: {node.id}')
                if owners[node.id] != owners[node.parent]:
                    raise ValueError(f'Cross-dimension parent: {node.id}')
        # Iterative traversal handles arbitrarily deep trees without recursion.
        done = set()
        for tag_id in nodes:
            chain, current = set(), tag_id
            while current is not None and current not in done:
                if current in chain:
                    raise ValueError(f'Cycle in taxonomy at: {current}')
                chain.add(current)
                current = nodes[current].parent
            done.update(chain)
        self._nodes.update(nodes)
        self._owners.update(owners)
        return self

    def ancestors(self, tag_id: str) -> tuple[str, ...]:
        """Return nearest parent first, excluding the node itself."""
        if tag_id not in self._nodes:
            raise TaxonomyError(f'Unknown tag ID: {tag_id}')
        ancestors = []
        parent = self._nodes[tag_id].parent
        while parent is not None:
            ancestors.append(parent)
            parent = self._nodes[parent].parent
        return tuple(ancestors)

    def expand(self, selected: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
        """Validate explicit selections; return sorted IDs including ancestors.

        Limits apply to the most specific selected nodes (selection frontier),
        so selecting a parent alone consumes one slot, not zero.
        """
        if not isinstance(selected, Mapping) or set(selected) - set(DIMENSIONS):
            raise TaxonomyError('Unknown controlled dimension')
        expanded = {}
        for dimension in DIMENSIONS:
            ids = selected.get(dimension, [])
            if not isinstance(ids, (list, tuple)) or any(not isinstance(x, str) for x in ids):
                raise TaxonomyError(f'{dimension} selections must be an array of tag IDs')
            if len(ids) != len(set(ids)):
                raise TaxonomyError(f'Duplicate selected IDs in {dimension}')
            for tag_id in ids:
                if tag_id not in self._nodes:
                    raise TaxonomyError(f'Unknown tag ID: {tag_id}')
                if self._owners[tag_id] != dimension:
                    raise TaxonomyError(f'Tag belongs to a different dimension: {tag_id}')
            ancestors = {ancestor for tag_id in ids for ancestor in self.ancestors(tag_id)}
            frontier = set(ids) - ancestors
            if len(frontier) > self.policy.max_leaf_tags_per_dimension[dimension]:
                raise TaxonomyError(f'Too many selected branches in {dimension}')
            expanded[dimension] = sorted(set(ids) | ancestors)
        return expanded


class UniqueSafeLoader(yaml.SafeLoader):
    """YAML's default last-key-wins behavior would hide dictionary mistakes."""


def _unique_mapping(loader, node, deep=False):
    result = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str) or key in result:
            raise TaxonomyError('Duplicate or non-string YAML mapping key')
        result[key] = loader.construct_object(value_node, deep=deep)
    return result


UniqueSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def load_taxonomy(path: Path | str | None = None, *, settings: Settings | None = None) -> Taxonomy:
    settings = settings or load_settings()
    candidate = Path(path) if path is not None else Path('src/agentic_rag/_legacy_data/tangerine/taxonomy.yaml')
    if not candidate.is_absolute():
        candidate = settings.project_root / candidate
    try:
        data = yaml.load(candidate.read_text(encoding='utf-8-sig'), Loader=UniqueSafeLoader)
    except yaml.YAMLError as exc:
        raise TaxonomyError('Invalid or unsupported YAML') from exc
    if not isinstance(data, dict):
        raise TaxonomyError('Taxonomy must be a YAML mapping')
    return Taxonomy.model_validate(data)
