"""Versioned, append-only admission closure for synthetic offline Registries."""
import hashlib
import time
from uuid import uuid4

from .migrations import RegistrySchemaError

_OBJECTS = (
    """CREATE TABLE offline_drop_gate_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE offline_drop_gates (kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(kb_id), task_id TEXT NOT NULL UNIQUE, created_at_us INTEGER NOT NULL CHECK(created_at_us>=0))""",
    """CREATE TRIGGER offline_drop_gate_insert BEFORE INSERT ON offline_drop_gates WHEN NOT EXISTS (SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test') BEGIN SELECT RAISE(ABORT,'offline drop gate requires offline binding'); END""",
    """CREATE TRIGGER offline_drop_gate_update BEFORE UPDATE ON offline_drop_gates BEGIN SELECT RAISE(ABORT,'offline drop gate is immutable'); END""",
    """CREATE TRIGGER offline_drop_gate_delete BEFORE DELETE ON offline_drop_gates BEGIN SELECT RAISE(ABORT,'offline drop gate is immutable'); END""",
    """CREATE TRIGGER offline_drop_stamp_insert BEFORE INSERT ON offline_drop_gate_schema WHEN EXISTS (SELECT 1 FROM offline_drop_gate_schema) BEGIN SELECT RAISE(ABORT,'offline drop stamp exists'); END""",
    """CREATE TRIGGER offline_drop_stamp_update BEFORE UPDATE ON offline_drop_gate_schema BEGIN SELECT RAISE(ABORT,'offline drop stamp is immutable'); END""",
    """CREATE TRIGGER offline_drop_stamp_delete BEFORE DELETE ON offline_drop_gate_schema BEGIN SELECT RAISE(ABORT,'offline drop stamp is immutable'); END""",
)
CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'offline_drop_*' OR (type IN ('trigger','index') AND sql IS NOT NULL AND tbl_name IN ('offline_drop_gate_schema','offline_drop_gates'))"))


def verify(db):
    if _definitions(db) != _EXPECTED:
        raise RegistrySchemaError('Unknown offline drop gate definitions')
    if [tuple(row) for row in db.execute('SELECT revision,checksum FROM offline_drop_gate_schema')] != [(1, CHECKSUM)]:
        raise RegistrySchemaError('Unknown offline drop gate revision or checksum')


def install(db):
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('Offline gate installation requires guarded transaction')
    if not db.execute("SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test'").fetchone():
        raise RegistrySchemaError('Offline gate requires offline binding')
    if not _definitions(db):
        for sql in _OBJECTS:
            db.execute(sql)
        db.execute('INSERT INTO offline_drop_gate_schema VALUES(1,?)', (CHECKSUM,))
    verify(db)


def require_open(db, kb_id):
    verify(db)
    if db.execute('SELECT 1 FROM offline_drop_gates WHERE kb_id=?', (kb_id,)).fetchone():
        raise RegistrySchemaError('KB admission is closed for offline disposal')


def close(db, kb_id, *, _b_store=None, _owner_credential=None):
    """Caller owns BEGIN IMMEDIATE; report blockers without deleting anything."""
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('Gate closure requires guarded transaction')
    verify(db)
    from . import maintenance_admission
    if maintenance_admission._definitions(db):
        maintenance_admission.verify(db)
        if _b_store is None or _owner_credential is None:
            raise RegistrySchemaError('Offline Full Drop cannot use partial durable admission')
        from .drop_inventory import _check_bound_admission
        _check_bound_admission(db, kb_id, _owner_credential)
    if _b_store is not None:
        from .offline_disposal_rehearsal import _preflight_b_drop
        _preflight_b_drop(db, kb_id, _b_store)
    else:
        # B2 analysis rows are not yet in the physical Drop ownership plan.
        if db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'b2_link_*' LIMIT 1").fetchone():
            raise RegistrySchemaError('Offline Full Drop is unavailable with B2 analysis until cleanup is integrated')
        # Verify unsupported B3 definitions before creating the irreversible gate.
        from . import version_roots, session_maintenance
        if version_roots._definitions(db):
            version_roots.verify(db)
            raise RegistrySchemaError('Offline Full Drop is unavailable with B3 version roots until cleanup is integrated')
        if session_maintenance._definitions(db):
            session_maintenance.verify(db)
            raise RegistrySchemaError('Offline Full Drop is unavailable with B3 maintenance until cleanup is integrated')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_root_schema'").fetchone():
            from .source_roots import verify as verify_roots
            verify_roots(db)
    if not db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone():
        raise ValueError('KB not found')
    row = db.execute('SELECT task_id,created_at_us FROM offline_drop_gates WHERE kb_id=?', (kb_id,)).fetchone()
    if row is None:
        task_id, created = 'drop-' + uuid4().hex, time.time_ns() // 1000
        db.execute('INSERT INTO offline_drop_gates VALUES(?,?,?)', (kb_id, task_id, created))
    else:
        task_id, created = row
    active = db.execute("SELECT count(*) FROM query_sessions WHERE kb_id=? AND state='active'", (kb_id,)).fetchone()[0]
    unsettled = db.execute("SELECT count(*) FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired')", (kb_id,)).fetchone()[0]
    has_publications = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_publications'").fetchone()
    incomplete = (db.execute("SELECT count(*) FROM pending_publications WHERE kb_id=? AND stage NOT IN ('activated','conflict')", (kb_id,)).fetchone()[0] if has_publications else 0)
    legacy = db.execute('SELECT count(*) FROM production_workflows WHERE kb_id=?', (kb_id,)).fetchone()[0]
    return {'mode': 'offline-test', 'kb_id': kb_id, 'task_id': task_id, 'created_at_us': created,
            'admission': 'closed', 'active_sessions': active, 'unsettled_changesets': unsettled,
            'incomplete_publications': incomplete, 'legacy_workflows': legacy,
            'blockers': (['active_sessions'] if active else []) + (['unsettled_changesets'] if unsettled else []) + (['incomplete_publications'] if incomplete else []) + (['legacy_workflows'] if legacy else []) + ['cleanup_not_started', 'inflight_operations_not_verified']}
