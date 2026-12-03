"""Explicit, single-administrator synthetic cleanup ledger. No real backend."""
import hashlib
import json
import sqlite3

from agentic_rag.domain.contracts import AssetRef
from agentic_rag.publication.manifest import canonical, digest
from .migrations import RegistrySchemaError

_OBJECTS = (
    """CREATE TABLE synthetic_cleanup_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE synthetic_cleanup_plans (task_id TEXT PRIMARY KEY, kb_key TEXT NOT NULL, snapshot_sha256 TEXT NOT NULL, plan_json TEXT NOT NULL CHECK(json_valid(plan_json)), plan_sha256 TEXT NOT NULL CHECK(length(plan_sha256)=64), state TEXT NOT NULL CHECK(state IN ('planned','registry_deleted','complete')))""",
    """CREATE TRIGGER synthetic_cleanup_plan_delete BEFORE DELETE ON synthetic_cleanup_plans BEGIN SELECT RAISE(ABORT,'cleanup plan is retained'); END""",
    """CREATE TRIGGER synthetic_cleanup_plan_pin BEFORE UPDATE OF task_id,kb_key,snapshot_sha256,plan_json,plan_sha256 ON synthetic_cleanup_plans BEGIN SELECT RAISE(ABORT,'cleanup identity is immutable'); END""",
    """CREATE TRIGGER synthetic_cleanup_stamp_insert BEFORE INSERT ON synthetic_cleanup_schema WHEN EXISTS (SELECT 1 FROM synthetic_cleanup_schema) BEGIN SELECT RAISE(ABORT,'cleanup stamp exists'); END""",
    """CREATE TRIGGER synthetic_cleanup_stamp_update BEFORE UPDATE ON synthetic_cleanup_schema BEGIN SELECT RAISE(ABORT,'cleanup stamp is immutable'); END""",
    """CREATE TRIGGER synthetic_cleanup_stamp_delete BEFORE DELETE ON synthetic_cleanup_schema BEGIN SELECT RAISE(ABORT,'cleanup stamp is immutable'); END""",
)
CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'synthetic_cleanup_*' OR (type IN ('trigger','index') AND sql IS NOT NULL AND tbl_name IN ('synthetic_cleanup_schema','synthetic_cleanup_plans'))"))


def ensure(db):
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('Cleanup ledger requires guarded transaction')
    if not db.execute("SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test'").fetchone():
        raise RegistrySchemaError('Cleanup ledger requires offline binding')
    if not _definitions(db):
        for sql in _OBJECTS:
            db.execute(sql)
        db.execute('INSERT INTO synthetic_cleanup_schema VALUES(1,?)', (CHECKSUM,))
    if _definitions(db) != _EXPECTED or [tuple(r) for r in db.execute('SELECT revision,checksum FROM synthetic_cleanup_schema')] != [(1, CHECKSUM)]:
        raise RegistrySchemaError('Unknown cleanup ledger schema or checksum')



