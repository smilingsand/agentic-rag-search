"""Administrative metadata repositories in a caller-owned Registry transaction.

These do not implement the query-time Session/Asset read protocols. Asset
references here mean registered metadata only, never saved/verified content.
"""
import sqlite3
import unicodedata
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, TypeAdapter

from agentic_rag.domain.contracts import (
    AssetRef, ContractError, DerivedAsset, Document, DocumentRelation,
    DocumentVersion, Id, KnowledgeBase, ProcessingRevision, RetrievalUnit, UnitRef, VersionRef,
)

_ID = TypeAdapter(Id)


def _source_locator_key(locator):
    """Compare local paths conservatively; URL path/query remain case-sensitive."""
    try:
        parts = urlsplit(locator)
    except ValueError:
        return ('opaque', locator)
    if parts.scheme.lower() in ('http', 'https') and parts.netloc:
        return ('url', parts.scheme.lower(), parts.netloc.lower(), parts.path, parts.query, parts.fragment)
    return ('local', unicodedata.normalize('NFC', unquote(locator)).casefold())


class RegistryNotFound(ContractError):
    """No object exists for the complete scoped identity."""


class RegistryConflict(ContractError):
    """The stable identity already exists with different metadata."""


class RegistryConstraintError(ContractError):
    """SQLite rejected an ownership, reference or state constraint."""


def _validated(model, value):
    # Revalidate model_copy/model_construct inputs rather than trusting instances.
    return model.model_validate(value.model_dump() if isinstance(value, BaseModel) else value)


def _version(ref):
    ref = _validated(VersionRef, ref)
    return dict(kb_id=ref.kb_id, document_id=ref.document_id, version_id=ref.version_id)


