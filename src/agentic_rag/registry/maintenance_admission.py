"""Isolated durable query/publish admission; never a destructive-work permit.

Opt-in only. Uncovered entry points and pre-install operations make drain
counts incomplete; no production deployment or stale-lease deletion is enabled.
"""
from contextlib import contextmanager
import hashlib
from uuid import uuid4

from agentic_rag.config import checked_local_path
from agentic_rag.registry import migrations
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.storage_paths import PROJECT_ROOT

_OBJECTS = (
    "CREATE TABLE b3_admission_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)",
    "CREATE TABLE b3_admission_gate (kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(kb_id), epoch INTEGER NOT NULL CHECK(epoch>0), owner_id TEXT NOT NULL, closed INTEGER NOT NULL CHECK(closed IN (0,1)))",
    "CREATE TABLE b3_admission_leases (kb_id TEXT NOT NULL REFERENCES knowledge_bases(kb_id), lease_id TEXT NOT NULL, owner_id TEXT NOT NULL, epoch INTEGER NOT NULL CHECK(epoch>=0), kind TEXT NOT NULL CHECK(kind IN ('query','publish')), PRIMARY KEY(kb_id,lease_id))",
    "CREATE TRIGGER b3_admission_gate_insert BEFORE INSERT ON b3_admission_gate WHEN b3_admission_writer(NEW.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded admission required'); END",
    "CREATE TRIGGER b3_admission_gate_update BEFORE UPDATE ON b3_admission_gate WHEN NEW.kb_id!=OLD.kb_id OR b3_admission_writer(OLD.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded admission required'); END",
    "CREATE TRIGGER b3_admission_gate_delete BEFORE DELETE ON b3_admission_gate BEGIN SELECT RAISE(ABORT,'admission gate is durable'); END",
    "CREATE TRIGGER b3_admission_lease_insert BEFORE INSERT ON b3_admission_leases WHEN b3_admission_writer(NEW.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded admission required'); END",
    "CREATE TRIGGER b3_admission_lease_delete BEFORE DELETE ON b3_admission_leases WHEN b3_admission_writer(OLD.kb_id) IS NOT 1 BEGIN SELECT RAISE(ABORT,'guarded admission required'); END",
    "CREATE TRIGGER b3_admission_lease_update BEFORE UPDATE ON b3_admission_leases BEGIN SELECT RAISE(ABORT,'admission lease is immutable'); END",
    "CREATE TRIGGER b3_admission_stamp_insert BEFORE INSERT ON b3_admission_schema WHEN EXISTS(SELECT 1 FROM b3_admission_schema) BEGIN SELECT RAISE(ABORT,'admission stamp exists'); END",
    "CREATE TRIGGER b3_admission_stamp_update BEFORE UPDATE ON b3_admission_schema BEGIN SELECT RAISE(ABORT,'admission stamp is immutable'); END",
    "CREATE TRIGGER b3_admission_stamp_delete BEFORE DELETE ON b3_admission_schema BEGIN SELECT RAISE(ABORT,'admission stamp is immutable'); END",
)
_CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}
_OWNER = uuid4().hex


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'b3_admission_*' OR (type IN ('trigger','index') AND sql IS NOT NULL AND tbl_name IN ('b3_admission_schema','b3_admission_gate','b3_admission_leases'))"))


def verify(db):
    if _definitions(db) != _EXPECTED or [tuple(r) for r in db.execute('SELECT revision,checksum FROM b3_admission_schema')] != [(1,_CHECKSUM)]:
        raise RegistrySchemaError('Unknown admission extension definitions or checksum')


def _scope(pub):
    from agentic_rag.publication.service import PublicationService
    if type(pub) is not PublicationService or pub._mode != 'offline-test':
        raise RegistrySchemaError('Admission is limited to isolated offline tests')
    checked_local_path(PROJECT_ROOT / 'codex', pub.registry.path)
    checked_local_path(PROJECT_ROOT / 'codex', pub.store.root)


def install(pub):
    """Explicitly install only in an isolated offline Registry, never production."""
    _scope(pub)
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        migrations.check_current(db)
        from agentic_rag.registry import session_maintenance
        if session_maintenance._definitions(db):
            session_maintenance.verify(db)
            if db.execute('SELECT 1 FROM b3_maintenance LIMIT 1').fetchone():
                raise RegistrySchemaError('Existing maintenance gate blocks admission installation')
        if not db.execute('PRAGMA foreign_keys').fetchone()[0]:
            raise RegistrySchemaError('Admission requires foreign keys')
        if not _definitions(db):
            for sql in _OBJECTS: db.execute(sql)
            db.execute('INSERT INTO b3_admission_schema VALUES(1,?)', (_CHECKSUM,))
        verify(db)
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('Admission found invalid foreign keys')
        db.commit()


