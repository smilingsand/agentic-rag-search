"""Versioned source-root identity for offline and verified production Registries.

Production uses a separate checksum-stamped revision.
"""
import hashlib
import os
from pathlib import Path
from uuid import uuid4

from agentic_rag.config import checked_local_path
from agentic_rag.storage_paths import PROJECT_ROOT
from . import migrations
from .migrations import RegistrySchemaError

_OBJECTS = (
    """CREATE TABLE b1_root_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE b1_source_roots (kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(kb_id), root_id TEXT NOT NULL UNIQUE, root_path TEXT NOT NULL CHECK(length(root_path)>0), root_device TEXT NOT NULL, root_inode TEXT NOT NULL)""",
    """CREATE TRIGGER b1_root_insert BEFORE INSERT ON b1_source_roots WHEN b1_root_writer(NEW.kb_id) IS NOT 1 OR NOT EXISTS (SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test') BEGIN SELECT RAISE(ABORT,'guarded offline root binding required'); END""",
    """CREATE TRIGGER b1_root_update BEFORE UPDATE ON b1_source_roots BEGIN SELECT RAISE(ABORT,'source root binding is immutable'); END""",
    """CREATE TRIGGER b1_root_delete BEFORE DELETE ON b1_source_roots BEGIN SELECT RAISE(ABORT,'source root binding is immutable'); END""",
    """CREATE TRIGGER b1_root_stamp_insert BEFORE INSERT ON b1_root_schema WHEN EXISTS(SELECT 1 FROM b1_root_schema) BEGIN SELECT RAISE(ABORT,'source root stamp exists'); END""",
    """CREATE TRIGGER b1_root_stamp_update BEFORE UPDATE ON b1_root_schema BEGIN SELECT RAISE(ABORT,'source root stamp is immutable'); END""",
    """CREATE TRIGGER b1_root_stamp_delete BEFORE DELETE ON b1_root_schema BEGIN SELECT RAISE(ABORT,'source root stamp is immutable'); END""",
)
CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}
_PROD_OBJECTS = tuple(sql.replace('CHECK(revision=1)', 'CHECK(revision=2)')
                      .replace("mode='offline-test'", "mode='production'")
                      .replace('guarded offline root binding required', 'guarded production root binding required')
                      for sql in _OBJECTS)