class CoreRepositories:
    """Create/read API; writes never commit and require an explicit transaction."""
    _TABLES = frozenset({'knowledge_bases', 'documents', 'assets', 'document_versions',
                         'processing_revisions', 'derived_assets', 'retrieval_units', 'document_relations'})

    def __init__(self, db: sqlite3.Connection):
        self._db = db

    def _find(self, table, identity):
        if table not in self._TABLES:
            raise ValueError('Unknown Registry table')
        where = ' AND '.join(f'{key}=?' for key in identity)
        return self._db.execute(f'SELECT * FROM {table} WHERE {where}', tuple(identity.values())).fetchone()

    def _get(self, table, identity):
        row = self._find(table, identity)
        if row is None:
            raise RegistryNotFound(f'{table}: scoped identity not registered')
        return row

    def _insert(self, table, identity, values):
        if not self._db.in_transaction:
            raise RuntimeError('Registry writes require an explicit transaction')
        # Offline-only core registrations must not bypass a closed KB gate.
        # This does not protect raw SQL or filesystem writes.
        if (table in CoreRepositories._TABLES and table != 'knowledge_bases'
                and 'kb_id' in values and self._db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name GLOB 'offline_drop_*' LIMIT 1").fetchone()):
            from .offline_drop_gate import require_open
            require_open(self._db, values['kb_id'])
        previous = self._find(table, identity)
        if previous is not None:
            if any(previous[key] != value for key, value in values.items()):
                raise RegistryConflict(f'{table}: identity already registered with different metadata')
            return
        columns = ','.join(values)
        parameters = ','.join('?' for _ in values)
        try:
            self._db.execute(f'INSERT INTO {table} ({columns}) VALUES ({parameters})', tuple(values.values()))
        except sqlite3.IntegrityError:
            raise RegistryConstraintError(f'{table}: invalid reference, ownership or state') from None

    def create_knowledge_base(self, kb: KnowledgeBase) -> KnowledgeBase:
        kb = _validated(KnowledgeBase, kb)
        self._insert('knowledge_bases', {'kb_id': kb.kb_id}, kb.model_dump())
        return self.get_knowledge_base(kb.kb_id)

    def get_knowledge_base(self, kb_id: str) -> KnowledgeBase:
        return KnowledgeBase(**dict(self._get('knowledge_bases', {'kb_id': _ID.validate_python(kb_id)})))

    def create_document(self, document: Document) -> Document:
        document = _validated(Document, document)
        if not self._db.in_transaction:
            raise RuntimeError('Registry writes require an explicit transaction')
        if self._find('knowledge_bases', {'kb_id': document.kb_id}) is None:
            raise RegistryConstraintError('documents: invalid KB reference')
        from .withdrawals import assert_available
        assert_available(self._db, document.kb_id, document.document_id)
        rows = self.list_effective_documents(document.kb_id)
        key = _source_locator_key(document.source_locator)
        if any(row.document_id != document.document_id and _source_locator_key(row.source_locator) == key
               for row in rows):
            raise RegistryConflict('Source locator is already owned by another Document in this KB')
        self._insert('documents', dict(kb_id=document.kb_id, document_id=document.document_id), document.model_dump())
        return self.get_document(document.kb_id, document.document_id)

    def get_document(self, kb_id: str, document_id: str) -> Document:
        return Document(**dict(self._get('documents', dict(kb_id=_ID.validate_python(kb_id),
                                                          document_id=_ID.validate_python(document_id)))))

    def list_documents(self, kb_id: str) -> tuple[Document, ...]:
        self.get_knowledge_base(kb_id)
        rows = self._db.execute('SELECT * FROM documents WHERE kb_id=? ORDER BY document_id', (kb_id,)).fetchall()
        return tuple(Document(**dict(row)) for row in rows)

    def list_effective_documents(self, kb_id: str) -> tuple[Document, ...]:
        """Registered (including pending insert) minus successfully deleted IDs.

        Keep list_documents/get_document historical: pinned publication readers
        must still resolve deleted identities. Callers requiring a coherent
        snapshot or name reservation must own a read/write transaction.
        """
        from .withdrawals import withdrawn_ids
        removed = withdrawn_ids(self._db, kb_id)
        return tuple(d for d in self.list_documents(kb_id) if d.document_id not in removed)

    def register_asset(self, ref: AssetRef) -> AssetRef:
        ref = _validated(AssetRef, ref)
        values = dict(**ref.model_dump(), registration_state='registered')
        self._insert('assets', dict(kb_id=ref.kb_id, asset_id=ref.asset_id), values)
        return self.get_asset(ref.kb_id, ref.asset_id)

    def get_asset(self, kb_id: str, asset_id: str) -> AssetRef:
        row = self._get('assets', dict(kb_id=_ID.validate_python(kb_id), asset_id=_ID.validate_python(asset_id)))
        return AssetRef(**{key: row[key] for key in AssetRef.model_fields})

    def asset_registration_state(self, kb_id: str, asset_id: str) -> str:
        return self._get('assets', dict(kb_id=_ID.validate_python(kb_id),
                                       asset_id=_ID.validate_python(asset_id)))['registration_state']

    def _check_asset(self, ref: AssetRef):
        if self.get_asset(ref.kb_id, ref.asset_id) != ref:
            raise RegistryConflict('Asset reference differs from registered metadata')

    def create_document_version(self, version: DocumentVersion) -> DocumentVersion:
        version = _validated(DocumentVersion, version)
        self._check_asset(version.source_asset)
        identity = _version(version.ref)
        self._insert('document_versions', identity, dict(**identity, source_sha256=version.source_sha256,
                     source_asset_id=version.source_asset.asset_id, previous_version_id=version.previous_version_id))
        return self.get_document_version(version.ref)

    def get_document_version(self, ref: VersionRef) -> DocumentVersion:
        identity = _version(ref)
        row = self._get('document_versions', identity)
        return DocumentVersion(ref=VersionRef(**identity), source_sha256=row['source_sha256'],
                               source_asset=self.get_asset(row['kb_id'], row['source_asset_id']),
                               previous_version_id=row['previous_version_id'])

    def create_processing_revision(self, revision: ProcessingRevision) -> ProcessingRevision:
        revision = _validated(ProcessingRevision, revision)
        identity = dict(**_version(revision.version), revision_id=revision.revision_id)
        self._insert('processing_revisions', identity, dict(**identity, processor=revision.processor,
                     processor_version=revision.processor_version))
        return self.get_processing_revision(revision.version, revision.revision_id)

    def get_processing_revision(self, version: VersionRef, revision_id: str) -> ProcessingRevision:
        identity = dict(**_version(version), revision_id=_ID.validate_python(revision_id))
        row = self._get('processing_revisions', identity)
        return ProcessingRevision(revision_id=row['revision_id'], version=VersionRef(**_version(version)),
                                  processor=row['processor'], processor_version=row['processor_version'])

    def list_processing_revisions(self, version: VersionRef) -> tuple[ProcessingRevision, ...]:
        self.get_document_version(version)
        identity = _version(version)
        rows = self._db.execute('SELECT revision_id FROM processing_revisions WHERE kb_id=? '
                                'AND document_id=? AND version_id=? ORDER BY revision_id',
                                tuple(identity.values())).fetchall()
        return tuple(self.get_processing_revision(version, row['revision_id']) for row in rows)

    def list_derived_assets(self, version: VersionRef) -> tuple[DerivedAsset, ...]:
        self.get_document_version(version)
        identity = _version(version)
        rows = self._db.execute('SELECT asset_id FROM derived_assets WHERE kb_id=? '
                                'AND document_id=? AND version_id=? ORDER BY asset_id',
                                tuple(identity.values())).fetchall()
        return tuple(self.get_derived_asset(version.kb_id, row['asset_id']) for row in rows)

    def list_retrieval_units(self, version: VersionRef) -> tuple[RetrievalUnit, ...]:
        self.get_document_version(version)
        identity = _version(version)
        rows = self._db.execute('SELECT * FROM retrieval_units WHERE kb_id=? '
                                'AND document_id=? AND version_id=? ORDER BY content_revision_id, unit_id',
                                tuple(identity.values())).fetchall()
        return tuple(self.get_retrieval_unit(UnitRef(version=VersionRef(**identity),
                     content_revision_id=row['content_revision_id'], unit_id=row['unit_id'],
                     content_asset=self.get_asset(version.kb_id, row['content_asset_id']))) for row in rows)

    def register_derived_asset(self, asset: DerivedAsset) -> DerivedAsset:
        asset = _validated(DerivedAsset, asset)
        self._check_asset(asset.ref)
        identity = dict(kb_id=asset.ref.kb_id, asset_id=asset.ref.asset_id)
        self._insert('derived_assets', identity, dict(**identity, document_id=asset.version.document_id,
                     version_id=asset.version.version_id, processing_revision_id=asset.processing_revision_id,
                     kind=asset.kind, processor=asset.processor, processor_version=asset.processor_version))
        return self.get_derived_asset(asset.ref.kb_id, asset.ref.asset_id)

    def get_derived_asset(self, kb_id: str, asset_id: str) -> DerivedAsset:
        row = self._get('derived_assets', dict(kb_id=_ID.validate_python(kb_id), asset_id=_ID.validate_python(asset_id)))
        return DerivedAsset(ref=self.get_asset(kb_id, asset_id),
                            version=VersionRef(kb_id=kb_id, document_id=row['document_id'], version_id=row['version_id']),
                            processing_revision_id=row['processing_revision_id'], kind=row['kind'],
                            processor=row['processor'], processor_version=row['processor_version'])

    def register_retrieval_unit(self, unit: RetrievalUnit) -> RetrievalUnit:
        unit = _validated(RetrievalUnit, unit)
        self._check_asset(unit.ref.content_asset)
        identity = dict(**_version(unit.ref.version), content_revision_id=unit.ref.content_revision_id,
                        unit_id=unit.ref.unit_id)
        self._insert('retrieval_units', identity, dict(**identity, content_asset_id=unit.ref.content_asset.asset_id,
                     kind=unit.kind, locator=unit.locator, parent_unit_id=unit.parent_unit_id))
        return self.get_retrieval_unit(unit.ref)

    def get_retrieval_unit(self, ref: UnitRef) -> RetrievalUnit:
        ref = _validated(UnitRef, ref)
        identity = dict(**_version(ref.version), content_revision_id=ref.content_revision_id, unit_id=ref.unit_id)
        row = self._get('retrieval_units', identity)
        actual_ref = UnitRef(version=ref.version, content_revision_id=row['content_revision_id'], unit_id=row['unit_id'],
                             content_asset=self.get_asset(ref.version.kb_id, row['content_asset_id']))
        if actual_ref != ref:
            raise RegistryConflict('Unit reference differs from registered content revision/asset')
        return RetrievalUnit(ref=actual_ref, kind=row['kind'], locator=row['locator'], parent_unit_id=row['parent_unit_id'])

    def register_document_relation(self, relation: DocumentRelation) -> DocumentRelation:
        relation = _validated(DocumentRelation, relation)
        identity = dict(kb_id=relation.source.kb_id, relation_id=relation.relation_id)
        self._insert('document_relations', identity, dict(**identity,
            source_document_id=relation.source.document_id, source_version_id=relation.source.version_id,
            target_locator=relation.target_locator, target_document_id=relation.target.document_id if relation.target else None,
            target_version_id=relation.target.version_id if relation.target else None, kind=relation.kind))
        return self.get_document_relation(relation.source.kb_id, relation.relation_id)

    def get_document_relation(self, kb_id: str, relation_id: str) -> DocumentRelation:
        row = self._get('document_relations', dict(kb_id=_ID.validate_python(kb_id),
                                                  relation_id=_ID.validate_python(relation_id)))
        source = VersionRef(kb_id=kb_id, document_id=row['source_document_id'], version_id=row['source_version_id'])
        target = VersionRef(kb_id=kb_id, document_id=row['target_document_id'], version_id=row['target_version_id']) if row['target_document_id'] is not None else None
        return DocumentRelation(relation_id=row['relation_id'], source=source, target=target,
                                target_locator=row['target_locator'], kind=row['kind'])
