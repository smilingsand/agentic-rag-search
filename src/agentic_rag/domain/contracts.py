"""M0.1 storage-neutral contracts. Scope is trusted only when issued by the application.

References and validation here do not implement authorization, persistence, or a ledger.
"""
from typing import Annotated, Literal, Protocol
from pydantic import BaseModel, ConfigDict, Field, model_validator

Id = Annotated[str, Field(min_length=1, pattern=r"^\S+$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

class ContractError(Exception): pass
class KBScopeViolation(ContractError): pass
class MissingVersion(ContractError): pass
class InvalidAssetReference(ContractError): pass
class PublicationConflict(ContractError): pass
class StaleQuerySession(ContractError): pass

class Model(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

class KnowledgeBase(Model):
    kb_id: Id
    name: str = Field(min_length=1)
    status: Literal["active", "disabled"]
    config_revision: Id

class Document(Model):
    kb_id: Id
    document_id: Id
    source_locator: str = Field(min_length=1)
    source_base: str | None = None

class VersionRef(Model):
    kb_id: Id
    document_id: Id
    version_id: Id

class AssetRef(Model):
    kb_id: Id
    asset_id: Id
    sha256: Sha256
    storage_ref: Id  # opaque, resolved by a trusted repository

class DocumentVersion(Model):
    ref: VersionRef
    source_sha256: Sha256
    source_asset: AssetRef
    previous_version_id: Id | None = None

    @model_validator(mode="after")
    def validate_source(self):
        if self.source_asset.kb_id != self.ref.kb_id or self.source_asset.sha256 != self.source_sha256:
            raise InvalidAssetReference("source asset KB/hash mismatch")
        if self.previous_version_id == self.ref.version_id:
            raise MissingVersion("version cannot precede itself")
        return self

class ProcessingRevision(Model):
    revision_id: Id
    version: VersionRef
    processor: str = Field(min_length=1)
    processor_version: str = Field(min_length=1)

class DerivedAsset(Model):
    ref: AssetRef
    version: VersionRef
    processing_revision_id: Id
    kind: Literal["markdown", "docling_json"]
    processor: str = Field(min_length=1)
    processor_version: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_kb(self):
        if self.ref.kb_id != self.version.kb_id:
            raise InvalidAssetReference("derived asset KB mismatch")
        return self

class UnitRef(Model):
    version: VersionRef
    unit_id: Id
    content_revision_id: Id
    content_asset: AssetRef

    @model_validator(mode="after")
    def validate_kb(self):
        if self.content_asset.kb_id != self.version.kb_id:
            raise InvalidAssetReference("unit asset KB mismatch")
        return self

class RetrievalUnit(Model):
    ref: UnitRef
    kind: Literal["whole_document", "section", "subsection"]
    locator: str = Field(min_length=1)
    parent_unit_id: Id | None = None

class DocumentRelation(Model):
    relation_id: Id
    source: VersionRef
    target_locator: str = Field(min_length=1)
    target: VersionRef | None = None
    kind: Literal["links_to"] = "links_to"

    @model_validator(mode="after")
    def validate_kb(self):
        if self.target is not None and self.target.kb_id != self.source.kb_id:
            raise KBScopeViolation("relation crosses KB")
        return self

class IndexDefinition(Model):
    kb_id: Id
    index_definition_id: Id
    backend: Id
    strategy: Id
    schema_version: Id

class IndexGeneration(Model):
    kb_id: Id
    generation_id: Id
    index_definition_id: Id
    schema_version: Id
    generation_number: int = Field(ge=1)
    physical_index_name: str = Field(min_length=1)

class Publication(Model):
    kb_id: Id
    publication_id: Id
    generation_id: Id
    manifest: AssetRef
    status: Literal["preparing", "ready", "aborted"]

    @model_validator(mode="after")
    def validate_manifest(self):
        if self.manifest.kb_id != self.kb_id:
            raise InvalidAssetReference("manifest KB mismatch")
        return self

class KBHead(Model):
    kb_id: Id
    active_publication_id: Id | None
    revision: int = Field(ge=0)

class ActivationRequest(Model):
    kb_id: Id
    candidate_publication_id: Id
    operation_id: Id
    expected_revision: int = Field(ge=0)
    expected_publication_id: Id | None

class ActivationResult(Model):
    status: Literal["activated", "conflict"]
    head: KBHead

class DocumentJobResult(Model):
    document_id: Id
    status: Literal["pending", "succeeded", "failed"]
    error_code: str | None = None

class ProcessingJob(Model):
    kb_id: Id
    job_id: Id
    operation_id: Id
    status: Literal["pending", "running", "succeeded", "partial", "failed"]
    document_results: tuple[DocumentJobResult, ...] = ()

class QueryScope(Model):
    kb_id: Id
    publication_id: Id
    generation_id: Id
    session_id: Id
    lease_id: Id

class QuerySession(Model):
    scope: QueryScope

class PublicationUnits(Model):
    """Resolved manifest view, obtained from the trusted publication repository."""
    kb_id: Id
    publication_id: Id
    generation_id: Id
    units: tuple[UnitRef, ...]

class SearchHit(Model):
    unit: UnitRef
    title: str
    score: float = Field(ge=0, allow_inf_nan=False)

class EvidenceSourceRef(Model):
    publication_id: Id
    unit: UnitRef
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)

    @model_validator(mode="after")
    def validate_lines(self):
        if self.end_line < self.start_line:
            raise ValueError("invalid line range")
        return self


def validate_unit(scope: QueryScope, ref: UnitRef, manifest: PublicationUnits) -> None:
    """Check KB and exact version/revision membership in a trusted manifest.

    Caller must obtain scope and manifest from trusted session/publication resolution.
    """
    if (manifest.kb_id, manifest.publication_id, manifest.generation_id) != (scope.kb_id, scope.publication_id, scope.generation_id):
        raise KBScopeViolation("manifest does not match session scope")
    if ref.version.kb_id != scope.kb_id:
        raise KBScopeViolation("unit belongs to another KB")
    if ref not in manifest.units:
        raise MissingVersion("unit version or content revision not in publication")


def validate_asset(version: VersionRef, revision: ProcessingRevision, asset: DerivedAsset) -> None:
    if revision.version != version or asset.version != version:
        raise MissingVersion("processing or asset source version mismatch")
    if asset.processing_revision_id != revision.revision_id:
        raise InvalidAssetReference("asset processing revision mismatch")


class KnowledgeBaseRepository(Protocol):
    def get(self, kb_id: str) -> KnowledgeBase: ...
class DocumentRepository(Protocol):
    def get_version(self, scope: QueryScope, ref: VersionRef) -> DocumentVersion: ...
class AssetRepository(Protocol):
    def read(self, scope: QueryScope, ref: AssetRef) -> bytes: ...
class PublicationRepository(Protocol):
    def get_head(self, kb_id: str) -> KBHead: ...
    def activate(self, request: ActivationRequest) -> ActivationResult: ...
class IndexReader(Protocol):
    def search(self, scope: QueryScope, query: str) -> tuple[SearchHit, ...]: ...
class IndexManager(Protocol):
    def build(self, definition: IndexDefinition, *, operation_id: str, expected_revision: int) -> IndexGeneration: ...
class RetrievalService(Protocol):
    def search(self, scope: QueryScope, query: str) -> tuple[SearchHit, ...]: ...
    def read(self, scope: QueryScope, ref: UnitRef) -> EvidenceSourceRef: ...
    def find(self, scope: QueryScope, ref: UnitRef, query: str) -> tuple[EvidenceSourceRef, ...]: ...
class QuerySessionProvider(Protocol):
    def open(self, kb_id: str) -> QuerySession: ...
    def close(self, session_id: str) -> None: ...

