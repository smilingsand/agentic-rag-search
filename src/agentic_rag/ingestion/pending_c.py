"""Offline C preparation on an exact ChangeSet. File work precedes a short result CAS."""
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import time
import unicodedata

from agentic_rag.config import checked_local_path
from agentic_rag.domain.contracts import (
    ContractError, DerivedAsset, DocumentVersion, Id, KBHead, Model, RetrievalUnit, Sha256, UnitRef, VersionRef,
)
from agentic_rag.indexing.generation_documents import require_indexable
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.pending import PendingChange, PendingService, _name_key, _validate_change
from agentic_rag.registry.pending_preparation_schema import install_preparation, preparation_enabled
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.storage_paths import PROJECT_ROOT
from .c_admin import capture
from .c_pipeline import _identity, parsed_revision
from .parsers import LOCAL_PROCESSORS, DoclingParser, LocalTextParser, SourceSnapshot


class WorkPin(Model):
    kb_id: Id
    change_set_id: Id
    document_id: Id
    name: str
    revision: int
    ticket: Sha256


@dataclass(frozen=True)
class BatchItem:
    change: PendingChange
    row: sqlite3.Row


@dataclass(frozen=True)
class OpenBatch:
    header: sqlite3.Row
    head: KBHead
    items: dict[str, BatchItem]

    def pin(self, document_id, *, next_revision=False):
        item = self.items.get(document_id)
        if item is None:
            raise RegistryConflict('Unknown scoped Pending item')
        row = self.header
        fields = dict(kb_id=row['kb_id'], change_set_id=row['change_set_id'], document_id=document_id,
                      name=item.change.name, revision=row['revision'] + int(next_revision))
        # Server-issued operation identity stays out of worker inputs.
        ticket = hmac.new(row['operation_id'].encode(),
                          canonical([fields, row['request_sha256']]), hashlib.sha256).hexdigest()
        return WorkPin(**fields, ticket=ticket)


