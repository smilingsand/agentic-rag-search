"""Explicit codex-only, persistent synthetic index for cross-process development."""
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from agentic_rag.config import checked_local_path
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry.pending import PendingService
from agentic_rag.storage_paths import PROJECT_ROOT
from agentic_rag.kb_storage import _isolated_targets

MARKER = 'agentic-rag-offline-synthetic-v1'


def root_path(value):
    if not value:
        raise ValueError('Offline mode requires --storage-root')
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    checked_local_path(PROJECT_ROOT / 'codex', path)
    _isolated_targets(str(path))
    return path


def _marker(root):
    path = checked_local_path(root, root / '.synthetic-offline')
    if not path.is_file() or path.stat().st_nlink != 1 or path.read_text(encoding='ascii') != MARKER:
        raise ValueError('Not an initialized synthetic offline root')


def initialize(value, *, bound_instance=False):
    root = root_path(value)
    if root.exists():
        raise ValueError('Offline initialization requires a new, nonexistent root')
    if not root.parent.is_dir():
        raise ValueError('Offline root parent must already exist')
    root.mkdir()
    with (root / '.synthetic-offline').open('x', encoding='ascii') as stream:
        stream.write(MARKER)
    from contextlib import nullcontext
    from agentic_rag.registry.instance_lock import hold
    with hold(root, create=True) if bound_instance else nullcontext():
        registry, store = _isolated_targets(str(root))
        registry.initialize()
        index = PersistentFakeIndex(root, create=True)
        backend = OfflineGenerationVerifier(store, index)
        PublicationService.for_offline_tests(registry, store, backend)
    return {'mode': 'offline-test', 'status': 'initialized', 'storage_root': str(root)}


class PersistentFakeIndex:
    """SQLite-backed exact readback, never network; all targets are create-only."""
    cluster_uuid = 'synthetic-offline-cluster'

    def __init__(self, root, *, create=False):
        self.root = root_path(str(root))
        _marker(self.root)
        from agentic_rag.registry.instance_lock import require
        require(self.root)
        self.path = checked_local_path(self.root, self.root / 'fake-index.sqlite3')
        if create:
            with self.path.open('xb'):
                pass
            with sqlite3.connect(self.path) as db:
                db.execute('CREATE TABLE fake_indices (name TEXT PRIMARY KEY, target TEXT NOT NULL, uuid TEXT NOT NULL, sealed INTEGER NOT NULL, mapping TEXT NOT NULL, documents TEXT NOT NULL)')
        if not self.path.is_file() or self.path.stat().st_nlink != 1:
            raise ValueError('Synthetic index database missing or unsafe')

    def _connect(self):
        from agentic_rag.registry.instance_lock import require
        require(self.root)
        for suffix in ('', '-journal', '-wal', '-shm'):
            checked_local_path(self.root, Path(str(self.path) + suffix))
        if not self.path.is_file() or self.path.stat().st_nlink != 1:
            raise ValueError('Synthetic index database missing or unsafe')
        return sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=3)

    @staticmethod
    def _dump(value):
        return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)

    def create(self, target, mapping):
        if target.cluster_uuid != self.cluster_uuid:
            raise ValueError('Synthetic cluster identity mismatch')
        uuid = uuid4().hex
        with self._connect() as db:
            db.execute('INSERT INTO fake_indices VALUES (?,?,?,?,?,?)',
                       (target.physical_index_name, self._dump(target.model_dump()), uuid, 0, self._dump(mapping), '{}'))
        return uuid

    def write(self, target, uuid, documents):
        with self._connect() as db:
            result = db.execute('UPDATE fake_indices SET documents=? WHERE name=? AND target=? AND uuid=? AND sealed=0 AND documents=?',
                (self._dump(documents), target.physical_index_name, self._dump(target.model_dump()), uuid, '{}'))
            if result.rowcount != 1:
                raise ValueError('Synthetic index cannot be overwritten or target differs')

    def seal(self, target, uuid):
        with self._connect() as db:
            result = db.execute('UPDATE fake_indices SET sealed=1 WHERE name=? AND target=? AND uuid=? AND sealed=0',
                (target.physical_index_name, self._dump(target.model_dump()), uuid))
            if result.rowcount != 1:
                raise ValueError('Synthetic index cannot be sealed')

    def read(self, target):
        with self._connect() as db:
            row = db.execute('SELECT target,uuid,sealed,mapping,documents FROM fake_indices WHERE name=?',
                             (target.physical_index_name,)).fetchone()
        if row is None:
            raise ValueError('Synthetic index not found')
        if row[2] not in (0, 1):
            raise ValueError('Invalid synthetic seal state')
        return dict(target=json.loads(row[0]), uuid=row[1], sealed=bool(row[2]),
                    mapping=json.loads(row[3]), documents=json.loads(row[4]), errors=[])