def _verify_supervised_receipt(db, kb_id, inventory, credential, *, planned):
    """Check retained admission evidence under the bound synthetic lock."""
    import hmac
    from pathlib import Path
    from . import maintenance_admission, instance_lock, offline_drop_gate, pending_preparation_schema
    from .offline_disposal_rehearsal import _preflight_b_drop
    from agentic_rag.assets import AssetStore
    env = db.execute('SELECT mode,store_root FROM publication_environment WHERE singleton=1').fetchone()
    if env is None or env['mode'] != 'offline-test':
        raise RegistrySchemaError('Bound synthetic receipt required')
    root = Path(env['store_root'])
    if not (root / instance_lock.BINDING).is_file():
        raise RegistrySchemaError('Bound instance required')
    instance_lock.require(root)
    binding = instance_lock._binding(root)
    actual_db = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    if not actual_db or Path(actual_db).resolve() != (root / 'registry.sqlite3').resolve():
        raise RegistrySchemaError('Receipt Registry identity differs')
    snapshot = inventory['snapshot']
    frozen = snapshot.get('registry_primary_keys', {})
    gates = frozen.get('b3_admission_gate', [])
    if (snapshot.get('supervised_instance_id') != binding['id'] or len(gates) != 1
            or frozen.get('b3_admission_leases')):
        raise RegistrySchemaError('Frozen supervised identity differs')
    gate = gates[0]
    if (set(gate) != {'kb_id','epoch','closed','owner_sha256'} or gate['kb_id'] != kb_id
            or gate['closed'] != 1 or type(gate['epoch']) is not int or gate['epoch'] < 1
            or not isinstance(gate['owner_sha256'], str)):
        raise RegistrySchemaError('Frozen supervised gate differs')
    owner = maintenance_admission._supervised_digest(binding, kb_id, gate['epoch'], credential)
    if not hmac.compare_digest(gate['owner_sha256'], hashlib.sha256(owner.encode()).hexdigest()):
        raise RegistrySchemaError('Receipt credential or owner differs')
    maintenance_admission.verify(db)
    offline_drop_gate.verify(db)
    if not pending_preparation_schema.preparation_enabled(db):
        raise RegistrySchemaError('Prepared publication schema required')
    if db.execute('PRAGMA foreign_keys').fetchone()[0] != 1 or db.execute('PRAGMA foreign_key_check').fetchone():
        raise RegistrySchemaError('Receipt foreign keys differ')
    if planned:
        from .drop_inventory import _check_bound_admission
        _check_bound_admission(db, kb_id, credential)
    else:
        if db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone():
            raise RegistrySchemaError('Deleted KB unexpectedly exists')
        if db.execute('SELECT 1 FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone():
            raise RegistrySchemaError('Deleted admission gate remains')
        from .drop_inventory import scoped_registry_keys
        remaining, _, session_receipts = scoped_registry_keys(db, kb_id)
        if remaining or session_receipts:
            raise RegistrySchemaError('Deleted KB still has scoped Registry rows')
        if db.execute('SELECT 1 FROM b3_admission_leases LIMIT 1').fetchone():
            raise RegistrySchemaError('Outstanding admission lease blocks recovery')
        if db.execute("SELECT 1 FROM query_sessions WHERE state='active' LIMIT 1").fetchone():
            raise RegistrySchemaError('Active sessions block recovery')
        if db.execute("SELECT 1 FROM change_sets WHERE state NOT IN ('committed','conflict','cancelled','expired') LIMIT 1").fetchone():
            raise RegistrySchemaError('Unsettled changes block recovery')
        if db.execute("SELECT 1 FROM pending_publications WHERE stage NOT IN ('activated','conflict') LIMIT 1").fetchone():
            raise RegistrySchemaError('Incomplete publication blocks recovery')
        if db.execute('SELECT 1 FROM production_workflows LIMIT 1').fetchone():
            raise RegistrySchemaError('Legacy workflow blocks recovery')
        _preflight_b_drop(db, kb_id, AssetStore(root))
    return gate


def get(db, kb_id, task_id=None, *, _owner_credential=None):
    if not _definitions(db):
        return None
    ensure(db)
    if task_id is None:
        rows = db.execute("SELECT * FROM synthetic_cleanup_plans WHERE kb_key=? AND state!='complete'", (kb_id,)).fetchall()
        if len(rows) > 1:
            raise RegistrySchemaError('Multiple pending cleanup tasks')
        row = rows[0] if rows else None
    else:
        row = db.execute('SELECT * FROM synthetic_cleanup_plans WHERE task_id=? AND kb_key=?', (task_id,kb_id)).fetchone()
    if row is None:
        return None
    if digest(row['plan_json'].encode('utf-8')) != row['plan_sha256']:
        raise RegistrySchemaError('Cleanup plan checksum differs')
    plan = json.loads(row['plan_json'])
    if (plan.get('kb_id') != kb_id or plan.get('task_id') != row['task_id']
            or plan.get('snapshot_sha256') != row['snapshot_sha256']):
        raise RegistrySchemaError('Cleanup plan identity differs')
    from .drop_inventory import load as load_inventory, scoped_registry_keys
    inventory = load_inventory(db, kb_id, row['task_id'])
    if inventory is None or inventory['snapshot_sha256'] != row['snapshot_sha256']:
        raise RegistrySchemaError('Cleanup inventory identity differs')
    frozen = inventory['snapshot'].get('registry_primary_keys')
    if not isinstance(frozen, dict):
        raise RegistrySchemaError('Cleanup inventory has no registry evidence')
    admission_names = ('b3_admission_gate', 'b3_admission_leases')
    if any(name in frozen for name in admission_names):
        _verify_supervised_receipt(db, kb_id, inventory, _owner_credential, planned=row['state'] == 'planned')
    if row['state'] == 'planned':
        from . import maintenance_admission
        installed = bool(maintenance_admission._definitions(db))
        frozen_admission = any(name in frozen for name in admission_names)
        if installed != frozen_admission:
            raise RegistrySchemaError('Cleanup admission schema or gate changed')
        if frozen_admission:
            current, _, _ = scoped_registry_keys(db, kb_id)
            def sorted_rows(rows):
                return sorted(canonical(item) for item in rows)
            if any(sorted_rows(current.get(name, [])) != sorted_rows(frozen.get(name, []))
                   for name in admission_names):
                raise RegistrySchemaError('Cleanup admission owner or epoch changed')
    return {'task_id': row['task_id'], 'state': row['state'], 'snapshot_sha256': row['snapshot_sha256'], 'plan': plan}


def verified_compact_source_files(db, store, kb_id, observed_files):
    """Validate mixed Compact copies for inventory; never authorize deletion alone."""
    import os
    from pathlib import Path, PurePosixPath
    from .source_roots import bound_root
    from .version_roots import enabled

    if not enabled(db):
        raise ValueError('Version root provenance is unavailable')
    rows = db.execute("SELECT change_set_id,request_json,request_sha256 FROM change_sets WHERE kb_id=? AND state='committed'", (kb_id,)).fetchall()
    matches = []
    for row in rows:
        raw = row['request_json'].encode('utf-8')
        try:
            request = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError('Invalid committed request') from exc
        if not isinstance(request, dict) or digest(raw) != row['request_sha256'] or canonical(request) != raw:
            raise ValueError('Committed request checksum differs')
        if isinstance(request.get('compact_source'), dict):
            matches.append((row['change_set_id'], request))
    if len(matches) != 1:
        raise ValueError('Exactly one mixed Compact request is required')
    change_set, request = matches[0]
    scope = request['compact_source']
    if (set(scope) != {'kb_id','publication_id','revision','manifest_sha256'}
            or not isinstance(scope['kb_id'], str) or scope['kb_id'] == kb_id):
        raise ValueError('Invalid mixed Compact source scope')
    if not db.execute("SELECT 1 FROM pending_publications WHERE kb_id=? AND change_set_id=? AND stage='activated'", (kb_id, change_set)).fetchone():
        raise ValueError('Compact activation receipt is unavailable')
    root_id = request.get('source_root_id')
    root = bound_root(db, kb_id, root_id)
    expected_root = store._safe(store.root / store._kb(kb_id) / 'compact_source')
    if os.path.normcase(str(root.resolve(strict=True))) != os.path.normcase(str(expected_root.resolve(strict=True))):
        raise ValueError('Compact root is not target owned')
    for other in db.execute('SELECT root_path FROM b1_source_roots WHERE kb_id!=?', (kb_id,)):
        other_root = Path(other['root_path'])
        if root.is_relative_to(other_root) or other_root.is_relative_to(root):
            raise ValueError('Another KB root overlaps Compact root')
    prefix = expected_root.relative_to(store.root).as_posix() + '/'
    expected = {}
    locator_keys = set()
    items = request.get('items')
    if not isinstance(items, list) or not items:
        raise ValueError('Compact request items missing')
    for item in items:
        if not isinstance(item, dict) or item.get('action') != 'insert':
            raise ValueError('Invalid Compact item')
        name = item.get('name')
        if not isinstance(name, str) or not name or '\\' in name:
            raise ValueError('Invalid Compact locator')
        locator = PurePosixPath(name)
        if locator.is_absolute() or any(part in ('', '.', '..') for part in locator.parts) or locator.as_posix() != name:
            raise ValueError('Unsafe Compact locator')
        sha = item.get('source_sha256')
        document = item.get('document_id')
        if not isinstance(sha, str) or len(sha) != 64 or not isinstance(document, str):
            raise ValueError('Invalid Compact item identity')
        if not db.execute('SELECT 1 FROM documents d JOIN document_versions v ON v.kb_id=d.kb_id AND v.document_id=d.document_id WHERE d.kb_id=? AND d.document_id=? AND d.source_locator=? AND v.source_sha256=?', (kb_id, document, name, sha)).fetchone():
            raise ValueError('Compact document identity differs')
        relative = prefix + name
        if relative.casefold() in locator_keys:
            raise ValueError('Ambiguous Compact locator')
        locator_keys.add(relative.casefold())
        expected[relative] = sha
    actual = {row['storage_ref']:row for row in observed_files if row['storage_ref'].startswith(prefix)}
    if set(actual) != set(expected) or any(actual[path]['sha256'] != sha for path, sha in expected.items()):
        raise ValueError('Compact files differ from pinned request')
    return sorted(expected)


def build_plan(store, kb_id, task_id, snapshot, snapshot_sha, preview, *, compact_files=()):
    if snapshot.get('kb_id') != kb_id or snapshot.get('task_id') != task_id:
        raise ValueError('Inventory identity differs')
    for key in ('head', 'registered_assets', 'generations', 'observed_files', 'orphan_indices', 'malformed_index_records'):
        fresh = preview['assets'] if key == 'registered_assets' else preview[key]
        if snapshot.get(key) != fresh:
            raise ValueError('Resource inventory changed: ' + key)
    if preview['unsettled_changesets'] or any(s['state']=='active' for s in preview['sessions']):
        raise ValueError('Active sessions or unsettled workflows block drop')
    if preview['orphan_indices'] or preview['malformed_index_records']:
        raise ValueError('Unknown Fake Index ownership blocks drop')
    if any(not a['verified'] for a in preview['assets']) or any(g['ownership'] != 'matched' for g in preview['generations']):
        raise ValueError('Unverified asset or Fake Index blocks drop')
    if not preview['generations']:
        raise ValueError('Published synthetic KB required')
    allowed = set()
    for row in preview['assets']:
        ref = AssetRef(kb_id=kb_id, asset_id=row['asset_id'], sha256=row['sha256'], storage_ref=row['storage_ref'])
        _, kind, _ = store._resolve(kb_id, ref)
        allowed.add(ref.storage_ref)
        if kind != 'source':
            allowed.add(store._claim_path(ref).relative_to(store.root).as_posix())
    allowed.update(compact_files)
    prefix = store._kb(kb_id) + '/'
    for f in preview['observed_files']:
        path = f['storage_ref']
        if not path.startswith(prefix) or (path not in allowed and not path.startswith(prefix + 'work/')):
            raise ValueError('Unknown file ownership blocks drop')
    found = {f['storage_ref'] for f in preview['observed_files']}
    if not allowed <= found:
        raise ValueError('Expected asset or identity claim missing')
    import os
    root = store._safe(store.root / store._kb(kb_id))
    directories = []
    actual = set()
    def fail_walk(exc):
        raise ValueError('Cannot inventory cleanup directories') from exc
    for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail_walk):
        path = store._safe(__import__('pathlib').Path(directory))
        directories.append(path.relative_to(store.root).as_posix())
        for name in dirs:
            child = store._safe(path / name)
            if not child.is_dir():
                raise ValueError('Invalid cleanup directory')
        for name in files:
            child = store._safe(path / name)
            actual.add(child.relative_to(store.root).as_posix())
    if actual != found:
        raise ValueError('Asset directory changed during cleanup planning')
    return {'kb_id': kb_id, 'task_id': task_id, 'snapshot_sha256': snapshot_sha,
            'files': preview['observed_files'], 'generations': preview['generations'],
            'directories': sorted(directories, key=lambda x: (-x.count('/'), x))}



