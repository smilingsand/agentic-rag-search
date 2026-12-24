"""Exact immutable publication selection; canonical UTF-8 JSON, no live services."""
import hashlib
import json
from typing import Literal
import weakref

from pydantic import Field, model_validator

from agentic_rag.domain.contracts import (
    AssetRef, ContractError, DerivedAsset, Document, DocumentVersion, Id,
    IndexDefinition, IndexGeneration, Model, ProcessingRevision, PublicationUnits,
    RetrievalUnit, UnitRef, VersionRef, validate_asset,
)


class InvalidManifest(ContractError):
    """The exact selected graph or physical bytes cannot be verified."""


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def unit_key(unit: UnitRef):
    v = unit.version
    return (v.kb_id, v.document_id, v.version_id, unit.content_revision_id, unit.unit_id)


class Selection(Model):
    """All Derived refs are explicit, including each selected Unit's content."""
    version: VersionRef
    revision_id: Id
    units: tuple[UnitRef, ...] = Field(min_length=1)
    derived_assets: tuple[AssetRef, ...] = Field(min_length=1)


class ManifestEntry(Model):
    document: Document
    version: DocumentVersion
    revision: ProcessingRevision
    units: tuple[RetrievalUnit, ...] = Field(min_length=1)
    derived_assets: tuple[DerivedAsset, ...] = Field(min_length=1)

    @model_validator(mode='after')
    def exact_graph(self):
        v = self.version.ref
        if ((self.document.kb_id, self.document.document_id) != (v.kb_id, v.document_id)
                or self.revision.version != v):
            raise InvalidManifest('Document/Version/Revision mismatch')
        assets = {a.ref.asset_id: a for a in self.derived_assets}
        if len(assets) != len(self.derived_assets):
            raise InvalidManifest('Duplicate Derived Asset')
        keys = [unit_key(u.ref) for u in self.units]
        if len(set(keys)) != len(keys):
            raise InvalidManifest('Duplicate Unit')
        for a in self.derived_assets:
            validate_asset(v, self.revision, a)
            if (a.processor, a.processor_version) != (self.revision.processor, self.revision.processor_version):
                raise InvalidManifest('Processor identity mismatch')
        for u in self.units:
            a = assets.get(u.ref.content_asset.asset_id)
            if (u.ref.version != v or u.ref.content_revision_id != self.revision.revision_id
                    or a is None or u.ref.content_asset != a.ref or a.kind != 'markdown'):
                raise InvalidManifest('Unit content not selected from exact Revision')
            if u.parent_unit_id is not None and not any(x.ref.unit_id == u.parent_unit_id for x in self.units):
                raise InvalidManifest('Unit parent not selected')
        object.__setattr__(self, 'units', tuple(sorted(self.units, key=lambda u: unit_key(u.ref))))
        object.__setattr__(self, 'derived_assets', tuple(sorted(self.derived_assets, key=lambda a: a.ref.asset_id)))
        return self



_digests = {}


def _object_digest(obj):
    """Hash each immutable manifest object once instead of on every comparison.

    The entry is tied to this object and to its exact field objects. A copy, or
    any object with a replaced field, is validated and hashed again.
    """
    values, known = tuple(obj.__dict__.values()), _digests.get(id(obj))
    if (known is None or known[0]() is not obj or len(known[1]) != len(values)
            or any(a is not b for a, b in zip(known[1], values))):
        known = (weakref.ref(obj, lambda _, key=id(obj): _digests.pop(key, None)), values, digest(obj.to_bytes()))
        _digests[id(obj)] = known
    return known[2]