def workflow(value):
    root = root_path(value)
    _marker(root)
    registry, store = _isolated_targets(str(root))
    if not registry.path.is_file():
        raise ValueError('Synthetic Registry missing')
    io = PersistentFakeIndex(root)
    backend = OfflineGenerationVerifier(store, io)
    pub = PublicationService.for_offline_tests(registry, store, backend)
    return PendingPublicationWorkflow(PendingCPreparation(PendingService(pub, ttl_us=3_600_000_000)))


def batch_status(value, kb_id, change_set_id, *, cancel=False):
    w = workflow(value)
    with w.pub.registry.connection() as db:
        row = db.execute('SELECT state,revision,result_json FROM change_sets WHERE kb_id=? AND change_set_id=?',
                         (kb_id, change_set_id)).fetchone()
        if row is None:
            raise ValueError('Unknown ChangeSet')
        items = [dict(item) for item in db.execute(
            'SELECT source_locator,action,item_state,reservation_held FROM change_items '
            'WHERE kb_id=? AND change_set_id=? ORDER BY source_locator', (kb_id, change_set_id))]
    if cancel:
        w.prep.pending.cancel(kb_id, change_set_id, expected_revision=row['revision'])
        return batch_status(value, kb_id, change_set_id)
    return {'mode': 'offline-test', 'change_set_id': change_set_id, 'state': row['state'],
            'revision': row['revision'], 'result': json.loads(row['result_json']) if row['result_json'] else None,
            'items': items}


def query(value, kb_id, text):
    if not isinstance(text, str) or not text.strip() or len(text) > 1000:
        raise ValueError('Query must contain 1..1000 characters')
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    w = workflow(value)
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    app = QueryApplication.open(sessions, kb_id=kb_id, ttl_seconds=600)
    try:
        scope = sessions.resolve_session(kb_id, app._session_id, token=app._token)
        manifest = sessions._publication.get_manifest(kb_id, scope.publication_id)
        target = w.backend.target(manifest, scope.namespace)
        w.backend.inspect(manifest, target, sealed=True)
        data = w.backend.io.read(target)
        matches = []
        for document in data['documents'].values():
            if text.casefold() not in document['text'].casefold():
                continue
            result = app.find_tool.find(document['document_id'], text)
            if result.matches:
                matches.append(result.model_dump(mode='json'))
        return {'mode': 'offline-test', 'method': 'literal', 'publication_id': scope.publication_id,
                'generation_id': scope.generation_id, 'results': matches}
    finally:
        app.close()


def compact(value, source_kb, target_kb, *, dry_run=False, target_name=None, experimental_b=False, change_set=None):
    """Copy an offline snapshot using the shared ChangeSet implementation."""
    from agentic_rag.compact_pending import compact_workflow, resume_mixed_compact
    w = workflow(value)
    if experimental_b:
        w = PendingPublicationWorkflow(w.prep, experimental_relations=True)
        if change_set:
            if source_kb or dry_run or target_name:
                raise ValueError('Mixed Compact resume accepts only the target and ChangeSet')
            result = resume_mixed_compact(w, target_kb, change_set)
        else:
            result = compact_workflow(w, source_kb, target_kb, dry_run=dry_run, target_name=target_name, experimental_mixed=True)
        result['mode'] = 'offline-test-experimental-b'
        source_id = result.get('source_kb', source_kb)
        result['compact'] = {'source_kb': source_id, 'target_kb': target_kb,
                             'target_name': target_name or target_kb}
        if result.get('status') == 'activated' and result.get('stage') == 'published':
            # Report only a fully verified, still-current target selection.  A
            # reporting failure cannot undo a publication already activated.
            try:
                head = w.pub.get_head(target_kb)
                if head.active_publication_id != result.get('publication_id'):
                    raise ValueError('Activated target HEAD changed before summary')
                manifest, _, _ = w.pub.verify_query_publication(target_kb, head.active_publication_id)
                if w.pub.get_head(target_kb) != head or manifest.kb_id != target_kb:
                    raise ValueError('Target HEAD changed during summary verification')
                with w.pub.registry.connection() as db:
                    source_row = db.execute('SELECT name FROM knowledge_bases WHERE kb_id=?', (source_id,)).fetchone()
                    target_row = db.execute('SELECT name FROM knowledge_bases WHERE kb_id=?', (target_kb,)).fetchone()
                if source_row is None or target_row is None:
                    raise ValueError('Compact KB name is unavailable for summary')
                result['compact']['source_name'] = source_row['name']
                result['compact']['target_name'] = target_row['name']
                result['compact']['document_count'] = len(manifest.entries)
            except Exception as exc:
                result['compact']['summary_verification_error'] = type(exc).__name__
        return result
    if change_set:
        raise ValueError('ChangeSet resume requires experimental B')
    return compact_workflow(w, source_kb, target_kb, dry_run=dry_run, target_name=target_name)