def save(db, kb_id, task_id, snapshot_sha, plan, *, _owner_credential=None):
    ensure(db)
    from .drop_inventory import load as load_inventory
    inventory = load_inventory(db, kb_id, task_id)
    if (inventory is None or inventory['snapshot_sha256'] != snapshot_sha
            or plan.get('kb_id') != kb_id or plan.get('task_id') != task_id
            or plan.get('snapshot_sha256') != snapshot_sha):
        raise RegistrySchemaError('Cleanup inventory identity differs')
    frozen = inventory['snapshot'].get('registry_primary_keys')
    if not isinstance(frozen, dict):
        raise RegistrySchemaError('Cleanup inventory has no registry evidence')
    if any(name in frozen for name in ('b3_admission_gate', 'b3_admission_leases')):
        from .drop_inventory import _check_bound_admission
        _check_bound_admission(db, kb_id, _owner_credential)
    old = get(db, kb_id, task_id, _owner_credential=_owner_credential)
    if old is not None:
        if old['snapshot_sha256'] != snapshot_sha or old['plan'] != plan:
            raise ValueError('Cleanup plan already differs')
        return old
    if get(db, kb_id, _owner_credential=_owner_credential) is not None:
        raise ValueError('Another cleanup is incomplete')
    encoded = canonical(plan).decode('utf-8')
    db.execute('INSERT INTO synthetic_cleanup_plans VALUES(?,?,?,?,?,?)',
               (task_id,kb_id,snapshot_sha,encoded,digest(encoded.encode('utf-8')),'planned'))
    return get(db,kb_id,task_id, _owner_credential=_owner_credential)