PRODUCTION_CHECKSUM = hashlib.sha256('\n'.join(_PROD_OBJECTS).encode()).hexdigest()
_PROD_EXPECTED = {sql.split()[2]: sql for sql in _PROD_OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'b1_root_*' OR name='b1_source_roots' OR (type='trigger' AND tbl_name IN ('b1_root_schema','b1_source_roots'))"))


def verify(db):
    env = db.execute('SELECT mode FROM publication_environment WHERE singleton=1').fetchone()
    if env is None or env['mode'] not in ('offline-test', 'production'):
        raise RegistrySchemaError('Unknown B1 source-root environment')
    production = env['mode'] == 'production'
    expected = _PROD_EXPECTED if production else _EXPECTED
    stamp = (2, PRODUCTION_CHECKSUM) if production else (1, CHECKSUM)
    if _definitions(db) != expected:
        raise RegistrySchemaError('Unknown B1 source-root definitions')
    if [tuple(row) for row in db.execute('SELECT revision,checksum FROM b1_root_schema')] != [stamp]:
        raise RegistrySchemaError('Unknown B1 source-root revision or checksum')


def install(db, *, production_scope=None):
    """Install in a caller-owned verified transaction, without changing V1-V6."""
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('B1 root installation requires a guarded transaction')
    migrations.check_current(db)
    env = db.execute('SELECT mode FROM publication_environment WHERE singleton=1').fetchone()
    filename = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
    if env is None or not filename:
        raise RegistrySchemaError('B1 root extension requires a bound Registry file')
    if env['mode'] == 'offline-test':
        if production_scope is not None:
            raise RegistrySchemaError('Unexpected production scope')
        checked_local_path(PROJECT_ROOT / 'codex', Path(filename))
        objects, stamp = _OBJECTS, (1, CHECKSUM)
    elif env['mode'] == 'production' and production_scope is not None:
        publications, scope = production_scope
        from .pending_production_schema import check_scope
        check_scope(publications, *scope, db=db)
        if Path(filename).resolve() != publications.registry.path.resolve():
            raise RegistrySchemaError('Production Registry binding differs')
        objects, stamp = _PROD_OBJECTS, (2, PRODUCTION_CHECKSUM)
    else:
        raise RegistrySchemaError('B1 root extension requires a verified production scope')
    db.execute('SAVEPOINT b1_root_install')
    try:
        if not _definitions(db):
            for sql in objects:
                db.execute(sql)
            db.execute('INSERT INTO b1_root_schema VALUES(?,?)', stamp)
        verify(db)
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('B1 root extension found invalid foreign keys')
    except BaseException:
        db.execute('ROLLBACK TO b1_root_install')
        raise
    finally:
        db.execute('RELEASE b1_root_install')


def bind(db, kb_id, source_root, *, production_scope=None):
    """Bind one existing source directory per KB; caller owns the transaction."""
    install(db, production_scope=production_scope)
    kb = db.execute("SELECT status FROM knowledge_bases WHERE kb_id=?", (kb_id,)).fetchone()
    if kb is None or kb['status'] != 'active':
        raise RegistrySchemaError('Source root requires an active KB')
    root = Path(source_root)
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('Source root must be absolute without parent traversal')
    if production_scope is None:
        checked_local_path(PROJECT_ROOT / 'codex', root)
    if not root.is_dir():
        raise ValueError('Source root must be an existing directory')
    for part in (root, *root.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()) or (part.exists() and getattr(part.lstat(), 'st_file_attributes', 0) & 0x400):
            raise ValueError('Source root cannot contain links or junctions')
    root_path = os.path.normcase(str(root.resolve(strict=True)))
    stat = root.stat()
    row = db.execute('SELECT root_id,root_path,root_device,root_inode FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
    if row is not None:
        if (row['root_path'], row['root_device'], row['root_inode']) != (root_path, str(stat.st_dev), str(stat.st_ino)):
            raise RegistrySchemaError('Source root differs from the existing binding; relocation is unsupported')
        return row['root_id']
    root_id = 'root-' + uuid4().hex
    db.create_function('b1_root_writer', 1, lambda kb: int(kb == kb_id and db.in_transaction))
    try:
        db.execute('INSERT INTO b1_source_roots(kb_id,root_id,root_path,root_device,root_inode) VALUES(?,?,?,?,?)',
                   (kb_id, root_id, root_path, str(stat.st_dev), str(stat.st_ino)))
    finally:
        db.create_function('b1_root_writer', 1, lambda kb: 0)
    return root_id



def stored_root_id(db, kb_id):
    """Verify the durable identity without requiring the source directory to exist."""
    verify(db)
    row = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
    if row is None:
        raise RegistrySchemaError('No source root is bound to this KB')
    return row['root_id']


def bound_root(db, kb_id, root_id):
    """Read and revalidate the pinned root identity without mutating it."""
    verify(db)
    row = db.execute('SELECT root_id,root_path,root_device,root_inode FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
    if row is None or row['root_id'] != root_id:
        raise RegistrySchemaError('Pinned source root identity differs')
    root = Path(row['root_path'])
    if db.execute('SELECT mode FROM publication_environment WHERE singleton=1').fetchone()['mode'] == 'offline-test':
        checked_local_path(PROJECT_ROOT / 'codex', root)
    for part in (root, *root.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()) or (part.exists() and getattr(part.lstat(), 'st_file_attributes', 0) & 0x400):
            raise RegistrySchemaError('Pinned source root contains a link or junction')
    if not root.is_dir():
        raise RegistrySchemaError('Pinned source root is unavailable')
    stat = root.stat()
    if (str(stat.st_dev), str(stat.st_ino)) != (row['root_device'], row['root_inode']):
        raise RegistrySchemaError('Pinned source root identity changed')
    return root