class PublicationManifest(Model):
    format: Literal['arp-publication-v1'] = 'arp-publication-v1'
    kb_id: Id
    publication_id: Id
    base_publication_id: Id | None
    base_revision: int = Field(ge=0)
    definition: IndexDefinition
    generation: IndexGeneration
    entries: tuple[ManifestEntry, ...]  # empty view reserved for logical withdrawal

    @model_validator(mode='after')
    def exact_scope(self):
        if (self.definition.kb_id != self.kb_id or self.generation.kb_id != self.kb_id
                or self.generation.index_definition_id != self.definition.index_definition_id
                or self.generation.schema_version != self.definition.schema_version):
            raise InvalidManifest('Index/Generation scope mismatch')
        if (self.base_publication_id is None) != (self.base_revision == 0):
            raise InvalidManifest('Invalid base Head')
        if self.base_publication_id == self.publication_id:
            raise InvalidManifest('Publication cannot be its own base')
        keys, docs = set(), {}
        for e in self.entries:
            v = e.version.ref
            key = (v.document_id, v.version_id, e.revision.revision_id)
            if v.kb_id != self.kb_id or key in keys:
                raise InvalidManifest('Cross-KB or duplicate Manifest entry')
            if v.document_id in docs and docs[v.document_id] != v.version_id:
                raise InvalidManifest('Two source versions of one Document selected')
            keys.add(key)
            docs[v.document_id] = v.version_id
        object.__setattr__(self, 'entries', tuple(sorted(self.entries, key=lambda e:
            (e.version.ref.document_id, e.version.ref.version_id, e.revision.revision_id))))
        return self

    def to_bytes(self) -> bytes:
        # Revalidation also detects model_construct/model_copy bypasses.
        safe = type(self).model_validate(self.model_dump())
        return canonical(safe.model_dump(mode='json'))

    @property
    def sha256(self) -> str:
        return _object_digest(self)

    @classmethod
    def from_bytes(cls, data: bytes):
        obj = cls.model_validate_json(data)
        if obj.to_bytes() != data:
            raise InvalidManifest('Manifest bytes are not canonical')
        return obj

    def units_view(self) -> PublicationUnits:
        return PublicationUnits(kb_id=self.kb_id, publication_id=self.publication_id,
                                generation_id=self.generation.generation_id,
                                units=tuple(u.ref for e in self.entries for u in e.units))

    @property
    def unit_set_sha256(self) -> str:
        return digest(canonical([u.model_dump(mode='json') for u in self.units_view().units]))

    def verify(self, repo, store):
        """Verify only the selected graph, never expand to historical Derived."""
        for e in self.entries:
            v = e.version.ref
            if (repo.get_document(v.kb_id, v.document_id) != e.document
                    or repo.get_document_version(v) != e.version
                    or repo.get_processing_revision(v, e.revision.revision_id) != e.revision):
                raise InvalidManifest('Manifest differs from registered source graph')
            for unit in e.units:
                if repo.get_retrieval_unit(unit.ref) != unit:
                    raise InvalidManifest('Manifest Unit mismatch')
            refs = [(e.version.source_asset, 'source')]
            for asset in e.derived_assets:
                if repo.get_derived_asset(self.kb_id, asset.ref.asset_id) != asset:
                    raise InvalidManifest('Manifest Derived mismatch')
                refs.append((asset.ref, asset.kind))
            for ref, kind in refs:
                if repo.get_asset(self.kb_id, ref.asset_id) != ref:
                    raise InvalidManifest('Asset not registered exactly')
                if store is not None and store.verify_asset(self.kb_id, ref).kind != kind:
                    raise InvalidManifest('Asset kind differs from Registry')


def build_manifest(repo, *, kb_id, publication_id, definition, generation,
                   base_publication_id, base_revision, selections):
    entries = []
    for supplied in selections:
        s = Selection.model_validate(supplied.model_dump() if isinstance(supplied, Selection) else supplied)
        if s.version.kb_id != kb_id:
            raise InvalidManifest('Selection crosses KB')
        assets = tuple(repo.get_derived_asset(kb_id, a.asset_id) for a in s.derived_assets)
        if tuple(a.ref for a in assets) != s.derived_assets:
            raise InvalidManifest('Selected AssetRef differs from registered content')
        entries.append(ManifestEntry(document=repo.get_document(kb_id, s.version.document_id),
            version=repo.get_document_version(s.version),
            revision=repo.get_processing_revision(s.version, s.revision_id),
            units=tuple(repo.get_retrieval_unit(u) for u in s.units), derived_assets=assets))
    return PublicationManifest(kb_id=kb_id, publication_id=publication_id,
        definition=definition, generation=generation, base_publication_id=base_publication_id,
        base_revision=base_revision, entries=tuple(entries))
