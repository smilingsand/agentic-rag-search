"""Independent field selection plus backwards-compatible experiment presets."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
import yaml

from agentic_rag.classification.taxonomy import Taxonomy, UniqueSafeLoader
from agentic_rag.config import Settings
from agentic_rag.indexing.document_index import IndexingError

StrategyName = Literal['B0', 'B1', 'B2', 'B3', 'B4']
STRATEGY_FIELDS = {
    'B0': ['body'], 'B1': ['body', 'title'], 'B2': ['body', 'title', 'summary'],
    'B3': ['body', 'title', 'entities.name'],
    'B4': ['body', 'title', 'summary', 'entities.name', 'search_hints']}


class ConfigModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)


class Strategy(ConfigModel):
    fields: list[str]
    tags: bool = Field(strict=True)


class TagConfig(ConfigModel):
    selected_boost: float = Field(strict=True, gt=0, le=10, allow_inf_nan=False)
    ancestor_boost: float = Field(strict=True, ge=0, le=10, allow_inf_nan=False)
    max_boost: float = Field(strict=True, gt=0, le=10, allow_inf_nan=False)
    matching_enabled: bool = Field(strict=True)
    max_candidates_per_dimension: int = Field(strict=True, ge=1, le=8)
    aliases: dict[str, dict[str, list[str]]]

    @model_validator(mode='after')
    def lower_ancestor(self):
        if self.ancestor_boost >= self.selected_boost:
            raise ValueError('Ancestor boost must be lower than selected boost')
        return self


class EntityConfig(ConfigModel):
    generic_names: list[str]
    generic_weight_factor: float = Field(strict=True, gt=0, lt=1, allow_inf_nan=False)
    max_matches: int = Field(strict=True, ge=1, le=16)


class TextField(ConfigModel):
    enabled: bool = Field(strict=True)
    weight: float = Field(strict=True, gt=0, le=10, allow_inf_nan=False)


class TagField(ConfigModel):
    enabled: bool = Field(strict=True)
    selected_boost: float = Field(strict=True, gt=0, le=10, allow_inf_nan=False)
    ancestor_boost: float = Field(strict=True, ge=0, le=10, allow_inf_nan=False)
    max_boost: float = Field(strict=True, gt=0, le=10, allow_inf_nan=False)

    @model_validator(mode='after')
    def lower_ancestor(self):
        if self.ancestor_boost >= self.selected_boost:
            raise ValueError('Ancestor boost must be lower than selected boost')
        return self


class FieldSelection(ConfigModel):
    body: TextField
    title: TextField
    summary: TextField
    entities: TextField
    tags: TagField
    search_hints: TextField

    @model_validator(mode='after')
    def text_required(self):
        if not self.text_fields:
            raise ValueError('At least one non-Tag field must be enabled')
        return self

    @property
    def text_fields(self):
        return [name for name in ('body', 'title', 'summary', 'entities.name', 'search_hints')
                if getattr(self, 'entities' if name == 'entities.name' else name).enabled]

    @property
    def weights(self):
        return {name: getattr(self, 'entities' if name == 'entities.name' else name).weight
                for name in ('body', 'title', 'summary', 'entities.name', 'search_hints')}

    @property
    def is_body_baseline(self):
        return self.text_fields == ['body'] and self.body.weight == 1 and not self.tags.enabled


class RetrievalConfig(ConfigModel):
    version: Literal['a3.2-v1', 'a3.2.1-v1']
    default_strategy: StrategyName
    top_k: int = Field(strict=True, ge=1, le=100)
    field_weights: dict[str, float]
    strategies: dict[StrategyName, Strategy]
    tags: TagConfig
    entities: EntityConfig
    fields: FieldSelection | None = None

    @field_validator('field_weights', mode='before')
    @classmethod
    def numeric_weights(cls, value):
        if not isinstance(value, dict) or any(type(weight) not in (int, float) for weight in value.values()):
            raise ValueError('Numeric weights required')
        return value

    @model_validator(mode='after')
    def fixed_contract(self):
        import math
        if self.version == 'a3.2.1-v1' and self.fields is None:
            raise ValueError('Six independent fields required for a3.2.1')
        if self.version == 'a3.2-v1' and self.fields is not None:
            raise ValueError('Use a3.2.1 version for independent fields')
        # The legacy keys below describe experiment presets only. They impose
        # no restrictions on the separate default FieldSelection.
        if set(self.strategies) != set(STRATEGY_FIELDS) or set(self.field_weights) != set(STRATEGY_FIELDS['B4']):
            raise ValueError('All five strategies and exact field weights required')
        if any(not math.isfinite(weight) or not 0 < weight <= 10 for weight in self.field_weights.values()):
            raise ValueError('Weights must be finite and positive')
        if self.field_weights['body'] != 1:
            raise ValueError('Keep body weight 1 for comparable starting baseline')
        for name, fields in STRATEGY_FIELDS.items():
            strategy = self.strategies[name]
            if strategy.fields != fields or strategy.tags != (name in {'B3', 'B4'}):
                raise ValueError('Strategy field sets and tag membership are fixed')
        return self

    def resolve_fields(self, preset=None) -> FieldSelection:
        if preset is None and self.fields is not None:
            return self.fields
        name = self.default_strategy if preset is None else preset
        if not isinstance(name, str) or name not in self.strategies:
            raise IndexingError('STRATEGY_UNKNOWN')
        definition = self.strategies[name]
        values = {('entities' if field == 'entities.name' else field):
                  dict(enabled=field in definition.fields, weight=self.field_weights[field])
                  for field in STRATEGY_FIELDS['B4']}
        values['tags'] = dict(enabled=definition.tags, selected_boost=self.tags.selected_boost,
                              ancestor_boost=self.tags.ancestor_boost, max_boost=self.tags.max_boost)
        return FieldSelection.model_validate(values)

    def effective(self, fields: FieldSelection):
        """A query-local view; never mutate stored defaults/preset parameters."""
        return self.model_copy(update={'field_weights': fields.weights,
            'tags': self.tags.model_copy(update={name: getattr(fields.tags, name)
                for name in ('selected_boost', 'ancestor_boost', 'max_boost')})})


def project_file(path, settings: Settings) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else settings.project_root / candidate


def load_config(settings: Settings, taxonomy: Taxonomy, path='src/agentic_rag/_legacy_data/retrieval.yaml') -> RetrievalConfig:
    from .tag_matching import validate_aliases
    try:
        payload = yaml.load(project_file(path, settings).read_text(encoding='utf-8-sig'), Loader=UniqueSafeLoader)
        result = RetrievalConfig.model_validate(payload)
        validate_aliases(result, taxonomy)
        return result
    except (OSError, ValueError, TypeError, yaml.YAMLError):
        raise IndexingError('RETRIEVAL_CONFIG_INVALID') from None
