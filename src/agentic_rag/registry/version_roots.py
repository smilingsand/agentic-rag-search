"""Experimental immutable per-version root provenance in verified scopes."""
import hashlib
from pathlib import Path

from agentic_rag.config import checked_local_path
from agentic_rag.registry import migrations
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.storage_paths import PROJECT_ROOT

_OBJECTS = (
    """CREATE TABLE b3_version_root_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE b3_version_roots (kb_id TEXT NOT NULL, document_id TEXT NOT NULL, version_id TEXT NOT NULL, root_id TEXT NOT NULL, source_sha256 TEXT NOT NULL, source_locator TEXT NOT NULL, PRIMARY KEY(kb_id,document_id,version_id), FOREIGN KEY(kb_id,document_id,version_id) REFERENCES document_versions(kb_id,document_id,version_id), FOREIGN KEY(root_id) REFERENCES b1_source_roots(root_id))""",
    """CREATE TRIGGER b3_version_root_insert BEFORE INSERT ON b3_version_roots WHEN b3_version_root_writer(NEW.kb_id,NEW.document_id,NEW.version_id,NEW.root_id,NEW.source_sha256,NEW.source_locator) IS NOT 1 OR NOT EXISTS(SELECT 1 FROM b1_source_roots r JOIN document_versions v ON v.kb_id=r.kb_id WHERE r.kb_id=NEW.kb_id AND r.root_id=NEW.root_id AND v.document_id=NEW.document_id AND v.version_id=NEW.version_id AND v.source_sha256=NEW.source_sha256 AND EXISTS(SELECT 1 FROM documents d WHERE d.kb_id=NEW.kb_id AND d.document_id=NEW.document_id AND d.source_locator=NEW.source_locator)) BEGIN SELECT RAISE(ABORT,'guarded exact version root required'); END""",
    """CREATE TRIGGER b3_version_root_update BEFORE UPDATE ON b3_version_roots BEGIN SELECT RAISE(ABORT,'version root is immutable'); END""",
    """CREATE TRIGGER b3_version_root_delete BEFORE DELETE ON b3_version_roots BEGIN SELECT RAISE(ABORT,'version root is immutable'); END""",
    """CREATE TRIGGER b3_version_root_stamp_insert BEFORE INSERT ON b3_version_root_schema WHEN EXISTS(SELECT 1 FROM b3_version_root_schema) BEGIN SELECT RAISE(ABORT,'version root stamp exists'); END""",
    """CREATE TRIGGER b3_version_root_stamp_update BEFORE UPDATE ON b3_version_root_schema BEGIN SELECT RAISE(ABORT,'version root stamp is immutable'); END""",
    """CREATE TRIGGER b3_version_root_stamp_delete BEFORE DELETE ON b3_version_root_schema BEGIN SELECT RAISE(ABORT,'version root stamp is immutable'); END""",
)
CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'b3_version_root*' OR (type='trigger' AND tbl_name IN ('b3_version_roots','b3_version_root_schema'))"))


def verify(db):
    if _definitions(db) != _EXPECTED:
        raise RegistrySchemaError('Unknown version root definitions')
    if [tuple(row) for row in db.execute('SELECT revision,checksum FROM b3_version_root_schema')] != [(1, CHECKSUM)]:
        raise RegistrySchemaError('Unknown version root stamp')
    from .source_roots import verify as verify_roots
    verify_roots(db)


def enabled(db):
    if not _definitions(db):
        return False
    verify(db)
    return True


