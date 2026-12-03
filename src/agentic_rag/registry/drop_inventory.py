"""Offline diagnostic inventory ledger; never authorizes or performs deletion."""
import hashlib
import json
import time

from .migrations import RegistrySchemaError
from .offline_drop_gate import verify as verify_gate
from agentic_rag.publication.manifest import canonical, digest

_OBJECTS = (
    """CREATE TABLE synthetic_inventory_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE synthetic_inventory_snapshots (task_id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, snapshot_json TEXT NOT NULL CHECK(json_valid(snapshot_json)), snapshot_sha256 TEXT NOT NULL CHECK(length(snapshot_sha256)=64), created_at_us INTEGER NOT NULL CHECK(created_at_us>=0))""",
    """CREATE TRIGGER synthetic_inventory_update BEFORE UPDATE ON synthetic_inventory_snapshots BEGIN SELECT RAISE(ABORT,'inventory is immutable'); END""",
    """CREATE TRIGGER synthetic_inventory_delete BEFORE DELETE ON synthetic_inventory_snapshots BEGIN SELECT RAISE(ABORT,'inventory is immutable'); END""",
    """CREATE TRIGGER synthetic_inventory_stamp_insert BEFORE INSERT ON synthetic_inventory_schema WHEN EXISTS (SELECT 1 FROM synthetic_inventory_schema) BEGIN SELECT RAISE(ABORT,'inventory stamp exists'); END""",
    """CREATE TRIGGER synthetic_inventory_stamp_update BEFORE UPDATE ON synthetic_inventory_schema BEGIN SELECT RAISE(ABORT,'inventory stamp is immutable'); END""",
    """CREATE TRIGGER synthetic_inventory_stamp_delete BEFORE DELETE ON synthetic_inventory_schema BEGIN SELECT RAISE(ABORT,'inventory stamp is immutable'); END""",
)
CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'synthetic_inventory_*' OR (type IN ('trigger','index') AND sql IS NOT NULL AND tbl_name IN ('synthetic_inventory_schema','synthetic_inventory_snapshots'))"))


def _ensure(db):
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('Inventory requires a guarded write transaction')
    if not db.execute("SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test'").fetchone():
        raise RegistrySchemaError('Inventory requires offline binding')
    verify_gate(db)
    if not _definitions(db):
        for sql in _OBJECTS:
            db.execute(sql)
        db.execute('INSERT INTO synthetic_inventory_schema VALUES(1,?)', (CHECKSUM,))
    if _definitions(db) != _EXPECTED:
        raise RegistrySchemaError('Unknown synthetic inventory definitions')
    if [tuple(r) for r in db.execute('SELECT revision,checksum FROM synthetic_inventory_schema')] != [(1, CHECKSUM)]:
        raise RegistrySchemaError('Unknown synthetic inventory revision or checksum')


