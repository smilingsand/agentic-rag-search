"""File-first persistence with one short metadata transaction.

Stable scoped Version/Revision/Asset/Unit identities are the durable retry keys.
There is no operation receipt, permanent verified state or query authorization.
Fault hooks are internal test seams; no parsing or file I/O runs under a DB lock.
"""
from dataclasses import dataclass
import hashlib
from typing import Callable, Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel

from agentic_rag.assets import AssetStore, AssetSizeError, VerificationResult
from agentic_rag.domain.contracts import (
    ContractError, Document, DocumentVersion, KnowledgeBase, ProcessingRevision,
    DerivedAsset, RetrievalUnit, UnitRef, VersionRef, validate_asset,
)
from agentic_rag.registry import Registry, RegistryConflict, RegistryNotFound


class PersistenceInputError(ContractError): pass
class PersistenceIntegrityError(ContractError): pass


def _model(model, value):
    return model.model_validate(value.model_dump() if isinstance(value, BaseModel) else value)


def _location(value, *, base=False):
    """Local collection-relative POSIX locator or HTTP(S) provenance; never opened.

    A base denotes a directory and must end in '/'. Relative links inside HTML
    are not parsed here. Absolute local paths, credentials and network shares
    are outside this minimal intake contract.
    """
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise PersistenceInputError('Invalid source location')
    decoded = unquote(value)
    if '\\' in decoded or any(ord(c) < 32 for c in decoded):
        raise PersistenceInputError('Unsafe source location')
    try:
        parts = urlsplit(value)
        if parts.scheme:
            if (parts.scheme not in ('http', 'https') or not parts.hostname
                    or parts.username is not None or parts.password is not None or parts.fragment):
                raise PersistenceInputError('Unsupported source URL')
            parts.port  # validate malformed port
            if base and (parts.query or not parts.path.endswith('/')):
                raise PersistenceInputError('Source URL base must be a directory')
        else:
            if (parts.netloc or parts.query or parts.fragment or decoded.startswith('/')
                    or ':' in decoded or any(p in ('.', '..', '') for p in decoded.rstrip('/').split('/'))):
                raise PersistenceInputError('Expected collection-relative source location')
            if base and not value.endswith('/'):
                raise PersistenceInputError('Local source base must end in /')
    except ValueError:
        raise PersistenceInputError('Invalid source URL') from None
    return parts.scheme


@dataclass(frozen=True)
class RegisteredDocument:
    document: Document
    version: DocumentVersion
    revisions: tuple[ProcessingRevision, ...]
    derived_assets: tuple[DerivedAsset, ...]
    units: tuple[RetrievalUnit, ...]


@dataclass(frozen=True)
class PersistenceResult:
    registered: RegisteredDocument
    outcome: Literal['created', 'extended', 'recovered']
    checks: tuple[VerificationResult, ...]
    registration_state: Literal['registered'] = 'registered'


