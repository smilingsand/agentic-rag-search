"""Offline checks of platform contract boundaries using synthetic sources."""
import hashlib
from pathlib import Path

import pytest
from pydantic import ValidationError
from agentic_rag.domain.contracts import (
    AssetRef, Document, DocumentRelation, DocumentVersion, DerivedAsset,
    EvidenceSourceRef, InvalidAssetReference, KBScopeViolation, KnowledgeBase,
    MissingVersion, ProcessingRevision, PublicationUnits, QueryScope, RetrievalUnit, SearchHit,
    UnitRef, VersionRef, validate_asset, validate_unit,
)

FIXTURES = Path(__file__).parents[1] / "fixtures" / "m0_1"
def digest(data): return hashlib.sha256(data).hexdigest()

def make_unit(kb="kb-c", doc="doc-1", version="v1", revision="r1"):
    ref = VersionRef(kb_id=kb, document_id=doc, version_id=version)
    asset = AssetRef(kb_id=kb, asset_id="asset-1", sha256=digest(b"content"), storage_ref="opaque-1")
    return UnitRef(version=ref, unit_id="unit-1", content_revision_id=revision, content_asset=asset)

def scope():
    return QueryScope(kb_id="kb-c", publication_id="p1", generation_id="g1", session_id="s1", lease_id="l1")

def test_independent_documents_can_share_hash_and_name():
    source = (FIXTURES / "kb_c/index.md").read_bytes()
    a = Document(kb_id="kb-c", document_id="a", source_locator="folder/index.md")
    b = Document(kb_id="kb-c", document_id="b", source_locator="other/index.md")
    va = DocumentVersion(ref=VersionRef(kb_id="kb-c", document_id=a.document_id, version_id="v1"), source_sha256=digest(source), source_asset=AssetRef(kb_id="kb-c", asset_id="s1", sha256=digest(source), storage_ref="immutable-1"))
    vb = DocumentVersion(ref=VersionRef(kb_id="kb-c", document_id=b.document_id, version_id="v2"), source_sha256=digest(source), source_asset=AssetRef(kb_id="kb-c", asset_id="s2", sha256=digest(source), storage_ref="immutable-2"))
    assert va.source_sha256 == vb.source_sha256 and va.ref.document_id != vb.ref.document_id
    assert a.model_copy(update={"source_locator": "moved/index.md"}).document_id == va.ref.document_id
    assert "path" not in va.model_dump()

def test_revision_and_version_are_independent_and_mismatches_fail():
    unit = make_unit()
    r1 = ProcessingRevision(revision_id="r1", version=unit.version, processor="parser", processor_version="1")
    r2 = ProcessingRevision(revision_id="r2", version=unit.version, processor="parser", processor_version="2")
    asset = DerivedAsset(ref=unit.content_asset, version=unit.version, processing_revision_id="r1", kind="markdown", processor="parser", processor_version="1")
    validate_asset(unit.version, r1, asset)
    with pytest.raises(InvalidAssetReference): validate_asset(unit.version, r2, asset)
    with pytest.raises(MissingVersion): validate_asset(make_unit(version="v2").version, r1, asset)
    assert r1.version == r2.version and r1.revision_id != r2.revision_id
    with pytest.raises(ValidationError): UnitRef(version=unit.version, unit_id="u", content_asset=unit.content_asset)
    assert RetrievalUnit(ref=unit, kind="whole_document", locator="whole").ref == unit

def test_scope_rejects_cross_kb_and_wrong_revision():
    unit = make_unit(); s = scope()
    manifest = PublicationUnits(kb_id="kb-c", publication_id="p1", generation_id="g1", units=(unit,))
    validate_unit(s, unit, manifest)
    with pytest.raises(KBScopeViolation): validate_unit(s, make_unit(kb="kb-b"), manifest)
    with pytest.raises(MissingVersion): validate_unit(s, make_unit(revision="r2"), manifest)
    with pytest.raises(KBScopeViolation): validate_unit(s, unit, manifest.model_copy(update={"publication_id": "p2"}))
    with pytest.raises(ValidationError): s.publication_id = "p2"
    assert (s.kb_id, s.publication_id, s.generation_id) == ("kb-c", "p1", "g1")

def test_candidate_hit_is_not_verified_evidence():
    hit = SearchHit(unit=make_unit(), title="Candidate", score=1.0)
    assert not isinstance(hit, EvidenceSourceRef)
    with pytest.raises(ValidationError): EvidenceSourceRef.model_validate(hit.model_dump())
    # An EvidenceSourceRef is only a reference, not a proof; a future controlled
    # Read/Find implementation must validate bytes and location before issuance.

def test_invalid_asset_reference_and_version():
    ref = make_unit().version
    with pytest.raises(InvalidAssetReference):
        DocumentVersion(ref=ref, source_sha256=digest(b"a"), source_asset=AssetRef(kb_id="kb-b", asset_id="a", sha256=digest(b"a"), storage_ref="s"))
    with pytest.raises(ValidationError): AssetRef(kb_id="kb-c", asset_id="a", sha256="bad", storage_ref="s")
    with pytest.raises(MissingVersion):
        DocumentVersion(ref=ref, source_sha256=digest(b"a"), source_asset=AssetRef(kb_id="kb-c", asset_id="a", sha256=digest(b"a"), storage_ref="s"), previous_version_id="v1")

def test_basic_and_linked_fixtures():
    kb = KnowledgeBase(kb_id="kb-c", name="Seeds", status="active", config_revision="cfg1")
    assert "classification" not in kb.model_dump()
    assert (FIXTURES / "kb_c/notes.txt").read_text(encoding="utf-8")
    assert 'href="guide.html"' in (FIXTURES / "kb_b/index.html").read_text(encoding="utf-8")
    page = Document(kb_id="kb-b", document_id="page", source_locator="site/index.html", source_base="site/")
    relation = DocumentRelation(relation_id="rel1", source=VersionRef(kb_id=page.kb_id, document_id=page.document_id, version_id="v1"), target_locator="guide.html")
    assert relation.target is None and page.source_base == "site/"
    with pytest.raises(KBScopeViolation):
        DocumentRelation(relation_id="rel2", source=relation.source, target_locator="x", target=make_unit().version)

def test_legacy_imports_still_work():
    from agentic_rag.agent.evidence_ledger import EvidenceLedger
    from agentic_rag.repository.base import DocumentRepository
    from agentic_rag.tools.read import ReadDocumentTool
    from agentic_rag.tools.find import FindInDocumentTool
    assert all((EvidenceLedger, DocumentRepository, ReadDocumentTool, FindInDocumentTool))