def require_quiescent(value):
    """Refuse a preview before any connection can recover or remove a journal."""
    root = root_path(value)
    for name in ('registry.sqlite3', 'fake-index.sqlite3'):
        if any((root / (name + suffix)).exists() for suffix in ('-journal', '-wal', '-shm')):
            raise ValueError('Preview requires quiescent SQLite files without journal sidecars')


def drop_preview(value, kb_id, confirm):
    """Read-only inventory; this is not authorization or an executable drop plan."""
    from agentic_rag.domain.contracts import AssetRef
    from agentic_rag.kb_lifecycle import _id
    from agentic_rag.registry import migrations

    _id(kb_id)
    if confirm != kb_id:
        raise ValueError('Confirmation must exactly match KB ID')
    root = root_path(value)
    _marker(root)
    registry, store = _isolated_targets(str(root))
    registry._check_path()
    if not registry.path.is_file():
        raise ValueError('Synthetic Registry missing')
    require_quiescent(value)
    fake = PersistentFakeIndex(root)
    with sqlite3.connect(registry.path.as_uri() + '?mode=ro&immutable=1', uri=True) as db:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN')
        migrations.check_current(db)
        from agentic_rag.registry.pending_preparation_schema import preparation_enabled
        preparation_enabled(db)  # Validate installed V6 and optional rev1/rev2 definitions.
        env = db.execute('SELECT mode,namespace,store_root FROM publication_environment WHERE singleton=1').fetchone()
        if env is None or env['mode'] != 'offline-test' or env['store_root'] != str(store.root):
            raise ValueError('Registry offline binding does not match the AssetStore')
        kb = db.execute('SELECT kb_id,status FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()
        if kb is None:
            raise ValueError('KB not found')
        head = db.execute('SELECT active_publication_id,revision FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
        if head is None:
            raise ValueError('KB Head missing')
        names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
        counts = {}
        for name in names:
            if not name.replace('_', '').isalnum() or not name.isascii():
                raise ValueError('Unexpected Registry table name')
            cols = [r['name'] for r in db.execute(f'PRAGMA table_info("{name}")')]
            if 'kb_id' in cols:
                count = db.execute(f'SELECT count(*) FROM "{name}" WHERE kb_id=?', (kb_id,)).fetchone()[0]
                if count:
                    counts[name] = count
        receipts = db.execute('SELECT count(*) FROM session_operations o JOIN query_sessions s ON s.session_id=o.session_id WHERE s.kb_id=?', (kb_id,)).fetchone()[0]
        sessions = [dict(r) for r in db.execute("SELECT state,count(*) AS count FROM query_sessions WHERE kb_id=? GROUP BY state", (kb_id,))]
        batches = [dict(r) for r in db.execute("SELECT change_set_id,state FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired') ORDER BY change_set_id", (kb_id,))]
        has_pending = 'pending_publications' in names
        if has_pending:
            generation_sql = ('''SELECT g.generation_id,g.physical_index_name,p.publication_id,p.manifest_sha256,
                w.index_uuid AS recorded_uuid,w.stage AS workflow_stage FROM index_generations g
                LEFT JOIN publications p ON (p.kb_id,p.generation_id)=(g.kb_id,g.generation_id)
                LEFT JOIN pending_publications w ON (w.kb_id,w.publication_id)=(p.kb_id,p.publication_id)
                WHERE g.kb_id=? ORDER BY g.generation_id''')
        else:
            generation_sql = ('''SELECT g.generation_id,g.physical_index_name,p.publication_id,p.manifest_sha256,
                NULL AS recorded_uuid,NULL AS workflow_stage FROM index_generations g
                LEFT JOIN publications p ON (p.kb_id,p.generation_id)=(g.kb_id,g.generation_id)
                WHERE g.kb_id=? ORDER BY g.generation_id''')
        generation_rows = [dict(r) for r in db.execute(generation_sql, (kb_id,))]
        assets = []
        for row in db.execute('SELECT kb_id,asset_id,sha256,storage_ref FROM assets WHERE kb_id=? ORDER BY asset_id', (kb_id,)):
            ref = AssetRef(**dict(row))
            try:
                data = store.read_asset(kb_id, ref)
                assets.append({'asset_id': ref.asset_id, 'storage_ref': ref.storage_ref, 'sha256': ref.sha256, 'bytes': len(data), 'verified': True})
            except Exception as exc:
                assets.append({'asset_id': ref.asset_id, 'storage_ref': ref.storage_ref, 'sha256': ref.sha256, 'bytes': None,
                               'verified': False, 'error': type(exc).__name__})
    # Diagnostic traversal only: registered and unregistered files remain non-authoritative.
    import os
    import stat
    from agentic_rag.publication.manifest import digest
    target_dir = store._safe(store.root / store._kb(kb_id))
    if not target_dir.is_dir():
        raise ValueError('KB asset directory missing')
    registered_paths = {item['storage_ref'] for item in assets}
    observed_files = []
    def fail_walk(exc):
        raise ValueError('Cannot inventory asset tree') from exc
    for directory, dirs, files in os.walk(target_dir, followlinks=False, onerror=fail_walk):
        directory = store._safe(Path(directory))
        for name in dirs:
            child = store._safe(directory / name)
            if not stat.S_ISDIR(child.lstat().st_mode):
                raise ValueError('Unexpected non-directory in asset tree')
        for name in files:
            path = store._safe(directory / name)
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError('Unexpected file or hard link in asset tree')
            data = store._read_file(path, limit=store.max_asset_bytes)
            after = path.lstat()
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError('Asset tree changed during inventory')
            relative = path.relative_to(store.root).as_posix()
            observed_files.append({'storage_ref': relative, 'bytes': len(data), 'sha256': digest(data),
                                   'device': before.st_dev, 'inode': before.st_ino,
                                   'registered': relative in registered_paths})
            if len(observed_files) > 10000:
                raise ValueError('Asset tree inventory limit exceeded')
    observed_files.sort(key=lambda row: row['storage_ref'])
    orphan_indices = []
    malformed_indices = 0
    with sqlite3.connect(fake.path.as_uri() + '?mode=ro&immutable=1', uri=True) as index_db:
        index_db.execute('PRAGMA query_only=ON')
        known_names = {item['physical_index_name'] for item in generation_rows}
        for index_name, raw, index_uuid, sealed in index_db.execute('SELECT name,target,uuid,sealed FROM fake_indices'):
            try:
                target = json.loads(raw)
                if not isinstance(target, dict) or not isinstance(target.get('kb_id'), str):
                    raise ValueError('Invalid target')
                if target['kb_id'] == kb_id and index_name not in known_names:
                    orphan_indices.append({'physical_index_name': index_name, 'index_uuid': index_uuid,
                                           'sealed': sealed, 'target_identity': target, 'ownership': 'unknown'})
            except (ValueError, TypeError):
                malformed_indices += 1
        for item in generation_rows:
            row = index_db.execute('SELECT target,uuid,sealed FROM fake_indices WHERE name=?', (item['physical_index_name'],)).fetchone()
            item['bytes'] = None
            item['index_uuid'] = None
            item['ownership'] = 'unknown'
            if row is not None:
                try:
                    target = json.loads(row[0])
                    item['target_identity'] = target
                    if ((target['kb_id'], target['generation_id'], target['physical_index_name'], target['cluster_uuid'], target['namespace'], target['publication_id'], target['manifest_sha256']) == (kb_id, item['generation_id'], item['physical_index_name'], fake.cluster_uuid, env['namespace'], item['publication_id'], item['manifest_sha256']) and isinstance(row[1], str) and row[1].strip() and row[1] == item['recorded_uuid'] and row[2] == 1 and item['workflow_stage'] == 'activated'):
                        item.update(index_uuid=row[1], ownership='matched', sealed=bool(row[2]))
                except (ValueError, TypeError, KeyError):
                    pass
    blockers = ['single_admin_quiescence_required', 'inflight_operations_and_unregistered_files_not_verified']
    if any(row['state'] == 'active' for row in sessions):
        blockers.append('active_sessions')
    if batches:
        blockers.append('unsettled_changesets')
    if any(not item['verified'] for item in assets):
        blockers.append('unverified_assets')
    if any(item['ownership'] != 'matched' for item in generation_rows):
        blockers.append('unverified_indices')
    if orphan_indices or malformed_indices:
        blockers.append('unknown_index_ownership')
    if any(not item['registered'] for item in observed_files):
        blockers.append('unregistered_file_ownership')
    return {'mode': 'offline-test', 'dry_run': True, 'kb_id': kb_id, 'head': dict(head),
            'registry_record_counts': counts, 'session_operation_count': receipts,
            'sessions': sessions, 'unsettled_changesets': batches, 'assets': assets,
            'verified_asset_bytes': sum(item['bytes'] for item in assets if item['verified']),
            'generations': generation_rows, 'observed_files': observed_files,
            'orphan_indices': orphan_indices, 'malformed_index_records': malformed_indices, 'blockers': blockers,
            'limitations': ['Quiescent SQLite files required; concurrent writers are not excluded',
                            'Registry and Fake Index inventories are not one atomic snapshot',
                            'Observed file ownership and shared references are not verified',
                            'Index identity match is not deletion authorization or full index validation',
                            'Physical index size is unknown', 'Execution requires stopped processes and a single trusted administrator']}


def prepare_drop(value, kb_id, confirm, *, _b_aware=False, _owner_credential=None):
    """Close offline admission; no physical cleanup occurs."""
    from agentic_rag.kb_lifecycle import _id
    from agentic_rag.registry.offline_drop_gate import close
    _id(kb_id)
    if confirm != kb_id:
        raise ValueError('Confirmation must exactly match KB ID')
    w = workflow(value)
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        result = close(db, kb_id, _b_store=w.pub.store if _b_aware else None, _owner_credential=_owner_credential)
        db.commit()
    return result


def inventory_drop(value, kb_id, confirm, task_id, *, _owner_credential=None):
    """Persist a provisional, non-authoritative snapshot for an existing gate."""
    from agentic_rag.kb_lifecycle import _id
    from agentic_rag.registry.drop_inventory import load, save, _check_bound_admission
    _id(kb_id)
    if confirm != kb_id:
        raise ValueError('Confirmation must exactly match KB ID')
    if not task_id:
        raise ValueError('Inventory requires an exact drop task ID')
    w = workflow(value)
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        prior = load(db, kb_id, task_id)
        if prior is not None:
            _check_bound_admission(db, kb_id, _owner_credential)
        db.rollback()
    if prior is not None:
        return prior
    preview = drop_preview(value, kb_id, confirm)
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        result = save(db, kb_id, task_id, preview, _owner_credential=_owner_credential)
        db.commit()
    return result


def _compact_drop_files(w, kb_id, preview):
    """Authorize only a verified target-owned mixed Compact copy in a frozen plan."""
    from .registry.offline_cleanup import verified_compact_source_files
    from .registry.offline_disposal_rehearsal import _preflight_b_drop
    with w.pub.registry.connection() as db:
        db.execute('BEGIN')
        _preflight_b_drop(db, kb_id, w.pub.store)
        has_root = db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_source_roots'").fetchone()
        row = db.execute('SELECT root_path FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone() if has_root else None
        expected = w.pub.store._safe(w.pub.store.root / w.pub.store._kb(kb_id) / 'compact_source')
        if row is None or Path(row['root_path']) != expected:
            return ()
        return verified_compact_source_files(db, w.pub.store, kb_id, preview['observed_files'])


def execute_drop(value, kb_id, confirm, *, _fault=None, _b_aware=False, _receipt_id=None, _owner_credential=None):
    """Drop a published synthetic KB under the documented single-admin assumption."""
    from agentic_rag.kb_lifecycle import _id, delete_empty_kb
    from agentic_rag.registry.offline_cleanup import get, save, build_plan, cleanup_resources
    from agentic_rag.registry.offline_disposal_rehearsal import rehearse
    _id(kb_id)
    if confirm != kb_id:
        raise ValueError('Confirmation must exactly match KB ID')
    w = workflow(value)
    from agentic_rag.registry import instance_lock
    bound = (w.pub.store.root / instance_lock.BINDING).is_file()
    if bound and (not _b_aware or _owner_credential is None):
        raise ValueError('Bound Drop requires supervised experimental B authorization')
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if bound:
            from agentic_rag.registry import maintenance_admission
            if not maintenance_admission._definitions(db):
                raise ValueError('Bound Drop requires supervised admission')
            maintenance_admission.verify(db)
        existing = get(db, kb_id, _owner_credential=_owner_credential)
        kb = db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()
        head = db.execute('SELECT active_publication_id FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
        from agentic_rag.registry import maintenance_admission
        if kb is not None and maintenance_admission._definitions(db):
            from agentic_rag.registry.drop_inventory import _check_bound_admission
            _check_bound_admission(db, kb_id, _owner_credential)
            if head is not None and head[0] is None:
                raise ValueError('Supervised empty KB disposal is not supported')
        if _receipt_id is not None:
            if not _b_aware or kb is not None or existing is not None:
                raise ValueError('Completed receipt replay requires an absent KB and experimental B mode')
            completed = get(db, kb_id, _receipt_id, _owner_credential=_owner_credential)
            if completed is None or completed['state'] != 'complete':
                raise ValueError('Exact completed Drop receipt not found')
            db.rollback()
            return {'status':'deleted', 'kb_id':kb_id, 'task_id':_receipt_id,
                    'mode':'offline-test', 'replayed':True}
        db.rollback()
    if existing is None and kb is None:
        raise ValueError('KB not found')
    if existing is None and head is not None and head[0] is None:
        return delete_empty_kb(w.pub.registry, w.pub.store, kb_id=kb_id, confirm=confirm, mode='offline-test')
    if existing is None:
        gate = prepare_drop(value, kb_id, confirm, _b_aware=_b_aware, _owner_credential=_owner_credential)
        blocked = [x for x in gate['blockers'] if x not in ('cleanup_not_started','inflight_operations_not_verified')]
        if blocked:
            return {'status': 'blocked', 'kb_id': kb_id, 'task_id': gate['task_id'], 'blockers': blocked}
        task = gate['task_id']
        saved = inventory_drop(value, kb_id, confirm, task, _owner_credential=_owner_credential)
        preview = drop_preview(value, kb_id, confirm)
        compact_files = _compact_drop_files(w, kb_id, preview) if _b_aware else ()
        plan = build_plan(w.pub.store, kb_id, task, saved['snapshot'], saved['snapshot_sha256'], preview, compact_files=compact_files)
        with w.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = save(db, kb_id, task, saved['snapshot_sha256'], plan, _owner_credential=_owner_credential)
            db.commit()
    task = existing['task_id']
    if existing['state'] == 'planned':
        saved = inventory_drop(value, kb_id, confirm, task, _owner_credential=_owner_credential)
        fresh = drop_preview(value, kb_id, confirm)
        compact_files = _compact_drop_files(w, kb_id, fresh) if _b_aware else ()
        plan = build_plan(w.pub.store, kb_id, task, saved['snapshot'], saved['snapshot_sha256'], fresh, compact_files=compact_files)
        if plan != existing['plan']:
            raise ValueError('Cleanup plan differs from current resources')
        rehearse(w, kb_id, task, _commit=True, _owner_credential=_owner_credential)
        existing['state'] = 'registry_deleted'
    try:
        if _fault:
            _fault('after_registry_commit')
        cleanup_resources(w, kb_id, task, existing['plan'], _fault=_fault, _owner_credential=_owner_credential)
        with w.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            current = get(db, kb_id, task, _owner_credential=_owner_credential)
            if current is None or current['state'] != 'registry_deleted' or current['plan'] != existing['plan']:
                raise ValueError('Cleanup ledger state changed')
            db.execute("UPDATE synthetic_cleanup_plans SET state='complete' WHERE task_id=? AND state='registry_deleted'", (task,))
            db.commit()
        return {'status': 'deleted', 'kb_id': kb_id, 'task_id': task, 'mode': 'offline-test'}
    except Exception as exc:
        return {'status': 'partial', 'kb_id': kb_id, 'task_id': task,
                'error': f'{type(exc).__name__}: {exc}', 'retry': 'repeat the same drop command'}