class DocumentPersistence:
    """Trusted administrative API. Caller explicitly initializes Registry first.

    Source-only can later receive a new processing revision. Such an extension
    is intentional and distinct from an exact retry; no request-wide operation
    ID is accepted. Asset IDs remain unique across the entire KB.
    """
    def __init__(self, registry: Registry, store: AssetStore):
        self.registry, self.store = registry, store

    def register_document_source(self, document: Document, version_id: str, source: bytes, *,
                                 create_kb: KnowledgeBase | None = None,
                                 previous_version_id: str | None = None,
                                 enforce_version_head: bool = False,
                                 expected_version_head: str | None = None,
                                 enforce_c_name_identity: bool = False,
                                 _fault: Callable[[str], None] | None = None,
                                 _asset_fault=None) -> PersistenceResult:
        if type(enforce_version_head) is not bool:
            raise PersistenceInputError('Version head enforcement must be boolean')
        if type(enforce_c_name_identity) is not bool:
            raise PersistenceInputError('Name identity enforcement must be boolean')
        return self._register(document, version_id, source, create_kb=create_kb,
                              previous_version_id=previous_version_id, _fault=_fault,
                              enforce_version_head=enforce_version_head, expected_version_head=expected_version_head,
                              enforce_c_name_identity=enforce_c_name_identity,
                              _asset_fault=_asset_fault)

    def register_document_with_derived(self, document: Document, version_id: str, source: bytes, *,
                                       revision: ProcessingRevision, asset_id: str,
                                       kind: Literal['markdown', 'docling_json'], derived: bytes,
                                       unit_id: str | None = None,
                                       create_kb: KnowledgeBase | None = None,
                                       previous_version_id: str | None = None,
                                       enforce_c_source_identity: bool = False,
                                       enforce_version_head: bool = False,
                                       expected_version_head: str | None = None,
                                       enforce_c_name_identity: bool = False,
                                       _fault: Callable[[str], None] | None = None,
                                       _asset_fault=None) -> PersistenceResult:
        if revision is None or derived is None:
            raise PersistenceInputError('Derived data and explicit revision are required')
        if type(enforce_c_source_identity) is not bool:
            raise PersistenceInputError('Source identity enforcement must be boolean')
        if type(enforce_version_head) is not bool:
            raise PersistenceInputError('Version head enforcement must be boolean')
        if type(enforce_c_name_identity) is not bool:
            raise PersistenceInputError('Name identity enforcement must be boolean')
        return self._register(document, version_id, source, create_kb=create_kb,
                              previous_version_id=previous_version_id, revision=revision,
                              asset_id=asset_id, kind=kind, derived=derived, unit_id=unit_id,
                              enforce_c_source_identity=enforce_c_source_identity,
                              enforce_version_head=enforce_version_head, expected_version_head=expected_version_head,
                              enforce_c_name_identity=enforce_c_name_identity,
                              _fault=_fault, _asset_fault=_asset_fault)

    def _register(self, document, version_id, source, *, create_kb=None, previous_version_id=None,
                  revision=None, asset_id=None, kind=None, derived=None, unit_id=None,
                  enforce_c_source_identity=False, enforce_version_head=False, expected_version_head=None,
                  enforce_c_name_identity=False,
                  _fault=None, _asset_fault=None):
        document = _model(Document, document)
        locator_scheme = _location(document.source_locator)
        if document.source_base is not None:
            if _location(document.source_base, base=True) != locator_scheme:
                raise PersistenceInputError('Source locator and base must use the same scheme')
        version_ref = VersionRef(kb_id=document.kb_id, document_id=document.document_id, version_id=version_id)
        if create_kb is not None:
            create_kb = _model(KnowledgeBase, create_kb)
            if create_kb.kb_id != document.kb_id:
                raise PersistenceInputError('KB creation identity does not match Document')
        for data in (source,) if revision is None else (source, derived):
            if type(data) is not bytes:
                raise PersistenceInputError('Content must be immutable bytes')
            if len(data) > self.store.max_asset_bytes:
                raise AssetSizeError('Content exceeds the Asset Store limit')
        # Canonical Store ref builders validate physical identity policy before
        # any file writes. No URL, filename or caller-supplied AssetRef is used.
        source_ref = self.store._source_ref(document.kb_id, hashlib.sha256(source).hexdigest())
        version = DocumentVersion(ref=version_ref, source_sha256=source_ref.sha256,
                                  source_asset=source_ref, previous_version_id=previous_version_id)
        asset = unit = None
        if revision is not None:
            revision = _model(ProcessingRevision, revision)
            if revision.version != version_ref:
                raise PersistenceInputError('ProcessingRevision has a different source Version')
            ref = self.store._derived_ref(document.kb_id, asset_id, kind, hashlib.sha256(derived).hexdigest())
            asset = DerivedAsset(ref=ref, version=version_ref, processing_revision_id=revision.revision_id,
                                 kind=kind, processor=revision.processor, processor_version=revision.processor_version)
            if kind == 'markdown':
                if unit_id is None:
                    raise PersistenceInputError('Markdown requires an explicit stable whole Unit ID')
                unit = RetrievalUnit(ref=UnitRef(version=version_ref, unit_id=unit_id,
                                     content_revision_id=revision.revision_id, content_asset=ref),
                                     kind='whole_document', locator='whole')
            elif unit_id is not None:
                raise PersistenceInputError('Whole Units require Markdown content')
        # Cheap metadata preflight reduces known-conflict orphan files. Recheck
        # under the final write lock; this preflight is not an optimistic commit.
        with self.registry.transaction() as repo:
            self._preflight(repo, document, version, create_kb, revision, asset, unit)
        actual = self.store.put_source(document.kb_id, source, _fault=_asset_fault)
        if actual != source_ref:
            raise PersistenceIntegrityError('Store returned an unexpected Source reference')
        self.store.verify_asset(document.kb_id, actual)
        if asset is not None:
            actual = self.store.put_derived(document.kb_id, asset_id, kind, derived, _fault=_asset_fault)
            if actual != asset.ref:
                raise PersistenceIntegrityError('Store returned an unexpected Derived reference')
            self.store.verify_asset(document.kb_id, actual)
        if _fault:
            _fault('after_files')
        with self.registry.transaction() as repo:
            outcome = self._preflight(repo, document, version, create_kb, revision, asset, unit)
            if enforce_version_head:
                from .version_chain import latest_version
                current = latest_version(repo._db, document.kb_id, document.document_id)
                if (current['version_id'] if current else None) != expected_version_head:
                    raise RegistryConflict('Document version head changed during registration')
            if create_kb is not None:
                repo.create_knowledge_base(create_kb)
            if enforce_c_source_identity:
                from .source_identity import audit_source_identity
                audit_source_identity(repo, document)
            if enforce_c_name_identity:
                from .c_admin import audit_c_name
                audit_c_name(repo, document)
            repo.create_document(document)
            repo.register_asset(source_ref)
            repo.create_document_version(version)
            if _fault:
                _fault('after_version')
            if revision is not None:
                repo.create_processing_revision(revision)
                repo.register_asset(asset.ref)
                repo.register_derived_asset(asset)
                if _fault:
                    _fault('after_derived')
                if unit is not None:
                    repo.register_retrieval_unit(unit)
            if _fault:
                _fault('before_commit')
        if _fault:
            _fault('after_commit')
        # New connection and coherent metadata snapshot, followed by actual
        # file reads outside SQLite. Failure after commit stays an error.
        registered = self.get_registered_document_version(version_ref)
        checks = self._verify(registered)
        return PersistenceResult(registered, outcome, checks)

    @staticmethod
    def _same(getter, expected):
        try:
            actual = getter()
        except RegistryNotFound:
            return False
        if actual != expected:
            raise RegistryConflict('Stable identity already has different metadata')
        return True

    def _preflight(self, repo, document, version, create_kb, revision, asset, unit):
        from agentic_rag.registry.withdrawals import assert_available
        assert_available(repo._db, document.kb_id, document.document_id)
        if create_kb is None:
            repo.get_knowledge_base(document.kb_id)
        else:
            self._same(lambda: repo.get_knowledge_base(document.kb_id), create_kb)
        self._same(lambda: repo.get_document(document.kb_id, document.document_id), document)
        self._same(lambda: repo.get_asset(document.kb_id, version.source_asset.asset_id), version.source_asset)
        exists = self._same(lambda: repo.get_document_version(version.ref), version)
        if version.previous_version_id is not None:
            repo.get_document_version(VersionRef(kb_id=document.kb_id, document_id=document.document_id,
                                               version_id=version.previous_version_id))
        complete = exists
        if revision is not None:
            complete = self._same(lambda: repo.get_processing_revision(version.ref, revision.revision_id), revision) and complete
            self._same(lambda: repo.get_asset(document.kb_id, asset.ref.asset_id), asset.ref)
            complete = self._same(lambda: repo.get_derived_asset(document.kb_id, asset.ref.asset_id), asset) and complete
            if unit is not None:
                complete = self._same(lambda: repo.get_retrieval_unit(unit.ref), unit) and complete
                # One Whole Unit per content revision in this B/C intake API.
                if exists:
                    peers = [u for u in repo.list_retrieval_units(version.ref)
                             if u.ref.content_revision_id == revision.revision_id]
                    if peers and peers != [unit]:
                        raise RegistryConflict('Content revision already has a different Whole Unit')
        return 'recovered' if complete else ('extended' if exists else 'created')

    def get_registered_document_version(self, version: VersionRef) -> RegisteredDocument:
        version = _model(VersionRef, version)
        with self.registry.transaction() as repo:
            repo.get_knowledge_base(version.kb_id)
            document = repo.get_document(version.kb_id, version.document_id)
            source = repo.get_document_version(version)
            revisions = repo.list_processing_revisions(version)
            assets = repo.list_derived_assets(version)
            units = repo.list_retrieval_units(version)
            for ref in (source.source_asset, *(a.ref for a in assets)):
                if repo.get_asset(version.kb_id, ref.asset_id) != ref:
                    raise PersistenceIntegrityError('Registry Asset reference mismatch')
                if repo.asset_registration_state(version.kb_id, ref.asset_id) != 'registered':
                    raise PersistenceIntegrityError('Unknown registration state')
        result = RegisteredDocument(document, source, revisions, assets, units)
        self._relationships(result)
        return result

    @staticmethod
    def _relationships(item):
        version = item.version.ref
        if (item.document.kb_id, item.document.document_id) != (version.kb_id, version.document_id):
            raise PersistenceIntegrityError('Document ownership mismatch')
        revisions = {r.revision_id: r for r in item.revisions}
        assets = {a.ref.asset_id: a for a in item.derived_assets}
        for revision in item.revisions:
            if revision.version != version:
                raise PersistenceIntegrityError('Revision belongs to another Version')
        for asset in item.derived_assets:
            revision = revisions.get(asset.processing_revision_id)
            if revision is None:
                raise PersistenceIntegrityError('Derived revision is not registered')
            validate_asset(version, revision, asset)
            if (asset.processor, asset.processor_version) != (revision.processor, revision.processor_version):
                raise PersistenceIntegrityError('Derived processor identity mismatch')
        for unit in item.units:
            asset = assets.get(unit.ref.content_asset.asset_id)
            if (asset is None or unit.ref.version != version or unit.ref.content_asset != asset.ref
                    or unit.ref.content_revision_id != asset.processing_revision_id):
                raise PersistenceIntegrityError('Unit content does not match registered Derived revision')

    def _verify(self, registered):
        self._relationships(registered)
        version = registered.version
        source = self.store.verify_asset(version.ref.kb_id, version.source_asset)
        if source.kind != 'source' or source.actual_sha256 != version.source_sha256:
            raise PersistenceIntegrityError('Version Source does not match physical Source')
        checks = [source]
        for asset in registered.derived_assets:
            check = self.store.verify_asset(version.ref.kb_id, asset.ref)
            if check.kind != asset.kind:
                raise PersistenceIntegrityError('Derived Kind differs between Registry and Store')
            checks.append(check)
        return tuple(checks)

    def verify_registered_assets(self, version: VersionRef) -> tuple[VerificationResult, ...]:
        return self._verify(self.get_registered_document_version(version))

    def read_registered_source(self, version: VersionRef) -> bytes:
        item = self.get_registered_document_version(version)
        self._verify(item)
        return self.store.read_asset(item.version.ref.kb_id, item.version.source_asset)

    def read_registered_derived(self, version: VersionRef, asset_id: str) -> bytes:
        item = self.get_registered_document_version(version)
        asset = next((a for a in item.derived_assets if a.ref.asset_id == asset_id), None)
        if asset is None:
            raise RegistryNotFound('Derived Asset is not registered for this Version')
        self._verify(item)
        return self.store.read_asset(item.version.ref.kb_id, asset.ref)