def install(db, pub, *, production_scope=None):
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('Version root installation requires guarded transaction')
    if pub._mode == 'offline-test':
        if production_scope is not None:
            raise RegistrySchemaError('Unexpected production scope for offline version roots')
        checked_local_path(PROJECT_ROOT / 'codex', pub.registry.path)
        checked_local_path(PROJECT_ROOT / 'codex', pub.store.root)
    elif pub._mode == 'production' and production_scope is not None:
        from .pending_production_schema import check_scope
        check_scope(pub, *production_scope, db=db)
    else:
        raise RegistrySchemaError('Version roots require a verified production scope')
    if Path(next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')).resolve() != pub.registry.path.resolve():
        raise RegistrySchemaError('Version root Registry differs')
    migrations.check_current(db)
    from .source_roots import verify as verify_roots
    verify_roots(db)
    db.execute('SAVEPOINT b3_version_root_install')
    try:
        if not _definitions(db):
            for sql in _OBJECTS:
                db.execute(sql)
            db.execute('INSERT INTO b3_version_root_schema VALUES(1,?)', (CHECKSUM,))
        verify(db)
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('Version root extension found invalid foreign keys')
    except BaseException:
        db.execute('ROLLBACK TO b3_version_root_install')
        raise
    finally:
        db.execute('RELEASE b3_version_root_install')


def lookup(db, ref, *, verified=False):
    if not verified and not enabled(db):
        return None
    row = db.execute("""SELECT p.root_id, p.source_sha256, p.source_locator,
                               v.source_sha256 AS actual_sha256,
                               r.root_id AS actual_root_id,
                               d.source_locator AS actual_locator
                        FROM b3_version_roots p
                        LEFT JOIN document_versions v USING(kb_id,document_id,version_id)
                        LEFT JOIN documents d USING(kb_id,document_id)
                        LEFT JOIN b1_source_roots r ON r.kb_id=p.kb_id
                        WHERE p.kb_id=? AND p.document_id=? AND p.version_id=?""",
                     (ref.kb_id, ref.document_id, ref.version_id)).fetchone()
    if row is None:
        return None
    if (row['actual_sha256'] is None or row['actual_root_id'] is None or row['actual_locator'] is None
            or row['source_locator'] != row['actual_locator']
            or row['source_sha256'] != row['actual_sha256'] or row['root_id'] != row['actual_root_id']):
        raise RegistrySchemaError('Version root identity differs')
    return row['root_id']


def register_version(db, preparation, pin, version, root_id, locator):
    """Atomically create a captured version and its exact root provenance."""
    import json
    from .publications import PublicationRepositories
    from .source_roots import bound_root
    if not db.in_transaction:
        raise RegistrySchemaError('Version root write requires a transaction')
    repo = PublicationRepositories(db)
    batch = preparation._batch(repo, pin.kb_id, pin.change_set_id, only=pin.document_id)
    item = preparation._checked_item(batch, pin)
    ref = version.ref
    if (item.change.action not in ('insert', 'update') or item.change.name != locator
            or item.change.source_sha256 != version.source_sha256
            or (ref.kb_id, ref.document_id) != (pin.kb_id, pin.document_id)
            or json.loads(batch.header['request_json']).get('source_root_id') != root_id
            or locator in json.loads(batch.header['request_json']).get('unscoped_names', [])):
        raise RegistrySchemaError('Version root differs from pinned source capture')
    bound_root(db, pin.kb_id, root_id)
    present = db.execute('SELECT 1 FROM document_versions WHERE kb_id=? AND document_id=? AND version_id=?',
                         (ref.kb_id, ref.document_id, ref.version_id)).fetchone()
    existing = lookup(db, ref)
    if present and existing is None:
        raise RegistrySchemaError('Cannot assign root to an existing unscoped version')
    if existing is not None and existing != root_id:
        raise RegistrySchemaError('Version is bound to another root')
    repo.create_document_version(version)
    if existing is not None:
        return
    args = (ref.kb_id, ref.document_id, ref.version_id, root_id, version.source_sha256, locator)
    db.create_function('b3_version_root_writer', 6, lambda *values: int(db.in_transaction and values == args))
    try:
        db.execute('INSERT INTO b3_version_roots VALUES(?,?,?,?,?,?)', args)
    finally:
        db.create_function('b3_version_root_writer', 6, lambda *values: 0)