class PendingCPreparation:
    def __init__(self, pending: PendingService):
        self.pending = pending
        self.pub = pending.publications
        self.store = self.pub.store

    def _batch(self, repo, kb_id, cs, *, require_extension=True, state='open', only=None):
        """Validate the batch against its fixed request.

        ``only`` limits the per-item part to one document, so preparing N files
        stays linear. The complete check runs when the batch is enabled and at
        every later step up to the freeze and the publication.
        """
        db = repo._db
        self.pub._environment(repo)
        if require_extension and not preparation_enabled(db):
            raise RegistryConflict('C preparation extension is not enabled')
        h = db.execute('SELECT * FROM change_sets WHERE kb_id=? AND change_set_id=?', (kb_id, cs)).fetchone()
        if (h is None or h['origin'] != 'native' or h['state'] != state or h['allow_empty']
                or not h['created_at_us'] <= time.time_ns() // 1000 < h['expires_at_us']
                or repo.get_knowledge_base(kb_id).status != 'active'):
            raise RegistryConflict('Missing, closed, expired or disabled Pending batch')
        head = repo.get_head(kb_id)
        if (head.active_publication_id, head.revision) != (h['base_publication_id'], h['base_revision']):
            raise RegistryConflict('Pending base HEAD changed')
        raw = h['request_json'].encode()
        request = json.loads(raw)
        if (digest(raw) != h['request_sha256'] or canonical(request) != raw
                or request['head'] != head.model_dump() or not request['items']):
            raise RegistryConflict('Pending request fingerprint or base mismatch')
        root_id = request.get('source_root_id')
        unscoped = request.get('unscoped_names')
        if unscoped is not None:
            if (root_id is None or type(unscoped) is not list
                    or any(type(name) is not str for name in unscoped)
                    or unscoped != sorted(set(unscoped))
                    or not set(unscoped) <= {item.get('name') for item in request['items']}
                    or any(item.get('action') != 'insert' for item in request['items'])):
                raise RegistryConflict('Invalid pinned unscoped selection')
        if unscoped is not None:
            from agentic_rag.registry.compact_source_scope import validate as validate_compact_scope
            validate_compact_scope(self.pub, repo, kb_id, request, contents=only is None)
        elif 'compact_source' in request:
            raise RegistryConflict('Mixed Compact source requires an unscoped selection')
        if root_id is not None:
            from agentic_rag.registry.source_roots import stored_root_id
            if stored_root_id(db, kb_id) != root_id:
                raise RegistryConflict('Pinned source root identity differs')
        rows = {r['document_id']: r for r in db.execute(
            'SELECT * FROM change_items WHERE kb_id=? AND change_set_id=?', (kb_id, cs))}
        current = {}
        for row in db.execute('SELECT * FROM current_documents WHERE kb_id=?', (kb_id,)):
            current.setdefault(_name_key(row['source_locator']), []).append(row)
        if set(rows) != {data['document_id'] for data in request['items']} or len(rows) != len(request['items']):
            raise RegistryConflict('Unexpected items outside the fixed request')
        items = {}
        for data in request['items']:
            doc = data.pop('document_id')
            if only is not None and doc != only:
                continue
            change = _validate_change(data, kb_id, allow_nested=root_id is not None,
                                      allow_html=True)
            row = rows.pop(doc, None)
            key = _name_key(change.name)
            expected = change.expected
            version = expected.version.version_id if expected else None
            revision = expected.revision_id if expected else None
            if (row is None or row['reservation_held'] != 1
                    or (row['action'], row['source_locator'], row['name_key']) != (change.action, change.name, key)
                    or (row['expected_version_id'], row['expected_revision_id']) != (version, revision)):
                raise RegistryConflict('Pending rows differ from the fixed request')
            document = repo.get_document(kb_id, doc)
            matches = current.get(key, [])
            if (document.source_locator != change.name or document.source_base is not None
                    or (expected is None and matches)
                    or (expected and (expected.version.document_id != doc or len(matches) != 1 or
                        (matches[0]['document_id'], matches[0]['version_id'], matches[0]['revision_id'])
                        != (doc, version, revision)))):
                raise RegistryConflict('Pending document no longer matches its baseline identity')
            items[doc] = BatchItem(change, row)
        return OpenBatch(h, head, items)

    def enable(self, kb_id, change_set_id):
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, kb_id, 'publish'):
            return self._enable_admitted(kb_id, change_set_id)

    def _enable_admitted(self, kb_id, change_set_id):
        """Install or verify the exact trigger revision on this isolated Registry."""
        with self.pending._writer(kb_id, change_set_id) as (db, repo):
            self._batch(repo, kb_id, change_set_id, require_extension=False)
            install_preparation(db)

    @contextmanager
    def read_batch(self, kb_id, cs, *, only=None):
        self.pending._check_offline_paths()
        with self.pub.registry.connection() as db:
            db.execute('BEGIN')
            repo = PublicationRepositories(db)
            yield repo, self._batch(repo, kb_id, cs, only=only)

    def work_item(self, kb_id, change_set_id, name):
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, kb_id, 'publish'):
            return self._work_item_admitted(kb_id, change_set_id, name)

    def _work_item_admitted(self, kb_id, change_set_id, name):
        """Issue a revision-scoped worker ticket for one original request member."""
        with self.pub.registry.connection() as db:
            row = db.execute('SELECT document_id FROM change_items WHERE kb_id=? AND change_set_id=? AND source_locator=?',
                             (kb_id, change_set_id, name)).fetchone()
        # An unknown name still reports a closed or damaged batch first.
        with self.read_batch(kb_id, change_set_id, only=row and row[0]) as (_, batch):
            for doc, item in batch.items.items():
                if item.change.name == name:
                    return batch.pin(doc)
        raise RegistryConflict('Unknown exact item name')

    @staticmethod
    def _checked_item(batch, pin):
        actual = batch.pin(pin.document_id)
        if actual != pin:
            raise RegistryConflict('Stale or mismatched worker ticket')
        item = batch.items[pin.document_id]
        if item.row['item_state'] not in ('staged', 'failed'):
            raise RegistryConflict('Pending preparation is already complete')
        return item

    def _recheck(self, pin):
        with self.read_batch(pin.kb_id, pin.change_set_id, only=pin.document_id) as (_, batch):
            self._checked_item(batch, pin)

    @contextmanager
    def _result(self, pin, state, version, revision=None):
        with self.pending._writer(pin.kb_id, pin.change_set_id) as (db, repo):
            batch = self._batch(repo, pin.kb_id, pin.change_set_id, only=pin.document_id)
            self._checked_item(batch, pin)
            yield repo, batch
            header = batch.header
            db.create_function('pending_writer', 2, lambda kb, cs: 2 if (kb, cs) == (
                pin.kb_id, pin.change_set_id) and db.in_transaction else 0)
            exact = (pin.kb_id, pin.change_set_id, header['operation_id'], header['request_sha256'],
                     pin.revision, header['expires_at_us'], pin.document_id, state, version, revision)
            db.create_function('pending_result_pin', 10, lambda *args: int(
                args == exact and header['created_at_us'] <= time.time_ns() // 1000 < header['expires_at_us']))
            changed = db.execute("""UPDATE change_items SET item_state=?,new_version_id=?,new_revision_id=?
                WHERE kb_id=? AND change_set_id=? AND document_id=?""",
                (state, version, revision, pin.kb_id, pin.change_set_id, pin.document_id))
            if changed.rowcount != 1:
                raise RegistryConflict('Pending item disappeared')

    def _record_failure(self, pin, version):
        # If a different worker won or the batch closed, even failure cannot overwrite its result.
        with self._result(pin, 'failed', version):
            pass

    def capture_source(self, pin: WorkPin, source_path):
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.kb_id, 'publish'):
            return self._capture_source_admitted(pin, source_path)

    def capture_compact_source(self, pin: WorkPin):
        """Capture a source asset selected by the authenticated Compact request."""
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.kb_id, 'publish'):
            return self._capture_source_admitted(pin, None, _compact=True)

    def _capture_source_admitted(self, pin: WorkPin, source_path, *, _compact=False):
        """Capture a literal file or a pinned Compact source asset."""
        with self.read_batch(pin.kb_id, pin.change_set_id, only=pin.document_id) as (repo, batch):
            item = self._checked_item(batch, pin)
            change = item.change
            if change.action == 'delete' or item.row['new_version_id'] is not None:
                raise RegistryConflict('Item does not accept a source capture')
            prior = repo.get_document_version(change.expected.version) if change.expected else None
            request = json.loads(batch.header['request_json'])
            root_id = request.get('source_root_id')
            source_unscoped = change.name in request.get('unscoped_names', [])
            from agentic_rag.registry import version_roots
            roots_enabled = version_roots.enabled(repo._db)
            prior_root = version_roots.lookup(repo._db, prior.ref) if prior and roots_enabled else None
            provenance_mode = roots_enabled or bool(getattr(self.pending, '_b3_version_roots', False))
            root = None
            if root_id is not None:
                from agentic_rag.registry.source_roots import bound_root
                root = bound_root(repo._db, pin.kb_id, root_id)
        if _compact:
            scope = request.get('compact_source')
            if scope is None or request.get('unscoped_names') is None:
                raise RegistryConflict('Compact capture requires a pinned Compact request')
            # Enabling checked the whole scope; here the source HEAD and this entry are rechecked.
            with self.read_batch(pin.kb_id, pin.change_set_id, only=pin.document_id) as (repo, batch):
                self._checked_item(batch, pin)
                source_manifest = self.pub._load(repo, scope['kb_id'], scope['publication_id'], verify_files=False)
                entries = [entry for entry in source_manifest.entries
                           if entry.document.source_locator == change.name]
                if len(entries) != 1 or entries[0].version.source_sha256 != change.source_sha256:
                    raise RegistryConflict('Compact source selection differs from the pinned request')
                source, kind = self.store.read_asset_with_kind(scope['kb_id'], entries[0].version.source_asset)
                if kind != 'source':
                    raise RegistryConflict('Compact source asset kind differs')
        else:
            path = Path(source_path)
            if not path.is_absolute():
                raise RegistryConflict('Expected an absolute source path')
            if root is not None:
                checked_local_path(root, path)
                if unicodedata.normalize('NFC', path.relative_to(root).as_posix()) != change.name:
                    raise RegistryConflict('Source path differs from the pinned relative locator')
            elif path.name != change.name:
                raise RegistryConflict('Expected the exact registered source basename')
            if self.pub._mode == 'production' and getattr(self.pending, '_default_inputs', False):
                from .c_admin import find_inputs
                if find_inputs([str(path)], allow_html=True) != [path]:
                    raise RegistryConflict('Source path changed or is ambiguous')
            else:
                checked_local_path(PROJECT_ROOT / 'codex', path)
        try:
            if not _compact:
                source = capture(path)
            if digest(source) != change.source_sha256:
                raise RegistryConflict('Captured bytes differ from the fixed source hash')
            self._recheck(pin)
            saved = self.store.put_source(pin.kb_id, source)
            if saved.sha256 != change.source_sha256 or self.store.verify_asset(pin.kb_id, saved).kind != 'source':
                raise RegistryConflict('Captured Source Asset differs from request')
        except (OSError, ValueError, ContractError):
            self._record_failure(pin, None)
            raise
        desired_root = root_id if provenance_mode and not source_unscoped else None
        if prior and prior.source_asset == saved and (not provenance_mode or prior_root == desired_root):
            version = prior
        else:
            previous = prior.ref.version_id if prior else None
            if provenance_mode and (desired_root is not None or prior_root is not None):
                version_id = _identity('v-', previous, saved.sha256, 'b3-version-root', desired_root)
            else:
                version_id = _identity('v-', previous, saved.sha256) if prior else 'v-' + saved.sha256
            ref = VersionRef(kb_id=pin.kb_id, document_id=pin.document_id, version_id=version_id)
            version = DocumentVersion(ref=ref, source_asset=saved, source_sha256=saved.sha256,
                                      previous_version_id=previous)
        with self._result(pin, 'staged', version.ref.version_id) as (repo, batch):
            db = repo._db
            if prior and version_roots.lookup(db, prior.ref) != prior_root:
                raise RegistryConflict('Previous version root changed during capture')
            if desired_root is not None:
                version_roots.install(db, self.pub, production_scope=self.pending._production_scope)
            repo.register_asset(saved)
            if desired_root is not None:
                version_roots.register_version(db, self, pin, version, desired_root, change.name)
            else:
                repo.create_document_version(version)
            next_pin = batch.pin(pin.document_id, next_revision=True)
        return next_pin

    def copy_compact_parsed(self, pin: WorkPin):
        """Copy a pinned whole-document parse into the target KB without reparsing."""
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.kb_id, 'publish'):
            with self.read_batch(pin.kb_id, pin.change_set_id, only=pin.document_id) as (repo, batch):
                item = self._checked_item(batch, pin)
                request = json.loads(batch.header['request_json'])
                scope = request.get('compact_source')
                if not scope or scope.get('mode') != 'production-shared-root-v1' or not item.row['new_version_id']:
                    raise RegistryConflict('Pinned production Compact capture required')
                manifest = self.pub._load(repo, scope['kb_id'], scope['publication_id'], verify_files=False)
                entries = [entry for entry in manifest.entries if entry.document.source_locator == item.change.name]
                if len(entries) != 1:
                    raise RegistryConflict('Compact parsed source selection differs')
                source_entry = entries[0]
                if (len(source_entry.units) != 1 or len(source_entry.derived_assets) != 1
                        or source_entry.units[0].kind != 'whole_document' or source_entry.units[0].locator != 'whole'
                        or source_entry.units[0].ref.content_asset != source_entry.derived_assets[0].ref
                        or source_entry.derived_assets[0].kind != 'markdown'):
                    raise RegistryConflict('Compact requires an exact whole-document parse')
                source, kind = self.store.read_asset_with_kind(scope['kb_id'], source_entry.derived_assets[0].ref)
                if kind != 'markdown' or digest(source) != source_entry.derived_assets[0].ref.sha256:
                    raise RegistryConflict('Compact parsed asset differs')
                ref = VersionRef(kb_id=pin.kb_id, document_id=pin.document_id, version_id=item.row['new_version_id'])
                version = repo.get_document_version(ref)
                if version.source_sha256 != source_entry.version.source_sha256:
                    raise RegistryConflict('Compact target source differs')
                revision = source_entry.revision.model_copy(update={'version': ref})
                parts = (pin.kb_id, pin.document_id, ref.version_id, revision.revision_id)
            self._recheck(pin)
            saved = self.store.put_derived(pin.kb_id, _identity('c-asset-', *parts), 'markdown', source)
            if saved.sha256 != source_entry.derived_assets[0].ref.sha256 or self.store.verify_asset(pin.kb_id, saved).kind != 'markdown':
                raise RegistryConflict('Compact target parsed asset differs')
            asset = DerivedAsset(ref=saved, version=ref, processing_revision_id=revision.revision_id,
                                 kind='markdown', processor=revision.processor, processor_version=revision.processor_version)
            unit = RetrievalUnit(ref=UnitRef(version=ref, content_revision_id=revision.revision_id,
                                            unit_id=_identity('c-unit-', *parts), content_asset=saved),
                                 kind='whole_document', locator='whole')
            with self._result(pin, 'ready', ref.version_id, revision.revision_id) as (repo, _):
                repo.create_processing_revision(revision)
                repo.register_asset(saved)
                repo.register_derived_asset(asset)
                repo.register_retrieval_unit(unit)

    def parse_item(self, pin: WorkPin):
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.kb_id, 'publish'):
            return self._parse_item_admitted(pin)

    def _parse_item_admitted(self, pin: WorkPin):
        """Parse the registered immutable bytes or mark an exact Delete intent ready."""
        with self.read_batch(pin.kb_id, pin.change_set_id, only=pin.document_id) as (repo, batch):
            item = self._checked_item(batch, pin)
            change = item.change
            version_id = item.row['new_version_id']
            if change.action != 'delete':
                if version_id is None:
                    raise RegistryConflict('Capture the immutable source before parsing')
                ref = VersionRef(kb_id=pin.kb_id, document_id=pin.document_id, version_id=version_id)
                version = repo.get_document_version(ref)
        if change.action == 'delete':
            with self._result(pin, 'ready', None):
                pass
            return
        try:
            source, kind = self.store.read_asset_with_kind(pin.kb_id, version.source_asset)
            if kind != 'source' or version.source_sha256 != change.source_sha256:
                raise RegistryConflict('Registered source differs from fixed request')
            snapshot = SourceSnapshot(source, change.source_sha256, Path(change.name).suffix[1:].lower())
            profile = change.processing_profile
            parser = DoclingParser() if profile == 'docling' else LocalTextParser(profile)
            parsed = parser.parse(snapshot)
            revision = parsed_revision(ref.kb_id, ref.document_id, source, parsed, version_id=version_id)
            if profile == 'docling':
                options = dict(parsed.effective_options)
                expected_options = DoclingParser.profile_options(snapshot.extension)
                profile_matches = (parsed.processor == 'docling' and parsed.processor_version == '2.148.0'
                                   and options == expected_options
                                   and digest(canonical(options)) == parsed.config_fingerprint)
            else:
                profile_matches = ((parsed.processor, parsed.processor_version) == LOCAL_PROCESSORS[profile]
                                   and parsed.config_fingerprint == digest(profile.encode()))
            if not profile_matches:
                raise RegistryConflict('Parser output differs from the fixed profile')
            require_indexable(parsed.markdown.decode('utf-8'))
            parts = (pin.kb_id, pin.document_id, version_id, revision.revision_id)
            self._recheck(pin)
            saved = self.store.put_derived(pin.kb_id, _identity('c-asset-', *parts), 'markdown', parsed.markdown)
            if saved.sha256 != parsed.output_sha256 or self.store.verify_asset(pin.kb_id, saved).kind != 'markdown':
                raise RegistryConflict('Derived Asset differs from parser output')
        except Exception:  # third-party parsers raise their own types
            self._record_failure(pin, version_id)
            raise
        asset = DerivedAsset(ref=saved, version=ref, processing_revision_id=revision.revision_id,
                             kind='markdown', processor=revision.processor, processor_version=revision.processor_version)
        unit = RetrievalUnit(ref=UnitRef(version=ref, content_revision_id=revision.revision_id,
                                        unit_id=_identity('c-unit-', *parts), content_asset=saved),
                             kind='whole_document', locator='whole')
        with self._result(pin, 'ready', version_id, revision.revision_id) as (repo, _):
            repo.create_processing_revision(revision)
            repo.register_asset(saved)
            repo.register_derived_asset(asset)
            repo.register_retrieval_unit(unit)