def _preflight_supervised_resources(store, io, kb_id, plan):
    """Validate all remaining target resources before deleting any of them."""
    import os
    import stat
    from pathlib import Path
    root = store._safe(store.root / store._kb(kb_id))
    expected_files = {item['storage_ref']:item for item in plan['files']}
    if len(expected_files) != len(plan['files']):
        raise ValueError('Duplicate cleanup file')
    for item in plan['files']:
        path = store._safe(store.root / item['storage_ref'])
        if not path.is_relative_to(root) or path == root:
            raise ValueError('Cleanup path is outside target KB')
        if path.exists():
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or info.st_dev != item['device'] or info.st_ino != item['inode']
                    or info.st_size != item['bytes']
                    or digest(store._read_file(path, limit=store.max_asset_bytes)) != item['sha256']):
                raise ValueError('Cleanup file identity changed')
    for relative in plan['directories']:
        path = store._safe(store.root / relative)
        if not path.is_relative_to(root):
            raise ValueError('Cleanup directory is outside target KB')
        if path.exists() and not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError('Invalid cleanup directory')
    if root.exists():
        def fail_walk(exc):
            raise ValueError('Cannot inspect cleanup directory') from exc
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail_walk):
            parent = store._safe(Path(directory))
            for name in dirs:
                child = store._safe(parent / name)
                if not stat.S_ISDIR(child.lstat().st_mode):
                    raise ValueError('Invalid cleanup directory')
            for name in files:
                path = store._safe(parent / name)
                rel = path.relative_to(store.root).as_posix()
                item = expected_files.get(rel)
                if item is None:
                    raise ValueError('Unknown cleanup file')
                info = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or info.st_dev != item['device'] or info.st_ino != item['inode']
                        or info.st_size != item['bytes']
                        or digest(store._read_file(path, limit=store.max_asset_bytes)) != item['sha256']):
                    raise ValueError('Cleanup file identity changed')
    expected_indices = {item['physical_index_name']:item for item in plan['generations']}
    if len(expected_indices) != len(plan['generations']):
        raise ValueError('Duplicate cleanup index')
    with io._connect() as db:
        for row in db.execute('SELECT name,target,uuid,sealed FROM fake_indices'):
            try:
                target = json.loads(row[1])
            except (TypeError, ValueError):
                raise ValueError('Malformed Fake Index identity') from None
            if not isinstance(target, dict) or not isinstance(target.get('kb_id'), str):
                raise ValueError('Malformed Fake Index identity')
            item = expected_indices.get(row[0])
            if item is not None:
                if (target != item['target_identity'] or row[2] != item['index_uuid'] or row[3] != 1):
                    raise ValueError('Unknown or changed Fake Index identity')
            elif target['kb_id'] == kb_id:
                raise ValueError('Unknown or changed Fake Index identity')


