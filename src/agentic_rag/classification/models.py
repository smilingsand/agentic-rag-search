"""Classification contract. Vocabulary-aware validation requires explicit context."""

from collections.abc import Mapping
import json
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationInfo, field_validator, model_validator

from .taxonomy import DIMENSIONS, TagId, Taxonomy, Text

DocumentId = Annotated[str, StringConstraints(pattern=r'^doc_[0-9a-f]{20}$')]
SourceHash = Annotated[str, StringConstraints(pattern=r'^[0-9a-fA-F]{64}$')]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, revalidate_instances='always')


class TagIds(ContractModel):
    business_domain: list[TagId] = Field(default_factory=list)
    document_type: list[TagId] = Field(default_factory=list)
    topic: list[TagId] = Field(default_factory=list)
    customer_activity: list[TagId] = Field(default_factory=list)


def _taxonomy(info: ValidationInfo) -> Taxonomy:
    taxonomy = (info.context or {}).get('taxonomy')
    if not isinstance(taxonomy, Taxonomy):
        raise ValueError('Classification validation requires taxonomy context')
    return taxonomy


class ClassificationTags(ContractModel):
    selected_tag_ids: TagIds
    expanded_tag_ids: TagIds = Field(default_factory=TagIds, description='Derived from selected IDs and the versioned taxonomy; never model-selected', json_schema_extra={'readOnly': True})

    @model_validator(mode='after')
    def derive_ancestors(self, info: ValidationInfo):
        expected = _taxonomy(info).expand(self.selected_tag_ids.model_dump())
        if 'expanded_tag_ids' in self.model_fields_set and self.expanded_tag_ids.model_dump() != expected:
            raise ValueError('expanded_tag_ids must exactly match taxonomy-derived expansion')
        object.__setattr__(self, 'expanded_tag_ids', TagIds.model_validate(expected))
        return self


class Entity(ContractModel):
    type: Text
    name: Text


class Classifier(ContractModel):
    provider: Text = 'not_run'
    model: Text = 'not_run'
    prompt_version: Text = 'not_run'

    @model_validator(mode='after')
    def consistent_not_run(self):
        values = (self.provider, self.model, self.prompt_version)
        if 'not_run' in values and any(value != 'not_run' for value in values):
            raise ValueError('Use not_run consistently for an unexecuted classifier')
        return self


class Review(ContractModel):
    status: Literal['pending', 'approved', 'rejected'] = 'pending'
    flags: list[Text] = Field(default_factory=list)


class ClassificationResult(ContractModel):
    document_id: DocumentId
    source_sha256: SourceHash
    taxonomy_version: Text
    title: Text
    summary: Text
    classification: ClassificationTags
    entities: list[Entity] = Field(default_factory=list)
    search_hints: list[Text] = Field(default_factory=list, description='Potential user search questions, not answers')
    classifier: Classifier = Field(default_factory=Classifier)
    review: Review = Field(default_factory=Review)

    @field_validator('source_sha256')
    @classmethod
    def canonical_hash(cls, value):
        return value.lower()

    @model_validator(mode='after')
    def validate_version_and_source(self, info: ValidationInfo):
        if self.taxonomy_version != _taxonomy(info).version:
            raise ValueError('taxonomy_version does not match loaded vocabulary')
        source = (info.context or {}).get('manifest_record')
        if source is not None:
            # Use A1's actual keys, not a separately invented manifest schema.
            if not isinstance(source, Mapping) or source.get('document_id') != self.document_id:
                raise ValueError('document_id does not match A1 manifest record')
            if source.get('sha256') != self.source_sha256:
                raise ValueError('source_sha256 is stale or does not match A1 sha256')
        return self


def validate_classification(data: Mapping | str, taxonomy: Taxonomy, *, manifest_record: Mapping | None = None) -> ClassificationResult:
    """Validate dict/JSON, derive ancestors, optionally bind to an A1 record."""
    context = dict(taxonomy=taxonomy, manifest_record=manifest_record)
    if isinstance(data, str):
        return ClassificationResult.model_validate_json(data, context=context)
    return ClassificationResult.model_validate(data, context=context)


def classification_json_schema(taxonomy: Taxonomy | None = None) -> dict:
    """Export validation schema, optionally binding allowed IDs and version.

    Graph-dependent checks and manifest identity still require Python validation.
    This is standard JSON Schema, not a provider-specific strict-output adapter.
    """
    schema = ClassificationResult.model_json_schema(mode='validation')
    schema['$schema'] = 'https://json-schema.org/draft/2020-12/schema'
    if taxonomy is not None:
        schema['properties']['taxonomy_version']['const'] = taxonomy.version
        for dimension in DIMENSIONS:
            prop = schema['$defs']['TagIds']['properties'][dimension]
            prop['items']['enum'] = sorted(node.id for node in taxonomy.dimensions[dimension].nodes)
            prop['uniqueItems'] = True
    return schema


def export_classification_schema(path: Path, taxonomy: Taxonomy | None = None) -> Path:
    """Explicitly write a schema artifact; does not write classification records."""
    path.write_text(json.dumps(classification_json_schema(taxonomy), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return path
