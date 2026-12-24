"""M2 Session/Manifest/AssetStore adapter for the existing document tools.

No current-path lookup, legacy manifest, taxonomy or mutable HEAD fallback.
Only whole-document Units are supported in this slice; hierarchical access
must be implemented explicitly rather than guessing a Unit.
"""
from functools import wraps
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import PurePosixPath
from agentic_rag.query_timing import timed

from agentic_rag.domain.contracts import KBScopeViolation, StaleQuerySession
from agentic_rag.assets import AssetIntegrityError, AssetPathError, AssetSizeError
from agentic_rag.sessions.service import SessionService
from .errors import RepositoryError
from .models import (AssetAvailability, AssetIntegrity, DocumentRecord, DocumentReference,
                     DocumentPosition, EvidenceReference, IntegrityReport, MarkdownContent,
                     PublishedIdentity, _EVIDENCE_TOKEN)


def checked(operation):
    @wraps(operation)
    def call(*args, **kwargs):
        try:
            return operation(*args, **kwargs)
        except RepositoryError:
            raise
        except AssetIntegrityError:
            raise RepositoryError('INTEGRITY_MISMATCH') from None
        except AssetPathError:
            raise RepositoryError('DOCUMENT_PATH_INVALID') from None
        except AssetSizeError:
            raise RepositoryError('DOCUMENT_TOO_LARGE') from None
        except Exception:
            # Never expose storage paths, tokens, HTTP bodies or raw exceptions.
            raise RepositoryError('DOCUMENT_READ_ERROR') from None
    return call