def cleanup_resources(w, kb_id, task_id, plan, *, _fault=None, _owner_credential=None):
    """Remove only inventoried identities; retry missing items after committed Registry delete."""
    from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
    from agentic_rag.offline_cli import PersistentFakeIndex
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    if (type(w) is not PendingPublicationWorkflow or type(w.backend) is not OfflineGenerationVerifier
            or type(w.backend.io) is not PersistentFakeIndex or w.pub._mode != 'offline-test'
            or w.backend.store is not w.pub.store or w.backend.io.root != w.pub.store.root
            or w.pub.registry.path.parent != w.pub.store.root):
        raise ValueError('Exact synthetic Registry and Fake Index workflow required')
    w.prep.pending._check_offline_paths()
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            receipt = get(db, kb_id, task_id, _owner_credential=_owner_credential)
            if (receipt is None or receipt['state'] != 'registry_deleted'
                    or receipt['plan'] != plan
                    or db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()):
                raise ValueError('Committed matching cleanup receipt required')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('Foreign key check failed before cleanup')
            from .drop_inventory import load as load_inventory
            inventory = load_inventory(db, kb_id, task_id)
            supervised = 'b3_admission_gate' in inventory['snapshot']['registry_primary_keys']
        finally:
            db.rollback()
    store, io = w.pub.store, w.backend.io
    if supervised:
        _preflight_supervised_resources(store, io, kb_id, plan)
    for item in plan['generations']:
        with io._connect() as db:
            row = db.execute('SELECT target,uuid,sealed FROM fake_indices WHERE name=?', (item['physical_index_name'],)).fetchone()
            if row is None:
                continue
            if json.loads(row[0]) != item['target_identity'] or row[1] != item['index_uuid'] or row[2] != 1:
                raise ValueError('Fake Index identity changed during cleanup')
            deleted = db.execute('DELETE FROM fake_indices WHERE name=? AND target=? AND uuid=? AND sealed=1',
                                 (item['physical_index_name'],row[0],row[1]))
            if deleted.rowcount != 1:
                raise ValueError('Fake Index changed during cleanup')
        if _fault:
            _fault('after_index_delete')
    root = store._safe(store.root / store._kb(kb_id))
    for item in plan['files']:
        relative = item['storage_ref']
        path = store._safe(store.root / relative)
        if not path.is_relative_to(root) or path == root:
            raise ValueError('Cleanup path is outside target KB')
        if not path.exists():
            continue
        info = path.lstat()
        if (info.st_nlink != 1 or info.st_dev != item['device'] or info.st_ino != item['inode'] or info.st_size != item['bytes']):
            raise ValueError('Asset file identity changed during cleanup')
        if digest(store._read_file(path, limit=store.max_asset_bytes)) != item['sha256']:
            raise ValueError('Asset file hash changed during cleanup')
        path.unlink()
        if _fault:
            _fault('after_file_delete')
    for relative in plan['directories']:
        path = store._safe(store.root / relative)
        if not path.is_relative_to(root):
            raise ValueError('Cleanup directory is outside target KB')
        if path.exists():
            path.rmdir()  # Only inventoried empty directories; never recursive.
