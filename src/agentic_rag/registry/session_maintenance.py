"""Opt-in, isolated single-owner maintenance admission; not a disposal gate."""
import hashlib
from pathlib import Path
from uuid import uuid4
from agentic_rag.config import checked_local_path
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.storage_paths import PROJECT_ROOT

_OBJECTS = (
    "CREATE TABLE b3_maintenance_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)",
    "CREATE TABLE b3_maintenance (kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(kb_id), state TEXT NOT NULL CHECK(state IN ('draining','ready')), owner_id TEXT NOT NULL)",
    "CREATE TRIGGER b3_maintenance_insert BEFORE INSERT ON b3_maintenance WHEN b3_maintenance_writer(NEW.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded maintenance required'); END",
    "CREATE TRIGGER b3_maintenance_delete BEFORE DELETE ON b3_maintenance WHEN b3_maintenance_writer(OLD.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded maintenance required'); END",
    "CREATE TRIGGER b3_maintenance_update BEFORE UPDATE ON b3_maintenance WHEN NEW.kb_id!=OLD.kb_id OR b3_maintenance_writer(OLD.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded maintenance required'); END",
    "CREATE TRIGGER b3_maintenance_stamp_update BEFORE UPDATE ON b3_maintenance_schema BEGIN SELECT RAISE(ABORT,'maintenance stamp is immutable'); END",
    "CREATE TRIGGER b3_maintenance_stamp_delete BEFORE DELETE ON b3_maintenance_schema BEGIN SELECT RAISE(ABORT,'maintenance stamp is immutable'); END",
    "CREATE TRIGGER b3_maintenance_stamp_insert BEFORE INSERT ON b3_maintenance_schema WHEN EXISTS(SELECT 1 FROM b3_maintenance_schema) BEGIN SELECT RAISE(ABORT,'maintenance stamp exists'); END",
)
_PROCESS_OWNER = uuid4().hex
_CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'b3_maintenance*' OR (type='trigger' AND tbl_name IN ('b3_maintenance','b3_maintenance_schema'))"))


def verify(db):
    if _definitions(db) != _EXPECTED:
        raise RegistrySchemaError('Unknown maintenance definitions')
    if [tuple(r) for r in db.execute('SELECT revision,checksum FROM b3_maintenance_schema')] != [(1, _CHECKSUM)]:
        raise RegistrySchemaError('Unknown maintenance checksum')


def install(db, service):
    if not db.in_transaction or not db.execute('PRAGMA foreign_keys').fetchone()[0]:
        raise RegistrySchemaError('Maintenance requires a guarded transaction')
    if service._publication._mode != 'offline-test':
        raise RegistrySchemaError('Maintenance is available only in isolated offline tests')
    checked_local_path(PROJECT_ROOT / 'codex', service.registry.path)
    checked_local_path(PROJECT_ROOT / 'codex', service.store.root)
    main = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    if not main or Path(main).resolve() != service.registry.path.resolve():
        raise RegistrySchemaError('Maintenance Registry differs')
    if not _definitions(db):
        for statement in _OBJECTS:
            db.execute(statement)
        db.execute('INSERT INTO b3_maintenance_schema VALUES(1,?)', (_CHECKSUM,))
    verify(db)


def require_open(db, kb_id):
    if not _definitions(db):
        return
    verify(db)
    if db.execute('SELECT 1 FROM b3_maintenance WHERE kb_id=?', (kb_id,)).fetchone():
        raise RegistrySchemaError('KB admission is closed for maintenance')


def set_closed(db, kb_id, closed, *, ready=False):
    verify(db)
    if not db.in_transaction:
        raise RegistrySchemaError('Maintenance change requires a transaction')
    existing = db.execute('SELECT owner_id FROM b3_maintenance WHERE kb_id=?', (kb_id,)).fetchone()
    if existing is not None and existing[0] != _PROCESS_OWNER:
        raise RegistrySchemaError('Maintenance is owned by another process; recovery is required')
    db.create_function('b3_maintenance_writer', 1, lambda k: int(db.in_transaction and k == kb_id))
    try:
        if closed:
            db.execute("INSERT INTO b3_maintenance(kb_id,state,owner_id) VALUES(?,?,?) ON CONFLICT(kb_id) DO UPDATE SET state=excluded.state,owner_id=excluded.owner_id", (kb_id, 'ready' if ready else 'draining', _PROCESS_OWNER))
            db.execute("UPDATE query_sessions SET state='revoked',revision=revision+1 WHERE kb_id=? AND state='active'", (kb_id,))
        else:
            db.execute('DELETE FROM b3_maintenance WHERE kb_id=?', (kb_id,))
    finally:
        db.create_function('b3_maintenance_writer', 1, lambda k: 0)

def require_not_draining(db, kb_id):
    if not _definitions(db):
        return
    verify(db)
    row = db.execute('SELECT state,owner_id FROM b3_maintenance WHERE kb_id=?', (kb_id,)).fetchone()
    if row is not None and (row['state'] != 'ready' or row['owner_id'] != _PROCESS_OWNER):
        raise RegistrySchemaError('KB maintenance operations are still draining')
