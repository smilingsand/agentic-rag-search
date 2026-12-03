"""Versioned per-KB production disposal admission and durable journal."""
import hashlib
from uuid import uuid4
from .migrations import RegistrySchemaError

_OBJECTS = (
    """CREATE TABLE r2a8_drop_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE r2a8_drop_tasks (task_id TEXT PRIMARY KEY, kb_key TEXT NOT NULL, namespace TEXT NOT NULL, cluster_uuid TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('blocked','planned','registry_deleted','complete')), plan_json TEXT CHECK(plan_json IS NULL OR json_valid(plan_json)), plan_sha256 TEXT)""",
    """CREATE UNIQUE INDEX r2a8_drop_one_active ON r2a8_drop_tasks(kb_key) WHERE state!='complete'""",
    """CREATE TRIGGER r2a8_drop_task_pin BEFORE UPDATE OF task_id,kb_key,namespace,cluster_uuid ON r2a8_drop_tasks BEGIN SELECT RAISE(ABORT,'immutable drop task identity'); END""",
    """CREATE TRIGGER r2a8_drop_task_no_delete BEFORE DELETE ON r2a8_drop_tasks BEGIN SELECT RAISE(ABORT,'preserved drop task'); END""",
    """CREATE TRIGGER r2a8_drop_task_plan BEFORE UPDATE OF plan_json,plan_sha256 ON r2a8_drop_tasks WHEN OLD.plan_json IS NOT NULL OR NEW.plan_json IS NULL OR NEW.plan_sha256 IS NULL BEGIN SELECT RAISE(ABORT,'immutable drop plan'); END""",
    """CREATE TRIGGER r2a8_drop_task_transition BEFORE UPDATE OF state ON r2a8_drop_tasks WHEN NOT ((OLD.state='blocked' AND NEW.state='planned' AND NEW.plan_json IS NOT NULL) OR (OLD.state='planned' AND NEW.state='registry_deleted') OR (OLD.state='registry_deleted' AND NEW.state='complete')) BEGIN SELECT RAISE(ABORT,'invalid drop transition'); END""",
    """CREATE TRIGGER r2a8_drop_stamp_insert BEFORE INSERT ON r2a8_drop_schema WHEN EXISTS(SELECT 1 FROM r2a8_drop_schema) BEGIN SELECT RAISE(ABORT,'preserved drop schema'); END""",
    """CREATE TRIGGER r2a8_drop_stamp_update BEFORE UPDATE ON r2a8_drop_schema BEGIN SELECT RAISE(ABORT,'preserved drop schema'); END""",
    """CREATE TRIGGER r2a8_drop_stamp_delete BEFORE DELETE ON r2a8_drop_schema BEGIN SELECT RAISE(ABORT,'preserved drop schema'); END""",
)
CHECKSUM=hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED={sql.split()[3] if sql.startswith('CREATE UNIQUE INDEX') else sql.split()[2]:sql for sql in _OBJECTS}


def definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'r2a8_drop_*' OR (type='trigger' AND tbl_name IN ('r2a8_drop_tasks','r2a8_drop_schema'))"))


def verify(db):
    actual=definitions(db)
    if not actual:
        return False
    if actual != _EXPECTED or [tuple(r) for r in db.execute('SELECT revision,checksum FROM r2a8_drop_schema')] != [(1,CHECKSUM)]:
        raise RegistrySchemaError('Unknown production drop schema')
    return True


def install(db):
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0]!=1:
        raise RegistrySchemaError('Drop journal requires an FK-enabled write transaction')
    if not db.execute("SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='production'").fetchone():
        raise RegistrySchemaError('Production binding required')
    if not definitions(db):
        for sql in _OBJECTS:db.execute(sql)
        db.execute('INSERT INTO r2a8_drop_schema VALUES(1,?)',(CHECKSUM,))
    verify(db)


def require_open(db,kb_id):
    if verify(db) and db.execute("SELECT 1 FROM r2a8_drop_tasks WHERE lower(kb_key)=lower(?) AND state!='complete'",(kb_id,)).fetchone():
        raise RegistrySchemaError('KB admission is closed for disposal')


def close(db,kb_id,namespace,cluster_uuid):
    install(db)
    row=db.execute("SELECT * FROM r2a8_drop_tasks WHERE kb_key=? AND state!='complete'",(kb_id,)).fetchone()
    if row is not None:
        if (row['namespace'],row['cluster_uuid'])!=(namespace,cluster_uuid):
            raise RegistrySchemaError('Drop task binding differs')
        return row
    if db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?',(kb_id,)).fetchone() is None:
        raise ValueError('KB not found')
    task='drop-'+uuid4().hex
    db.execute("INSERT INTO r2a8_drop_tasks VALUES(?,?,?,?,'blocked',NULL,NULL)",(task,kb_id,namespace,cluster_uuid))
    return db.execute('SELECT * FROM r2a8_drop_tasks WHERE task_id=?',(task,)).fetchone()
