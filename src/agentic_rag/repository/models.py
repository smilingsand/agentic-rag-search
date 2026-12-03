"""Serializable document identity, asset integrity and derived-text locations."""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, InstanceOf, ValidationInfo, model_validator

from agentic_rag.classification.models import SourceHash, ClassificationResult
from agentic_rag.domain.contracts import Id, UnitRef
from .identity import DocumentId

_EVIDENCE_TOKEN=object()


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)


class PublishedIdentity(Model):
    kb_id: Id
    publication_id: Id
    generation_id: Id
    session_id: Id
    manifest_sha256: SourceHash
    unit: UnitRef


class DocumentReference(Model):
    document_id: DocumentId
    title: str = Field(min_length=1)
    source_type: Literal['html','pdf','docx','md','txt','unknown']
    source_path: str
    markdown_path: str | None
    source_sha256: SourceHash
    published: PublishedIdentity | None = None

    @model_validator(mode='after')
    def published_identity(self):
        if self.published and (self.published.unit.version.kb_id != self.published.kb_id
                or self.published.unit.version.document_id != self.document_id):
            raise ValueError('Published reference identity differs')
        return self


class AssetAvailability(Model):
    status: Literal['available','missing','not_registered']
    expected_sha256: SourceHash | None = None


class DocumentRecord(Model):
    document_reference: DocumentReference
    original_url: str | None = None
    source_size_bytes: int | None = Field(default=None, ge=0)
    artifact_availability: dict[str, AssetAvailability]
    classification_status: Literal['available','missing','invalid','path_invalid','unreadable']
    # A2 already validated this instance with its taxonomy/manifest context.
    # Do not re-run taxonomy-dependent validators without that context here.
    classification_metadata: InstanceOf[ClassificationResult] | None = None


class DocumentPosition(Model):
    document_id: DocumentId
    location_type: Literal['line_range','section'] = 'line_range'
    start_line: int | None = Field(default=None, strict=True, ge=1)
    end_line: int | None = Field(default=None, strict=True, ge=1)
    section_id: str | None = Field(default=None, min_length=1)

    @model_validator(mode='after')
    def consistent(self):
        if self.location_type=='line_range':
            if self.start_line is None or self.end_line is None or self.end_line<self.start_line or self.section_id is not None:
                raise ValueError('Inclusive line interval required')
        elif not self.section_id or not self.section_id.strip() or self.start_line is not None or self.end_line is not None:
            raise ValueError('Sections need a real identifier and no fabricated line interval')
        return self


class AssetIntegrity(Model):
    status: Literal['verified','metadata_only','not_available','not_registered','missing','mismatch','path_invalid','unreadable']
    expected_sha256: SourceHash | None = None
    actual_sha256: SourceHash | None = None
    error_code: str | None = None


class IntegrityReport(Model):
    document_id: DocumentId
    level: Literal['metadata','content']
    status: Literal['verified','metadata_only','incomplete','failed']
    assets: dict[str, AssetIntegrity]


class MarkdownContent(Model):
    document_reference: DocumentReference
    text: str
    line_count: int = Field(ge=0)
    artifact_sha256: SourceHash
    source_integrity: Literal['verified'] = 'verified'
    markdown_integrity: Literal['verified','not_available']


class EvidenceReference(Model):
    document_reference: DocumentReference
    position: DocumentPosition
    artifact_sha256: SourceHash
    excerpt: str
    location_basis: Literal['derived_markdown_lines'] = 'derived_markdown_lines'

    @model_validator(mode='after')
    def matching_identity(self, info: ValidationInfo):
        if self.position.document_id != self.document_reference.document_id or self.position.location_type!='line_range':
            raise ValueError('Evidence must refer to matching supported document coordinates')
        if (info.context or {}).get('verified_evidence') is not _EVIDENCE_TOKEN:
            raise ValueError('Construct verified evidence through the repository, not untrusted JSON')
        return self