def require_open(db, kb_id):
    if not _definitions(db): return
    verify(db)
    row = db.execute('SELECT closed FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
    if row is not None and row[0]:
        raise RegistrySchemaError('KB admission is closed')


def refuse_legacy_maintenance(db):
    if _definitions(db):
        verify(db)
        raise RegistrySchemaError('Legacy maintenance cannot establish durable admission drain')


@contextmanager
def operation(pub, kb_id, kind):
    if kind not in ('query','publish'):
        raise ValueError('Unknown admission operation')
    lease = None
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if _definitions(db):
            _scope(pub)
            require_open(db, kb_id)
            lease = uuid4().hex
            gate = db.execute('SELECT epoch FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
            epoch = 0 if gate is None else gate[0]
            db.create_function('b3_admission_writer', 1, lambda k: int(db.in_transaction and k == kb_id))
            try:
                db.execute('INSERT INTO b3_admission_leases VALUES(?,?,?,?,?)', (kb_id,lease,_OWNER,epoch,kind))
            finally:
                db.create_function('b3_admission_writer', 1, lambda k: 0)
        db.commit()
    try:
        yield
    finally:
        if lease is not None:
            with pub.registry.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                verify(db)
                db.create_function('b3_admission_writer', 1, lambda k: int(db.in_transaction and k == kb_id))
                try:
                    result=db.execute('DELETE FROM b3_admission_leases WHERE kb_id=? AND lease_id=? AND owner_id=?', (kb_id,lease,_OWNER))
                    if result.rowcount != 1:
                        raise RegistrySchemaError('Admission lease identity changed')
                finally:
                    db.create_function('b3_admission_writer', 1, lambda k: 0)
                db.commit()


def close(pub, kb_id):
    """Close new admissions; count is partial and never authorizes deletion."""
    _scope(pub)
    owner = uuid4().hex
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE'); verify(db)
        row=db.execute('SELECT epoch,closed FROM b3_admission_gate WHERE kb_id=?',(kb_id,)).fetchone()
        if row is not None and row[1]: raise RegistrySchemaError('KB admission is already closed')
        epoch=1 if row is None else row[0]+1
        db.create_function('b3_admission_writer',1,lambda k:int(db.in_transaction and k==kb_id))
        try:
            db.execute('INSERT INTO b3_admission_gate VALUES(?,?,?,1) ON CONFLICT(kb_id) DO UPDATE SET epoch=excluded.epoch,owner_id=excluded.owner_id,closed=1',(kb_id,epoch,owner))
        finally:
            db.create_function('b3_admission_writer',1,lambda k:0)
        db.commit()
    return {'kb_id':kb_id,'epoch':epoch,'owner_id':owner}


def status(pub, token):
    _scope(pub)
    with pub.registry.connection() as db:
        db.execute('BEGIN'); verify(db)
        row=db.execute('SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id=?',(token['kb_id'],)).fetchone()
        if row is None or tuple(row)!=(token['epoch'],token['owner_id'],1):
            raise RegistrySchemaError('Admission owner or epoch differs')
        count=db.execute('SELECT count(*) FROM b3_admission_leases WHERE kb_id=?',(token['kb_id'],)).fetchone()[0]
        return {'tracked_operations':count,'destructive_ready':False}


def reopen(pub, token):
    _scope(pub)
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE'); verify(db)
        row=db.execute('SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id=?',(token['kb_id'],)).fetchone()
        if row is None or tuple(row)!=(token['epoch'],token['owner_id'],1):
            raise RegistrySchemaError('Admission owner or epoch differs')
        if len(row['owner_id']) == 64:
            raise RegistrySchemaError('Supervised admission cannot be reopened by the legacy API')
        if db.execute('SELECT 1 FROM b3_admission_leases WHERE kb_id=?',(token['kb_id'],)).fetchone():
            raise RegistrySchemaError('Tracked operations have not drained')
        db.create_function('b3_admission_writer',1,lambda k:int(db.in_transaction and k==token['kb_id']))
        try:
            db.execute('UPDATE b3_admission_gate SET closed=0 WHERE kb_id=?',(token['kb_id'],))
        finally:
            db.create_function('b3_admission_writer',1,lambda k:0)
        db.commit()


def rehearse_bound(pub, kb_id):
    """Rollback-only admission closure; never an ownership or disposal permit."""
    from agentic_rag.registry import instance_lock
    _scope(pub)
    root = pub.store.root
    if not (root / instance_lock.BINDING).is_file():
        raise RegistrySchemaError('Rehearsal requires a fresh bound instance')
    instance_lock.require(root)
    owner = uuid4().hex
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            migrations.check_current(db)
            if not db.execute('PRAGMA foreign_keys').fetchone()[0]:
                raise RegistrySchemaError('Rehearsal requires foreign keys')
            installed = bool(_definitions(db))
            if not installed:
                for sql in _OBJECTS:
                    db.execute(sql)
                db.execute('INSERT INTO b3_admission_schema VALUES(1,?)', (_CHECKSUM,))
            verify(db)
            if not db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone():
                raise RegistrySchemaError('KB not found')
            row = db.execute('SELECT epoch,closed FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
            if row is not None and row[1]:
                raise RegistrySchemaError('KB admission is already closed')
            epoch = 1 if row is None else row[0] + 1
            db.create_function('b3_admission_writer', 1, lambda k: int(db.in_transaction and k == kb_id))
            try:
                db.execute('INSERT INTO b3_admission_gate VALUES(?,?,?,1) ON CONFLICT(kb_id) DO UPDATE SET epoch=excluded.epoch,owner_id=excluded.owner_id,closed=1', (kb_id, epoch, owner))
            finally:
                db.create_function('b3_admission_writer', 1, lambda k: 0)
            leases = db.execute('SELECT count(*) FROM b3_admission_leases WHERE kb_id=?', (kb_id,)).fetchone()[0]
            sessions = db.execute("SELECT count(*) FROM query_sessions WHERE kb_id=? AND state='active'", (kb_id,)).fetchone()[0]
            pending = db.execute("SELECT count(*) FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired')", (kb_id,)).fetchone()[0]
            has_pending = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_publications'").fetchone()
            builds = (db.execute("SELECT count(*) FROM pending_publications WHERE kb_id=? AND stage NOT IN ('activated','conflict')", (kb_id,)).fetchone()[0] if has_pending else 0)
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise RegistrySchemaError('Foreign key check failed')
            return {'mode':'bound-synthetic-rehearsal', 'kb_id':kb_id,
                    'simulated_epoch':epoch, 'admission_preexisting':installed,
                    'tracked_operations':leases, 'active_sessions':sessions,
                    'unsettled_changesets':pending, 'incomplete_publications':builds,
                    'rolled_back':True, 'destructive_ready':False,
                    'blockers':['untracked_clients_not_excluded', 'ownership_and_index_not_verified',
                                'admission_drop_schema_not_integrated']}
        finally:
            db.rollback()



def _supervised_digest(binding, kb_id, epoch, credential):
    import re
    if not isinstance(credential, str) or not re.fullmatch(r'[0-9a-f]{64}', credential):
        raise RegistrySchemaError('Credential must be 32 random bytes encoded as lowercase hexadecimal')
    if (not isinstance(binding.get('id'), str) or not re.fullmatch(r'[0-9a-f]{32}', binding['id'])
            or not isinstance(kb_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', kb_id)
            or type(epoch) is not int or epoch < 1):
        raise RegistrySchemaError('Invalid instance identity, KB or epoch')
    raw = ('b3-synthetic-owner-v1\0' + binding['id'] + '\0' + kb_id + '\0' +
           str(epoch) + '\0' + credential).encode('ascii')
    return hashlib.sha256(raw).hexdigest()


def _supervised_checks(db, pub, kb_id):
    """Strict synthetic-only handoff checks; never authorization for Drop."""
    from .offline_disposal_rehearsal import _preflight_b_drop
    from . import session_maintenance, offline_drop_gate, pending_preparation_schema
    migrations.check_current(db)
    verify(db)
    offline_drop_gate.verify(db)
    if not pending_preparation_schema.preparation_enabled(db):
        raise RegistrySchemaError('Prepared publication schema required')
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_inventory_schema'").fetchone():
        from .drop_inventory import _ensure
        _ensure(db)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_cleanup_schema'").fetchone():
        from .offline_cleanup import ensure
        ensure(db)
    if db.execute('PRAGMA foreign_keys').fetchone()[0] != 1 or db.execute('PRAGMA foreign_key_check').fetchone():
        raise RegistrySchemaError('Foreign key integrity required')
    if not db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone():
        raise RegistrySchemaError('KB not found')
    if db.execute('SELECT 1 FROM b3_admission_leases LIMIT 1').fetchone():
        raise RegistrySchemaError('Outstanding admission lease blocks handoff')
    if db.execute("SELECT 1 FROM query_sessions WHERE state='active' LIMIT 1").fetchone():
        raise RegistrySchemaError('Active sessions block handoff')
    if db.execute("SELECT 1 FROM change_sets WHERE state NOT IN ('committed','conflict','cancelled','expired') LIMIT 1").fetchone():
        raise RegistrySchemaError('Unsettled changes block handoff')
    if db.execute("SELECT 1 FROM pending_publications WHERE stage NOT IN ('activated','conflict') LIMIT 1").fetchone():
        raise RegistrySchemaError('Incomplete publication blocks handoff')
    if db.execute('SELECT 1 FROM production_workflows LIMIT 1').fetchone():
        raise RegistrySchemaError('Legacy workflow blocks handoff')
    if session_maintenance._definitions(db):
        session_maintenance.verify(db)
        if db.execute('SELECT 1 FROM b3_maintenance LIMIT 1').fetchone():
            raise RegistrySchemaError('Other maintenance marker blocks handoff')
    _preflight_b_drop(db, kb_id, pub.store)


def begin_supervised(pub, kb_id, credential):
    """Close admission under the bound owner lock; no deletion authority."""
    from . import instance_lock
    _scope(pub)
    root = pub.store.root
    if not (root / instance_lock.BINDING).is_file():
        raise RegistrySchemaError('Fresh bound synthetic instance required')
    instance_lock.require(root)
    binding = instance_lock._binding(root)
    _supervised_digest(binding, kb_id, 1, credential)
    install(pub)
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            _supervised_checks(db, pub, kb_id)
            row = db.execute('SELECT epoch,closed FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
            if row is not None and row[1]:
                raise RegistrySchemaError('KB admission is already closed')
            epoch = 1 if row is None else row[0] + 1
            owner = _supervised_digest(binding, kb_id, epoch, credential)
            db.create_function('b3_admission_writer', 1, lambda k: int(db.in_transaction and k == kb_id))
            try:
                db.execute('INSERT INTO b3_admission_gate VALUES(?,?,?,1) ON CONFLICT(kb_id) DO UPDATE SET epoch=excluded.epoch,owner_id=excluded.owner_id,closed=1', (kb_id, epoch, owner))
            finally:
                db.create_function('b3_admission_writer', 1, lambda k: 0)
            db.commit()
        finally:
            if db.in_transaction:
                db.rollback()
    return {'status':'closed', 'kb_id':kb_id, 'epoch':epoch, 'instance_id':binding['id'],
            'destructive_ready':False, 'maintenance_state':'admission_closed',
            'drop_authorization':'not_evaluated',
            'note':'Drop requires independent credential, drain, schema and resource verification.'}


def recover_supervised(pub, kb_id, credential, instance_id, epoch):
    """Verify identity and quiescence under a new exclusive lock; no deletion."""
    import hmac
    from . import instance_lock
    _scope(pub)
    root = pub.store.root
    if not (root / instance_lock.BINDING).is_file():
        raise RegistrySchemaError('Fresh bound synthetic instance required')
    instance_lock.require(root)
    binding = instance_lock._binding(root)
    if type(epoch) is not int or epoch < 1 or instance_id != binding['id']:
        raise RegistrySchemaError('Instance identity or epoch differs')
    owner = _supervised_digest(binding, kb_id, epoch, credential)
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            _supervised_checks(db, pub, kb_id)
            row = db.execute('SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
            if row is None or row[0] != epoch or row[2] != 1 or not hmac.compare_digest(row[1], owner):
                raise RegistrySchemaError('Maintenance credential, owner or epoch differs')
            db.rollback()
        finally:
            if db.in_transaction:
                db.rollback()
    return {'status':'owner_verified', 'kb_id':kb_id, 'epoch':epoch, 'instance_id':binding['id'], 'destructive_ready':False}
