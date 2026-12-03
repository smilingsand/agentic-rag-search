"""Opt-in R2a-8 production preparation on fresh isolated V6 Registries.

This installs the unchanged offline revision 1/2 history before a separately
stamped revision 3. It does not grant READY or a publishing backend.
"""
from agentic_rag.publication.manifest import digest
from . import migrations, pending_preparation_schema as prep, pending_publication_schema as pub
from .migrations import RegistrySchemaError

_MARKER = "AND k.status='active' AND e.mode='offline-test'"
assert prep._PATCH['pending_result_v1'].count(_MARKER) == 1
_PROD_TRIGGER = prep._PATCH['pending_result_v1'].replace(_MARKER, "AND k.status='active' AND e.mode='production'")
_BEGIN_MARKER = "mode='offline-test'"
assert prep._BASE['change_sets_begin'].count(_BEGIN_MARKER) == 1
_PROD_BEGIN = prep._BASE['change_sets_begin'].replace(_BEGIN_MARKER, "mode='production'")
_OBJECTS = (
    """CREATE TABLE r2a8_production_migration (revision INTEGER PRIMARY KEY CHECK(revision=3), predecessor TEXT NOT NULL, checksum TEXT NOT NULL)""",
    """CREATE TRIGGER r2a8_production_stamp_insert BEFORE INSERT ON r2a8_production_migration WHEN EXISTS(SELECT 1 FROM r2a8_production_migration) BEGIN SELECT RAISE(ABORT,'preserved production migration'); END""",
    """CREATE TRIGGER r2a8_production_stamp_update BEFORE UPDATE ON r2a8_production_migration BEGIN SELECT RAISE(ABORT,'preserved production migration'); END""",
    """CREATE TRIGGER r2a8_production_stamp_delete BEFORE DELETE ON r2a8_production_migration BEGIN SELECT RAISE(ABORT,'preserved production migration'); END""",
)
_STEPS = ('DROP TRIGGER pending_result_v1', _PROD_TRIGGER, 'DROP TRIGGER change_sets_begin', _PROD_BEGIN, *_OBJECTS)
CHECKSUM = digest(('\n'.join(_STEPS) + '\n' + pub.CHECKSUM).encode())
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}


def verify(db, triggers):
    expected = (prep._ENABLED | {k:v for k,v in pub._PATCH.items() if k.startswith('change_')}) | {'pending_result_v1': _PROD_TRIGGER, 'change_sets_begin': _PROD_BEGIN}
    if triggers != expected:
        raise RegistrySchemaError('Unexpected production Pending constraints')
    actual = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'r2a8_production_*' OR (type='trigger' AND tbl_name='r2a8_production_migration')"))
    if actual != _EXPECTED:
        raise RegistrySchemaError('Unknown production Pending extension definitions')
    if [tuple(r) for r in db.execute('SELECT * FROM r2a8_production_migration')] != [(3,pub.CHECKSUM,CHECKSUM)]:
        raise RegistrySchemaError('Unknown production Pending revision or checksum')
    if not db.execute("SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='production'").fetchone():
        raise RegistrySchemaError('Production Pending requires production binding')


def install(root, *, namespace, cluster_uuid, enabled, _allow_default=False):
    """Install only on a new, empty marked production Registry under codex/."""
    if enabled is not True:
        raise RegistrySchemaError('Explicit production extension authorization required')
    from agentic_rag.indexing.index_scope import _scope
    from agentic_rag.kb_storage import _isolated_targets
    root = _scope(str(root), namespace, cluster_uuid, _allow_default=_allow_default)
    if _allow_default:
        from agentic_rag.kb_storage import _production_targets
        registry, _ = _production_targets(str(root))
    else:
        registry, _ = _isolated_targets(str(root))
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        migrations.check_current(db)
        if (db.execute('SELECT 1 FROM knowledge_bases LIMIT 1').fetchone()
                or db.execute('SELECT 1 FROM index_generations LIMIT 1').fetchone()):
            raise RegistrySchemaError('A new empty Registry is required')
        if db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
            raise RegistrySchemaError('Foreign keys must remain enabled')
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_production_migration'").fetchone():
            if not prep.preparation_enabled(db):
                raise RegistrySchemaError('Production extension verification failed')
            db.commit()
            return
        if prep.preparation_enabled(db) or dict(db.execute(pub._LIFECYCLE_QUERY)) != pub._OLD_LIFECYCLE:
            raise RegistrySchemaError('An untouched V6 Registry is required')
        for sql in prep._STEPS:
            db.execute(sql)
        db.execute('INSERT INTO pending_preparation_migrations VALUES(1,?,?)', (prep.BASE_SHA256,prep.EXTENSION_SHA256))
        for sql in pub._STEPS:
            db.execute(sql)
        db.execute('INSERT INTO pending_publication_migration VALUES(2,?,?)', (prep.EXTENSION_SHA256,pub.CHECKSUM))
        for sql in _STEPS:
            db.execute(sql)
        db.execute('INSERT INTO r2a8_production_migration VALUES(3,?,?)', (pub.CHECKSUM,CHECKSUM))
        if not prep.preparation_enabled(db) or db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('Production extension verification failed')
        db.commit()


def check_scope(publications, namespace, cluster_uuid, *, db=None):
    """Recheck the marked production Registry, including live extension DDL."""
    import json
    from agentic_rag.config import checked_local_path
    from agentic_rag.kb_storage import _production_root, _production_targets
    from agentic_rag.publication.service import PublicationService
    if type(publications) is not PublicationService or publications._mode != 'production':
        raise RegistrySchemaError('Exact production PublicationService required')
    root = _production_root(str(publications.store.root))
    registry, store = _production_targets(str(root))
    if publications.registry.path != registry.path or publications.store.root != store.root:
        raise RegistrySchemaError('Production scope paths differ')
    marker_path = checked_local_path(root, root / '.r2a8-isolated')
    if not marker_path.is_file() or marker_path.stat().st_nlink != 1 or marker_path.stat().st_size > 4096:
        raise RegistrySchemaError('Missing production scope marker')
    try:
        marker = json.loads(marker_path.read_text(encoding='utf-8'))
    except (OSError,ValueError) as exc:
        raise RegistrySchemaError('Invalid production scope marker') from exc
    if marker != {'revision':1,'namespace':namespace,'cluster_uuid':cluster_uuid,'root':str(root)}:
        raise RegistrySchemaError('Production scope marker differs')
    def check(conn):
        row = conn.execute('SELECT mode,namespace,store_root FROM publication_environment WHERE singleton=1').fetchone()
        if row is None or tuple(row) != ('production',namespace,str(root)):
            raise RegistrySchemaError('Production scope binding differs')
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_production_migration'").fetchone() or not prep.preparation_enabled(conn):
            raise RegistrySchemaError('Production preparation extension required')
    if db is not None:
        check(db)
    else:
        with publications.registry.connection() as conn:
            check(conn)
