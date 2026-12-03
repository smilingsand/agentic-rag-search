"""Opt-in revision 1 of C preparation on an offline V6 database."""
import hashlib
from pathlib import Path

from agentic_rag.config import checked_local_path
from agentic_rag.storage_paths import PROJECT_ROOT
from . import migrations

from .current_schema import V6
from .migrations import RegistrySchemaError


# Compare the complete trigger set on both Pending tables, including the
# original registration, immutable identity, cancellation and reservation guards.
_BASE = {sql.split()[2]: sql for sql in V6 if sql.startswith('CREATE TRIGGER change_')}
# History stamps alone cannot prove these live table, view and index definitions.
_V6_OBJECTS = {}
for sql in V6:
    if sql.startswith(('CREATE TABLE ', 'CREATE VIEW ')):
        _V6_OBJECTS[sql.split()[2]] = sql
    elif sql.startswith('CREATE UNIQUE INDEX '):
        _V6_OBJECTS[sql.split()[3]] = sql

_PATCH = {
    'change_items_pin': """CREATE TRIGGER change_items_pin BEFORE UPDATE OF
        kb_id,change_set_id,document_id,action,name_key,source_locator,expected_version_id,expected_revision_id
        ON change_items BEGIN SELECT RAISE(ABORT,'immutable pending identity'); END""",
    'change_sets_close': """CREATE TRIGGER change_sets_close BEFORE UPDATE ON change_sets
        WHEN OLD.state!='open' OR NEW.revision!=OLD.revision+1 OR NOT (
            (NEW.state IN ('cancelled','expired') AND pending_writer(OLD.kb_id,OLD.change_set_id) IS 1)
            OR (NEW.state='open' AND pending_writer(OLD.kb_id,OLD.change_set_id) IS 2))
        BEGIN SELECT RAISE(ABORT,'invalid change set transition'); END""",
    'pending_result_v1': """CREATE TRIGGER pending_result_v1 BEFORE UPDATE OF
        item_state,new_version_id,new_revision_id ON change_items
        WHEN OLD.item_state NOT IN ('staged','failed') OR OLD.reservation_held!=1 OR NEW.reservation_held!=1
          OR (OLD.new_version_id IS NOT NULL AND OLD.new_version_id IS NOT NEW.new_version_id)
          OR NEW.item_state NOT IN ('staged','failed','ready')
          OR (NEW.item_state!='ready' AND NEW.new_revision_id IS NOT NULL)
          OR (NEW.item_state='staged' AND (OLD.new_version_id IS NOT NULL OR NEW.new_version_id IS NULL))
          OR NOT EXISTS (SELECT 1 FROM change_sets s
            JOIN kb_heads h USING(kb_id) JOIN knowledge_bases k USING(kb_id)
            JOIN publication_environment e ON e.singleton=1
            WHERE s.kb_id=OLD.kb_id AND s.change_set_id=OLD.change_set_id AND s.state='open'
              AND h.revision=s.base_revision AND h.active_publication_id IS s.base_publication_id
              AND k.status='active' AND e.mode='offline-test'
              AND pending_result_pin(s.kb_id,s.change_set_id,s.operation_id,s.request_sha256,s.revision,
                  s.expires_at_us,OLD.document_id,NEW.item_state,NEW.new_version_id,NEW.new_revision_id)=1)
        BEGIN SELECT RAISE(ABORT,'invalid pending preparation result'); END""",
    'pending_result_revision_v1': """CREATE TRIGGER pending_result_revision_v1 AFTER UPDATE OF
        item_state,new_version_id,new_revision_id ON change_items BEGIN
        UPDATE change_sets SET revision=revision+1
        WHERE kb_id=NEW.kb_id AND change_set_id=NEW.change_set_id; END""",
}
_ENABLED = _BASE | _PATCH
BASE_SHA256 = '7140020d5f2a12afa36309a0c9b219817ab93758f8f36c7208a9dd36d9980623'
_JOURNAL = {
    'pending_preparation_migrations': """CREATE TABLE pending_preparation_migrations (
        revision INTEGER PRIMARY KEY CHECK(revision=1), base_sha256 TEXT NOT NULL,
        checksum TEXT NOT NULL)""",
    'pending_preparation_stamp_insert': """CREATE TRIGGER pending_preparation_stamp_insert
        BEFORE INSERT ON pending_preparation_migrations WHEN EXISTS(SELECT 1 FROM pending_preparation_migrations)
        BEGIN SELECT RAISE(ABORT,'preserved preparation migration'); END""",
}
for operation in ('update', 'delete'):
    name = 'pending_preparation_stamp_' + operation
    _JOURNAL[name] = f"""CREATE TRIGGER {name} BEFORE {operation.upper()} ON pending_preparation_migrations
        BEGIN SELECT RAISE(ABORT,'preserved preparation migration'); END"""
_STEPS = ('DROP TRIGGER change_items_pin', 'DROP TRIGGER change_sets_close', *_PATCH.values(), *_JOURNAL.values())
EXTENSION_SHA256 = hashlib.sha256('\n'.join(_STEPS).encode()).hexdigest()


def preparation_enabled(db):
    params = ','.join('?' for _ in _V6_OBJECTS)
    definitions = dict(db.execute(f'SELECT name,sql FROM sqlite_master WHERE name IN ({params})', tuple(_V6_OBJECTS)))
    if definitions != _V6_OBJECTS:
        raise RegistrySchemaError('V6 table, view or index definitions differ')
    actual = dict(db.execute("""SELECT name,sql FROM sqlite_master WHERE type='trigger'
        AND tbl_name IN ('change_sets','change_items')"""))
    journal = dict(db.execute("""SELECT name,sql FROM sqlite_master
        WHERE tbl_name='pending_preparation_migrations'"""))
    if migrations.SCHEMA_VERSION != 6 or migrations._V6_CHECKSUM != BASE_SHA256:
        raise RegistrySchemaError('Unsupported preparation schema baseline')
    has_publication = db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'pending_pub*' LIMIT 1").fetchone()
    if has_publication:
        from .pending_publication_schema import verify
        verify(db, actual)
    if actual == _BASE and not journal and not has_publication:
        return False
    if (has_publication or actual == _ENABLED) and journal == _JOURNAL:
        rows = db.execute('SELECT revision,base_sha256,checksum FROM pending_preparation_migrations')
        if [tuple(r) for r in rows] == [(1, BASE_SHA256, EXTENSION_SHA256)]:
            return True
    raise RegistrySchemaError('Unknown Pending trigger definitions or migration stamp')


def install_preparation(db):
    """Install a checksum-stamped V6 extension under the caller's offline writer lock."""
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('Pending preparation requires a guarded transaction')
    migrations.check_current(db)
    filename = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    # Existing extensions are read-only here; production installation uses its own guarded API.
    if preparation_enabled(db):
        return
    if filename:
        checked_local_path(PROJECT_ROOT / 'codex', Path(filename))
    if not db.execute("SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test'").fetchone():
        raise RegistrySchemaError('Pending preparation requires an offline-test binding')
    db.execute('SAVEPOINT install_pending_preparation')
    try:
        for sql in _STEPS:
            db.execute(sql)
        db.execute('INSERT INTO pending_preparation_migrations VALUES(1,?,?)', (BASE_SHA256, EXTENSION_SHA256))
        if not preparation_enabled(db) or db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('Pending preparation migration verification failed')
    except BaseException:
        db.execute('ROLLBACK TO install_pending_preparation')
        raise
    finally:
        db.execute('RELEASE install_pending_preparation')