def scoped_registry_keys(db, kb_id):
    """Read scoped primary keys and indirect Session receipts in the caller transaction."""
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    from . import maintenance_admission
    if maintenance_admission._definitions(db):
        maintenance_admission.verify(db)
    objects = {}
    counts = {}
    for table in sorted(tables):
        if table.startswith('sqlite_') or table in ('synthetic_inventory_schema','synthetic_inventory_snapshots'):
            continue
        if not table.replace('_','').isalnum() or not table.isascii():
            raise ValueError('Unexpected Registry table name')
        cols = db.execute(f'PRAGMA table_info("{table}")').fetchall()
        if not any(c['name']=='kb_id' for c in cols):
            continue
        pk = [c['name'] for c in sorted((c for c in cols if c['pk']), key=lambda c:c['pk'])]
        if not pk or any(not name.replace('_','').isalnum() or not name.isascii() for name in pk):
            raise ValueError('Cannot inventory table primary key')
        column_sql = ','.join('"'+name+'"' for name in pk)
        rows = db.execute(f'SELECT {column_sql} FROM "{table}" WHERE kb_id=? LIMIT 10001', (kb_id,)).fetchall()
        if len(rows)>10000:
            raise ValueError('Inventory limit exceeded')
        if rows:
            counts[table] = len(rows)
            objects[table] = [dict(r) for r in rows]
            if table in ('b3_admission_gate', 'b3_admission_leases'):
                fields = ('kb_id,epoch,owner_id,closed' if table == 'b3_admission_gate'
                          else 'kb_id,lease_id,owner_id,epoch,kind')
                evidence = db.execute(f'SELECT {fields} FROM "{table}" WHERE kb_id=? LIMIT 10001', (kb_id,)).fetchall()
                if len(evidence) != len(rows):
                    raise ValueError('Admission inventory changed')
                objects[table] = []
                for row in evidence:
                    item = dict(row)
                    item['owner_sha256'] = hashlib.sha256(item.pop('owner_id').encode('utf-8')).hexdigest()
                    objects[table].append(item)
    receipts = [r[0] for r in db.execute('SELECT o.operation_id FROM session_operations o JOIN query_sessions s ON s.session_id=o.session_id WHERE s.kb_id=? ORDER BY o.operation_id LIMIT 10001', (kb_id,))]
    return objects, counts, receipts


def load(db, kb_id, task_id):
    """Read a stored snapshot without consulting live KB rows or resources."""
    existing = _definitions(db)
    if not existing:
        return None
    _ensure(db)
    prior = db.execute('SELECT snapshot_json,snapshot_sha256,created_at_us FROM synthetic_inventory_snapshots WHERE task_id=? AND kb_id=?', (task_id, kb_id)).fetchone()
    if prior is None:
        return None
    if digest(prior[0].encode('utf-8')) != prior[1]:
        raise RegistrySchemaError('Stored inventory digest differs')
    snapshot = json.loads(prior[0])
    if snapshot.get('kb_id') != kb_id or snapshot.get('task_id') != task_id:
        raise RegistrySchemaError('Stored inventory identity differs')
    return {'task_id': task_id, 'status': 'provisional', 'snapshot_sha256': prior[1],
            'created_at_us': prior[2], 'snapshot': snapshot}


