"""Published Manifest v2 with versioned source roots and link selections.

Publication and query services separately verify the Registry, asset and index bindings.
"""
from typing import Literal

from pydantic import Field, model_validator

from agentic_rag.domain.contracts import Id, Model, Sha256
from agentic_rag.ingestion.source_links import normalize
from agentic_rag.publication.manifest import InvalidManifest, PublicationManifest


class RelationSelection(Model):
    source_document_id: Id
    source_version_id: Id
    source_sha256: Sha256
    source_locator: str
    ordinal: int = Field(ge=1)
    anchor: str
    href: str
    status: Literal['resolved', 'missing', 'unscoped', 'unscoped_target',
                    'external', 'fragment', 'unsupported', 'unsafe']
    target_locator: str | None
    query: str
    fragment: str
    target_document_id: Id | None
    target_version_id: Id | None
    target_source_sha256: Sha256 | None


class PublicationManifestV2(PublicationManifest):
    """Snapshot of selected document versions, source provenance and links."""
    format: Literal['arp-publication-v2'] = 'arp-publication-v2'
    source_root_id: Id | None
    relations: tuple[RelationSelection, ...]

    @model_validator(mode='after')
    def relation_graph(self):
        by_doc = {entry.document.document_id: entry for entry in self.entries}
        by_locator = {entry.document.source_locator: entry for entry in self.entries}
        if len(by_doc) != len(self.entries) or len(by_locator) != len(self.entries):
            raise InvalidManifest('Ambiguous relation document selection')
        ordinals = {}
        for row in self.relations:
            source = by_doc.get(row.source_document_id)
            if source is None or (source.version.ref.version_id, source.version.source_sha256,
                                  source.document.source_locator) != (row.source_version_id,
                                  row.source_sha256, row.source_locator):
                raise InvalidManifest('Relation source differs from selected document')
            ordinals.setdefault(row.source_document_id, []).append(row.ordinal)
            actual = normalize(row.source_locator, row.href)
            if (row.target_locator, row.query, row.fragment) != (actual['target_locator'], actual['query'], actual['fragment']):
                raise InvalidManifest('Relation normalized locator differs')
            target = by_locator.get(row.target_locator)
            if actual['status'] == 'local_candidate':
                if row.status not in ('resolved', 'missing', 'unscoped', 'unscoped_target'):
                    raise InvalidManifest('Local relation classification differs')
                if row.status == 'missing' and (target is not None or self.source_root_id is None):
                    raise InvalidManifest('Missing relation differs from candidate')
                if row.status in ('resolved', 'unscoped_target') and (target is None or self.source_root_id is None):
                    raise InvalidManifest('Relation target is absent or root is unknown')
            elif row.status != actual['status']:
                raise InvalidManifest('Relation classification differs')
            selected = (row.target_document_id, row.target_version_id, row.target_source_sha256)
            if row.status == 'resolved':
                expected = (target.document.document_id, target.version.ref.version_id, target.version.source_sha256)
                if selected != expected:
                    raise InvalidManifest('Relation target differs from selected document')
            elif selected != (None, None, None):
                raise InvalidManifest('Unresolved relation has target identity')
        if any(sorted(values) != list(range(1, len(values) + 1)) for values in ordinals.values()):
            raise InvalidManifest('Relation ordinals are not contiguous')
        object.__setattr__(self, 'relations', tuple(sorted(self.relations, key=lambda r: (r.source_document_id, r.ordinal))))
        return self


def relation_signature(manifest):
    """Compare link meaning when Compact assigns a new document identity."""
    ignored = {'source_document_id', 'source_version_id', 'target_document_id', 'target_version_id'}
    return sorted((tuple((k, v) for k, v in sorted(row.model_dump().items()) if k not in ignored)
                   for row in manifest.relations), key=repr)
