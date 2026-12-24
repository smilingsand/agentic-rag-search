"""Administrative Current and isolated Pending registration for the R2a-1 slice."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
import sqlite3
import time
import unicodedata
from typing import Literal
from uuid import uuid4

from agentic_rag.config import checked_local_path
from agentic_rag.domain.contracts import Id, KBHead, Model, Sha256, VersionRef
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry import migrations
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.registry.repositories import RegistryConflict, _source_locator_key, _validated
from agentic_rag.storage_paths import PROJECT_ROOT


class ExpectedSelection(Model):
    version: VersionRef
    revision_id: Id


class PendingChange(Model):
    action: Literal['insert', 'update', 'delete']
    name: str
    expected: ExpectedSelection | None = None
    source_sha256: Sha256 | None = None
    processing_profile: Id | None = None


@dataclass(frozen=True)
class CurrentSnapshot:
    head: KBHead
    documents: tuple[sqlite3.Row, ...]
    units: tuple[sqlite3.Row, ...]


def current_snapshot(publications, kb_id):
    """Read both views at one HEAD and verify its sealed selection before returning."""
    with publications.registry.connection() as db:
        db.execute('BEGIN')
        repo = PublicationRepositories(db)
        head = repo.get_head(kb_id)
        if repo.get_knowledge_base(kb_id).status != 'active':
            raise RegistryConflict('KB is disabled')
        entries = ()
        if head.active_publication_id is not None:
            publications._environment(repo)
            manifest = publications._load(repo, kb_id, head.active_publication_id, verify_files=False)
            entries = manifest.entries
            if not entries:
                raise RegistryConflict('Published empty snapshots are not enabled')
        docs = tuple(db.execute('SELECT * FROM current_documents WHERE kb_id=? '
                                'ORDER BY document_id,version_id,revision_id', (kb_id,)))
        units = tuple(db.execute('SELECT * FROM current_document_units WHERE kb_id=? '
                                 'ORDER BY document_id,version_id,revision_id,unit_id', (kb_id,)))
        pin = (kb_id, head.active_publication_id, head.revision)
        expected_docs, expected_units = [], []
        for entry in entries:
            ref = entry.version.ref
            selected = (*pin, ref.document_id, ref.version_id, entry.revision.revision_id)
            expected_docs.append((*selected, entry.version.source_asset.asset_id, entry.version.source_sha256,
                                  entry.document.source_locator, entry.document.source_base))
            expected_units.extend((*selected, unit.ref.unit_id, unit.ref.content_asset.asset_id)
                                  for unit in entry.units)
        if ([tuple(row) for row in docs] != expected_docs or
                [tuple(row) for row in units] != expected_units):
            raise RegistryConflict('Current views differ from the sealed Manifest selection')
        return CurrentSnapshot(head, docs, units)


def _name_key(name):
    return _source_locator_key(name)[1]


def _validate_change(change, kb_id, *, allow_nested=False, allow_html=False):
    change = _validated(PendingChange, change)
    name = change.name
    parts = name.split('/')
    if (not name or (len(parts) > 1 and not allow_nested)
            or (allow_nested and unicodedata.normalize('NFC', name) != name)
            or any(not part or part in ('.', '..') or part.endswith((' ', '.'))
                   or PureWindowsPath(part).is_reserved()
                   or any(ord(c) < 32 or c in '<>:"\\|?*%#' for c in part) for part in parts)
            or PurePosixPath(name).suffix.lower() not in (('.md', '.docx', '.pdf', '.html') if allow_nested or allow_html else ('.md', '.docx', '.pdf'))):
        raise RegistryConflict('Expected a safe relative document locator')
    if (change.expected is None) != (change.action == 'insert'):
        raise RegistryConflict('Update and Delete require an exact old selection')
    if change.expected and change.expected.version.kb_id != kb_id:
        raise RegistryConflict('Expected selection belongs to another KB')
    if change.action == 'delete':
        if change.source_sha256 is not None or change.processing_profile is not None:
            raise RegistryConflict('Delete cannot specify replacement content')
    elif change.source_sha256 is None or change.processing_profile is None:
        raise RegistryConflict('Source hash and processing profile are required')
    return change


_MIXED_COMPACT_AUTHORITY = object()


class PendingService:
    """Only register and close batches. No candidate, processing, or publish capability."""

    def __init__(self, publications, *, ttl_us: int):
        if type(ttl_us) is not int or ttl_us <= 0:
            raise ValueError('A positive execution window is required')
        self.publications = publications
        self.ttl_us = ttl_us
        self._production_scope = None

    @classmethod
    def for_isolated_production(cls, publications, *, ttl_us, namespace, cluster_uuid, enabled):
        if enabled is not True:
            raise RegistryConflict('Explicit production preparation authorization required')
        from .pending_production_schema import check_scope
        check_scope(publications, namespace, cluster_uuid)
        obj = cls(publications, ttl_us=ttl_us)
        obj._production_scope = (namespace, cluster_uuid)
        return obj

    def _check_offline_paths(self):
        pub = self.publications
        if pub._mode == 'offline-test':
            checked_local_path(PROJECT_ROOT / 'codex', pub.registry.path)
            checked_local_path(PROJECT_ROOT / 'codex', pub.store.root)
        else:
            if self._production_scope is None:
                raise RegistryConflict('Pending writer requires an offline-test Registry')
            from .pending_production_schema import check_scope
            check_scope(pub, *self._production_scope)

    @contextmanager
    def _writer(self, kb_id, change_set_id):
        self._check_offline_paths()
        with self.publications.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            migrations.check_current(db)
            repo = PublicationRepositories(db)
            self.publications._environment(repo)
            if self._production_scope is not None:
                from .pending_production_schema import check_scope
                check_scope(self.publications, *self._production_scope, db=db)
            if repo.get_knowledge_base(kb_id).status != 'active':
                raise RegistryConflict('KB is disabled')
            from .session_maintenance import require_not_draining
            require_not_draining(db, kb_id)
            db.create_function('pending_writer', 2, lambda kb, cs: int(
                db.in_transaction and (kb, cs) == (kb_id, change_set_id)))
            try:
                yield db, repo
                db.commit()
            except sqlite3.IntegrityError as exc:
                raise RegistryConflict('Pending registration or reservation conflict') from exc

    def register(self, kb_id, *, expected_head, changes, source_root=None, nested_delete=False, unscoped_names=None, _compact_source=None, _compact_authority=None):
        from .maintenance_admission import operation
        with operation(self.publications, kb_id, 'publish'):
            return self._register_admitted(kb_id, expected_head=expected_head, changes=changes, source_root=source_root,
                                           nested_delete=nested_delete, unscoped_names=unscoped_names,
                                           _compact_source=_compact_source, _compact_authority=_compact_authority)

    def _register_admitted(self, kb_id, *, expected_head, changes, source_root=None, nested_delete=False, unscoped_names=None, _compact_source=None, _compact_authority=None):
        self._check_offline_paths()
        head = _validated(KBHead, expected_head)
        changes = tuple(_validate_change(c, kb_id, allow_nested=source_root is not None or nested_delete,
                                         allow_html=True) for c in changes)
        if source_root is not None and (nested_delete or any(c.action not in ('insert', 'update') for c in changes)):
            raise RegistryConflict('Directory identity requires insert or update')
        if nested_delete and any(c.action != 'delete' for c in changes):
            raise RegistryConflict('Nested delete only accepts delete actions')
        if unscoped_names is not None:
            if (_compact_authority is not _MIXED_COMPACT_AUTHORITY or _compact_source is None
                    or source_root is None or not getattr(self, '_b3_version_roots', False)
                    or any(c.action != 'insert' for c in changes)
                    or type(unscoped_names) is not list
                    or any(type(name) is not str for name in unscoped_names)
                    or unscoped_names != sorted(set(unscoped_names))
                    or not set(unscoped_names) <= {c.name for c in changes}):
                raise RegistryConflict('Invalid experimental unscoped selection')
        if unscoped_names is None and (_compact_source is not None or _compact_authority is not None):
            raise RegistryConflict('Mixed Compact scope requires an unscoped selection')
        if head.kb_id != kb_id or not changes:
            raise RegistryConflict('A matching KB and nonempty batch are required')
        snapshot = current_snapshot(self.publications, kb_id)
        if snapshot.head != head:
            raise RegistryConflict('Pending base HEAD changed')
        names = {}
        for row in snapshot.documents:
            names.setdefault(_name_key(row['source_locator']), []).append(row)
        change_set_id = 'cs-' + uuid4().hex
        items = []
        for change in changes:
            matches = names.get(_name_key(change.name), [])
            if change.action == 'insert':
                if matches:
                    raise RegistryConflict('Name is already in Current')
                document_id = 'doc-' + uuid4().hex
                version = revision = None
            else:
                expected = change.expected
                document_id, version = expected.version.document_id, expected.version.version_id
                revision = expected.revision_id
                if len(matches) != 1 or any(matches[0][k] != v for k, v in (
                        ('document_id', document_id), ('version_id', version), ('revision_id', revision),
                        ('source_locator', change.name), ('source_base', None))):
                    raise RegistryConflict('Name or exact selection differs from Current')
            items.append((change, document_id, version, revision))
        with self._writer(kb_id, change_set_id) as (db, repo):
            if self.publications._mode == 'offline-test':
                from .offline_drop_gate import require_open
                require_open(db, kb_id)
            else:
                from .production_drop_gate import require_open
                require_open(db, kb_id)
            if repo.get_head(kb_id) != head:
                raise RegistryConflict('Pending base HEAD changed')
            # Locator metadata is mutable in V5. Recheck the view under the lock.
            locked = tuple(db.execute('SELECT * FROM current_documents WHERE kb_id=? '
                                      'ORDER BY document_id,version_id,revision_id', (kb_id,)))
            if locked != snapshot.documents:
                raise RegistryConflict('Current document identity changed')
            request = dict(head=head.model_dump(), items=[
                dict(**change.model_dump(), document_id=doc) for change, doc, _, _ in items])
            if source_root is not None:
                from .source_roots import bind, stored_root_id
                has_root_table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='b1_source_roots'").fetchone()
                bound = has_root_table and db.execute('SELECT 1 FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
                if not bound and any('/' in row['source_locator'] for row in snapshot.documents):
                    raise RegistryConflict('Cannot bind a root while pre-existing nested document ownership is unknown')
                if any(c.action == 'update' for c in changes):
                    stored_root_id(db, kb_id)  # Updates cannot establish a new root binding.
                request['source_root_id'] = bind(db, kb_id, source_root, production_scope=(self.publications, self._production_scope) if self._production_scope is not None else None)
            elif nested_delete:
                from .source_roots import stored_root_id
                request['source_root_id'] = stored_root_id(db, kb_id)
            if unscoped_names is not None:
                request['unscoped_names'] = unscoped_names
                request['compact_source'] = _compact_source
                from .compact_source_scope import validate as validate_compact_scope
                validate_compact_scope(self.publications, repo, kb_id, request)
            payload = canonical(request)
            now = time.time_ns() // 1000
            # Large batches need longer than the base window: one more minute per file above 60.
            deadline = now + self.ttl_us + max(0, len(items) - 60) * 60_000_000
            db.execute("""INSERT INTO change_sets(kb_id,change_set_id,operation_id,origin,state,revision,
                base_publication_id,base_revision,request_json,request_sha256,created_at_us,expires_at_us,replay_until_us)
                VALUES(?,?,?,'native','open',0,?,?,?,?,?,?,?)""",
                (kb_id, change_set_id, 'op-' + uuid4().hex, head.active_publication_id, head.revision,
                 payload.decode(), digest(payload), now, deadline, deadline))
            for change, doc, version, revision in items:
                if change.action == 'insert':
                    # Fresh identity only. Legacy latest/withdrawal logic does not select Pending.
                    db.execute('INSERT INTO documents(kb_id,document_id,source_locator) VALUES(?,?,?)',
                               (kb_id, doc, change.name))
                db.execute("""INSERT INTO change_items(kb_id,change_set_id,document_id,action,name_key,
                    source_locator,expected_version_id,expected_revision_id,item_state,reservation_held)
                    VALUES(?,?,?,?,?,?,?,?,'staged',1)""",
                    (kb_id, change_set_id, doc, change.action, _name_key(change.name),
                     change.name, version, revision))
        return change_set_id

    def _register_mixed_compact(self, kb_id, *, expected_head, changes, source_root, unscoped_names, source_head, manifest_sha256):
        checked_local_path(PROJECT_ROOT / 'codex', self.publications.registry.path)
        checked_local_path(PROJECT_ROOT / 'codex', self.publications.store.root)
        if self.publications._mode == 'production':
            import httpx
            from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
            backend = self.publications._backend
            if type(backend) is not ProductionPendingBackend or type(backend.transport) is not httpx.MockTransport:
                raise RegistryConflict('Mixed Compact requires an isolated HTTP MockTransport')
        scope = dict(kb_id=source_head.kb_id, publication_id=source_head.active_publication_id,
                     revision=source_head.revision, manifest_sha256=manifest_sha256)
        return self.register(kb_id, expected_head=expected_head, changes=changes, source_root=source_root,
                             unscoped_names=unscoped_names, _compact_source=scope,
                             _compact_authority=_MIXED_COMPACT_AUTHORITY)

    def _register_production_compact(self, kb_id, *, expected_head, changes, source_root, unscoped_names, source_head, manifest_sha256):
        """Pin a verified production copy; the scope validator rechecks every stage."""
        from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
        from agentic_rag.registry.pending_production_schema import check_scope
        backend = self.publications._backend
        if (self.publications._mode != 'production' or type(backend) is not ProductionPendingBackend
                or backend.service is not self.publications or backend.preparation.pending is not self):
            raise RegistryConflict('Production Compact requires a bound verified backend')
        check_scope(self.publications, backend.namespace, backend.cluster_uuid)
        scope = dict(kb_id=source_head.kb_id, publication_id=source_head.active_publication_id,
                     revision=source_head.revision, manifest_sha256=manifest_sha256,
                     mode='production-shared-root-v1')
        return self.register(kb_id, expected_head=expected_head, changes=changes, source_root=source_root,
                             unscoped_names=unscoped_names, _compact_source=scope,
                             _compact_authority=_MIXED_COMPACT_AUTHORITY)

    def cancel(self, kb_id, change_set_id, *, expected_revision):
        from .maintenance_admission import operation
        with operation(self.publications, kb_id, 'publish'):
            return self._cancel_admitted(kb_id, change_set_id, expected_revision=expected_revision)

    def _cancel_admitted(self, kb_id, change_set_id, *, expected_revision):
        """Observe expiry or cancel. Terminalization and all releases are one commit."""
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('Expected an integer header revision')
        with self._writer(kb_id, change_set_id) as (db, _):
            now = time.time_ns() // 1000
            result = db.execute("""UPDATE change_sets SET revision=revision+1,
                state=CASE WHEN expires_at_us<=? THEN 'expired' ELSE 'cancelled' END
                WHERE kb_id=? AND change_set_id=? AND state IN ('open','frozen') AND revision=?""",
                (now, kb_id, change_set_id, expected_revision))
            if result.rowcount != 1:
                raise RegistryConflict('Change set is missing, stale or terminal')