class PublishedDocumentRepository:
    def __init__(self, sessions, *, kb_id, session_id, token, max_markdown_bytes=8*1024*1024):
        if type(sessions) is not SessionService:
            raise KBScopeViolation('Trusted SessionService required')
        if type(max_markdown_bytes) is not int or max_markdown_bytes < 1:
            raise ValueError('Positive Markdown byte limit required')
        self._sessions, self._kb_id = sessions, kb_id
        self._session_id, self._token = session_id, token
        self.max_markdown_bytes = max_markdown_bytes
        self._operation_manifest=ContextVar('published_query_manifest',default=None)
        self._scope = sessions.resolve_session(kb_id, session_id, token=token)

    @checked
    @timed('repository_validation_ms')
    def validate_access(self):
        if self._operation_manifest.get() is not None:
            # Every access authenticates the live Lease, even inside one call.
            # No authorization cache survives a tool/application operation.
            snap=self._sessions._live_session(self._kb_id,self._session_id,token=self._token)
            if snap.state!='active':raise StaleQuerySession('Session is no longer active')
            for field in ('kb_id','publication_id','generation_id','session_id','lease_id',
                          'manifest_sha256','environment','namespace','pinned_head_revision'):
                if getattr(snap,field)!=getattr(self._scope,field):
                    raise KBScopeViolation('Session binding changed during query')
            return self._scope
        return self._sessions.validate_scope(self._kb_id, self._scope, token=self._token)

    @checked
    def validate_pinned_lease(self):
        """Authenticate the live lease against this repository's pinned scope.

        This does not audit publication files. Use only after an authenticated
        operation has verified the data being handed off.
        """
        snap=self._sessions.get_session(self._kb_id,self._session_id,token=self._token)
        if snap.state!='active':raise StaleQuerySession('Session is no longer active')
        for field in ('kb_id','publication_id','generation_id','session_id','lease_id',
                      'manifest_sha256','environment','namespace','pinned_head_revision'):
            if getattr(snap,field)!=getattr(self._scope,field):
                raise KBScopeViolation('Session binding changed during query')
        return self._scope

    @contextmanager
    def query_operation(self):
        """Pin authenticated Manifest metadata for one call with live lease checks.

        The ContextVar isolates simultaneous callers. Direct legacy tool use
        outside QueryApplication retains independent per-access authorization.
        """
        if self._operation_manifest.get() is not None:
            raise KBScopeViolation('Nested query operations are not supported')
        with self._sessions._query_operation(self._kb_id, self._scope, token=self._token) as manifest:
            marker=self._operation_manifest.set(manifest)
            try:
                yield
            finally:
                self._operation_manifest.reset(marker)
            # SessionService independently rechecks at exit, including errors.

    def _manifest(self):
        self.validate_access()
        manifest = self._operation_manifest.get()
        if manifest is None:
            manifest=self._sessions._publication._get_manifest_graph(self._kb_id,self._scope.publication_id)
        if (manifest.sha256 != self._scope.manifest_sha256
                or manifest.generation.generation_id != self._scope.generation_id
                or manifest.generation.physical_index_name != self._scope.physical_index_name):
            raise RepositoryError('INTEGRITY_MISMATCH')
        return manifest

    def _entry(self, document_id):
        matches = [e for e in self._manifest().entries if e.document.document_id == document_id]
        if not matches:
            raise RepositoryError('DOCUMENT_NOT_FOUND', document_id=document_id)
        if len(matches) != 1 or len(matches[0].units) != 1:
            raise RepositoryError('MANIFEST_INVALID')
        entry = matches[0]
        if entry.units[0].kind != 'whole_document' or entry.units[0].locator != 'whole':
            raise RepositoryError('MANIFEST_INVALID')
        return entry

    def _reference(self, entry):
        unit = entry.units[0].ref
        locator = entry.document.source_locator
        extension = PurePosixPath(locator).suffix.lower().lstrip('.')
        source_type = {'markdown':'md','htm':'html'}.get(extension, extension)
        if source_type not in ('html','pdf','docx','md','txt'):
            source_type = 'unknown'
        return DocumentReference(document_id=entry.document.document_id,
            title=PurePosixPath(locator).name or entry.document.document_id,
            source_type=source_type, source_path=locator,
            markdown_path=None, source_sha256=entry.version.source_sha256,
            published=PublishedIdentity(kb_id=self._kb_id, publication_id=self._scope.publication_id,
                generation_id=self._scope.generation_id, session_id=self._session_id,
                manifest_sha256=self._scope.manifest_sha256, unit=unit))

    @checked
    def get_document(self, document_id):
        entry = self._entry(document_id)
        result = DocumentRecord(document_reference=self._reference(entry),
            artifact_availability={
                'source': AssetAvailability(status='available', expected_sha256=entry.version.source_sha256),
                'markdown': AssetAvailability(status='available', expected_sha256=entry.units[0].ref.content_asset.sha256)},
            classification_status='missing')
        # Inside one operation nothing was read after _entry's live check; its
        # exit audit follows. Standalone calls keep their own closing check.
        if self._operation_manifest.get() is None:self.validate_access()
        return result

    @checked
    def list_documents(self):
        result = [self.get_document(e.document.document_id) for e in self._manifest().entries]
        self.validate_access()
        return result

    @checked
    def get_markdown(self, document_id):
        entry = self._entry(document_id)
        store = self._sessions.store
        store.read_asset(self._kb_id, entry.version.source_asset)
        asset = entry.units[0].ref.content_asset
        data = store.read_asset(self._kb_id, asset)
        if len(data) > self.max_markdown_bytes:
            raise RepositoryError('DOCUMENT_TOO_LARGE', document_id=document_id)
        text = data.decode('utf-8')
        if '\x00' in text:
            raise RepositoryError('DOCUMENT_READ_ERROR', document_id=document_id)
        result = MarkdownContent(document_reference=self._reference(entry), text=text,
            line_count=len(text.splitlines()), artifact_sha256=asset.sha256, markdown_integrity='verified')
        self.validate_access()
        return result

    def verify_document(self, document_id, *, level='content'):
        if level not in ('metadata','content'):
            raise ValueError('Unsupported integrity level')
        entry = self._entry(document_id)
        # Verify the bytes of this document even for metadata-only requests.
        self.get_markdown(document_id)
        assets = {kind: AssetIntegrity(status='verified', expected_sha256=ref.sha256, actual_sha256=ref.sha256)
                  for kind, ref in (('source',entry.version.source_asset),('markdown',entry.units[0].ref.content_asset))}
        return IntegrityReport(document_id=document_id, level=level, status='verified', assets=assets)

    @checked
    def create_evidence(self, position):
        if not isinstance(position, DocumentPosition):
            raise RepositoryError('INVALID_DOCUMENT_POSITION')
        try:
            position = DocumentPosition.model_validate(position.model_dump())
        except (ValueError,TypeError):
            raise RepositoryError('INVALID_DOCUMENT_POSITION') from None
        if position.location_type != 'line_range':
            raise RepositoryError('INVALID_DOCUMENT_POSITION')
        content = self.get_markdown(position.document_id)
        if position.end_line > content.line_count:
            raise RepositoryError('INVALID_DOCUMENT_POSITION', document_id=position.document_id)
        result = EvidenceReference.model_validate(dict(document_reference=content.document_reference,
            position=position, artifact_sha256=content.artifact_sha256,
            excerpt='\n'.join(content.text.splitlines()[position.start_line-1:position.end_line])),
            context={'verified_evidence':_EVIDENCE_TOKEN})
        self.validate_access()
        return result
