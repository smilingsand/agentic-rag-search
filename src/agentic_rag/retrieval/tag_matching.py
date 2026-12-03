"""Deterministic token phrase matching, independent of OpenSearch DSL."""

from dataclasses import asdict, dataclass
import re

from agentic_rag.classification.taxonomy import DIMENSIONS, Taxonomy
from agentic_rag.indexing.document_index import IndexingError


def normalized(text: str) -> str:
    return ' '.join(re.findall(r'[^\W_]+', text.casefold(), flags=re.UNICODE))


def contains_phrase(query: str, phrase: str) -> bool:
    return f' {phrase} ' in f' {query} '


def owners(taxonomy):
    return {node.id: dimension for dimension, spec in taxonomy.dimensions.items() for node in spec.nodes}


def validate_aliases(config, taxonomy):
    known = owners(taxonomy)
    if set(config.tags.aliases) - set(DIMENSIONS):
        raise ValueError('Unknown alias dimension')
    for dimension, aliases in config.tags.aliases.items():
        for tag_id, phrases in aliases.items():
            if known.get(tag_id) != dimension or not phrases:
                raise ValueError('Invalid alias target')
            if len(set(normalized(phrase) for phrase in phrases)) != len(phrases):
                raise ValueError('Duplicate normalized alias')
            for phrase in phrases:
                if (not isinstance(phrase, str) or len(normalized(phrase)) < 3
                        or not re.fullmatch(r'[\w\s-]+', phrase, flags=re.UNICODE)
                        or normalized(phrase) in {'the', 'and', 'how', 'what', 'why', 'can', 'with'}):
                    raise ValueError('Invalid alias phrase')
    if any(not normalized(value) for value in config.entities.generic_names):
        raise ValueError('Invalid generic entity name')


@dataclass(frozen=True)
class TagMatch:
    dimension: str
    tag_id: str
    match_source: str
    matched_phrase: str
    match_strength: float
    explicit_user_condition: bool = False

    def to_dict(self):
        return asdict(self)


def match_tags(query: str, taxonomy: Taxonomy, config, *, explicit_tags=None) -> list[TagMatch]:
    """No children are inferred. Explicit tags are also soft, never filters."""
    known = owners(taxonomy)
    text, found = normalized(query), {}
    if config.tags.matching_enabled:
        for dimension, spec in taxonomy.dimensions.items():
            for node in spec.nodes:
                label = normalized(node.label)
                if label and contains_phrase(text, label):
                    found[node.id] = TagMatch(dimension, node.id, 'label', node.label, 1.0)
                for alias in config.tags.aliases.get(dimension, {}).get(node.id, []):
                    if contains_phrase(text, normalized(alias)) and node.id not in found:
                        found[node.id] = TagMatch(dimension, node.id, 'alias', alias, 0.9)
    explicit_tags = explicit_tags or {}
    if not isinstance(explicit_tags, dict) or set(explicit_tags) - set(DIMENSIONS):
        raise IndexingError('EXPLICIT_TAGS_INVALID')
    for dimension, ids in explicit_tags.items():
        if (not isinstance(ids, list) or any(not isinstance(tag_id, str) for tag_id in ids)
                or len(ids) != len(set(ids))
                or any(known.get(tag_id) != dimension for tag_id in ids)):
            raise IndexingError('EXPLICIT_TAGS_INVALID')
        for tag_id in ids:
            found[tag_id] = TagMatch(dimension, tag_id, 'explicit_tag', tag_id, 1.0, True)
    # Query frontier: labels on the same ancestor path do not stack.
    ancestors = {parent for tag_id in found for parent in taxonomy.ancestors(tag_id)}
    found = {tag_id: item for tag_id, item in found.items() if tag_id not in ancestors}
    result = []
    for dimension in DIMENSIONS:
        matches = sorted((item for item in found.values() if item.dimension == dimension),
                         key=lambda item: (not item.explicit_user_condition, -item.match_strength, item.tag_id))
        if sum(item.explicit_user_condition for item in matches) > config.tags.max_candidates_per_dimension:
            raise IndexingError('TOO_MANY_EXPLICIT_TAGS')
        result.extend(matches[:config.tags.max_candidates_per_dimension])
    return result


def match_entities(query, names, config):
    text, generic = normalized(query), {normalized(value) for value in config.entities.generic_names}
    # Choose longest phrases first; one generic word cannot add another entity
    # clause when it is already part of a matched specific product name.
    candidates = sorted(set(names), key=lambda name: (-len(normalized(name).split()), name.casefold(), name))
    result, seen = [], set()
    for name in candidates:
        phrase = normalized(name)
        if not phrase or phrase in seen or not contains_phrase(text, phrase):
            continue
        if any(contains_phrase(item['normalized_name'], phrase) for item in result):
            continue
        is_generic = len(phrase.split()) == 1 and (phrase in generic or len(phrase) < 4)
        result.append(dict(name=name, normalized_name=phrase, generic=is_generic,
                           weight_factor=config.entities.generic_weight_factor if is_generic else 1.0))
        seen.add(phrase)
        if len(result) >= config.entities.max_matches:
            break
    return result