def _check_bound_admission(db, kb_id, credential):
    """Validate supervised admission for provisional inventory only."""
    from . import maintenance_admission
    if maintenance_admission._definitions(db):
        import re
        from pathlib import Path
        from . import instance_lock
        from .offline_disposal_rehearsal import _preflight_b_drop
        from agentic_rag.assets import AssetStore
        maintenance_admission.verify(db)
        env = db.execute('SELECT mode,store_root FROM publication_environment WHERE singleton=1').fetchone()
        if env is None or env['mode'] != 'offline-test':
            raise RegistrySchemaError('Bound offline admission inventory required')
        root = Path(env['store_root'])
        if not (root / instance_lock.BINDING).is_file():
            raise RegistrySchemaError('Bound instance required for admission inventory')
        instance_lock.require(root)
        binding = instance_lock._binding(root)
        actual_db = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
        if not actual_db or Path(actual_db).resolve() != (root / 'registry.sqlite3').resolve():
            raise RegistrySchemaError('Admission Registry identity differs')
        gate = db.execute('SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
        if (gate is None or gate['closed'] != 1 or gate['epoch'] < 1
                or not re.fullmatch(r'[0-9a-f]{64}', gate['owner_id'])):
            raise RegistrySchemaError('Closed supervised admission owner required')
        import hmac
        expected_owner = maintenance_admission._supervised_digest(binding, kb_id, gate['epoch'], credential)
        if not hmac.compare_digest(gate['owner_id'], expected_owner):
            raise RegistrySchemaError('Supervised inventory credential differs')
        if db.execute('SELECT 1 FROM b3_admission_leases LIMIT 1').fetchone():
            raise RegistrySchemaError('Admission leases block inventory')
        if db.execute("SELECT 1 FROM query_sessions WHERE state='active' LIMIT 1").fetchone():
            raise RegistrySchemaError('Active sessions block admission inventory')
        if db.execute("SELECT 1 FROM change_sets WHERE state NOT IN ('committed','conflict','cancelled','expired') LIMIT 1").fetchone():
            raise RegistrySchemaError('Unsettled changes block admission inventory')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_publications'").fetchone():
            if db.execute("SELECT 1 FROM pending_publications WHERE stage NOT IN ('activated','conflict') LIMIT 1").fetchone():
                raise RegistrySchemaError('Incomplete publication blocks admission inventory')
        if db.execute('SELECT 1 FROM production_workflows LIMIT 1').fetchone():
            raise RegistrySchemaError('Legacy workflow blocks admission inventory')
        _preflight_b_drop(db, kb_id, AssetStore(root))


def save(db, kb_id, task_id, preview, *, _owner_credential=None):
    """Store a provisional evidence snapshot; does not permit cleanup."""
    _ensure(db)
    gate = db.execute('SELECT task_id FROM offline_drop_gates WHERE kb_id=?', (kb_id,)).fetchone()
    if gate is None or gate[0] != task_id:
        raise ValueError('Exact existing offline drop task is required')
    _check_bound_admission(db, kb_id, _owner_credential)
    prior = load(db, kb_id, task_id)
    if prior is not None:
        return prior
    active = db.execute("SELECT count(*) FROM query_sessions WHERE kb_id=? AND state='active'", (kb_id,)).fetchone()[0]
    pending = db.execute("SELECT count(*) FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired')", (kb_id,)).fetchone()[0]
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    incomplete = (db.execute("SELECT count(*) FROM pending_publications WHERE kb_id=? AND stage NOT IN ('activated','conflict')", (kb_id,)).fetchone()[0] if 'pending_publications' in tables else 0)
    legacy = db.execute('SELECT count(*) FROM production_workflows WHERE kb_id=?', (kb_id,)).fetchone()[0]
    if active or pending or incomplete or legacy:
        raise ValueError('Active sessions or unsettled workflows block inventory')
    head = db.execute('SELECT active_publication_id,revision FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
    if head is None or dict(head) != preview['head']:
        raise ValueError('KB HEAD changed during inventory')
    objects, counts, receipts = scoped_registry_keys(db, kb_id)
    if len(receipts)>10000 or len(receipts)!=preview['session_operation_count'] or counts!=preview['registry_record_counts']:
        raise ValueError('Registry changed during inventory')
    snapshot = {'revision': 1, 'kb_id': kb_id, 'task_id': task_id, 'head': preview['head'],
                'registry_primary_keys': objects, 'session_operation_ids': receipts,
                'registered_assets': preview['assets'], 'generations': preview['generations'],
                'observed_files': preview['observed_files'], 'orphan_indices': preview['orphan_indices'],
                'malformed_index_records': preview['malformed_index_records'],
                'observed_preview_blockers': preview['blockers'],
                'blockers': ['inflight_operations_not_verified', 'all_files_not_inventoried',
                             'cross_kb_references_not_verified', 'index_orphans_not_inventoried',
                             'cross_store_snapshot_not_atomic', 'cleanup_not_started'],
                'status': 'provisional_not_a_deletion_plan'}
    if 'b3_admission_gate' in objects:
        from pathlib import Path
        from . import instance_lock
        root = Path(db.execute('SELECT store_root FROM publication_environment WHERE singleton=1').fetchone()[0])
        snapshot['supervised_instance_id'] = instance_lock._binding(root)['id']
    payload = canonical(snapshot).decode('utf-8')
    checksum, created = digest(payload.encode('utf-8')), time.time_ns() // 1000
    db.execute('INSERT INTO synthetic_inventory_snapshots VALUES(?,?,?,?,?)', (task_id, kb_id, payload, checksum, created))
    return {'task_id': task_id, 'status': 'provisional', 'snapshot_sha256': checksum,
            'created_at_us': created, 'snapshot': snapshot}
