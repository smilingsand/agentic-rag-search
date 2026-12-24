"""Internal knowledge-base lifecycle services, separate from document workflows.

The storage root is either the platform default or an explicitly isolated codex
root. This module never opens an index backend or publishes a KB.
"""
import re

from agentic_rag.domain.contracts import KnowledgeBase
from agentic_rag.kb_storage import _manifest_path_budgets
from agentic_rag.registry import migrations
from agentic_rag.registry.publication_schema import V2
from agentic_rag.registry.repositories import CoreRepositories, RegistryConflict


def _id(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', value):
        raise ValueError('KB ID must contain 1..96 ASCII letters, digits, underscores or hyphens')
    return value


def _display_name(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 256
            or any(ord(c) < 32 or 0x7f <= ord(c) <= 0x9f for c in value)):
        raise ValueError('KB display name must be 1..256 nonblank Unicode characters without controls')
    return value


def resolve_kb_name(registry, store, name, *, mode='production'):
    """Resolve an exact display name in the bound Registry, including empty KBs."""
    with registry.connection() as db:
        db.execute('BEGIN')
        _binding(db, store, mode=mode)
        return _resolve_kb_name(db, name)


def _resolve_kb_name(db, name):
    _display_name(name)
    rows = db.execute('SELECT kb_id FROM knowledge_bases WHERE name=? COLLATE BINARY LIMIT 2', (name,)).fetchall()
    if not rows:
        raise ValueError('KB name not found')
    if len(rows) != 1:
        raise ValueError('KB name is ambiguous')
    return rows[0]['kb_id']


def list_documents(db, *, kb_id, name):
    """List original locators from the Current view in the caller's scoped transaction."""
    from pathlib import PureWindowsPath
    from agentic_rag.registry.production_drop_gate import require_open

    kb_id = _id(kb_id) if kb_id is not None else _resolve_kb_name(db, name)
    kb = db.execute('SELECT status FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()
    if kb is None:
        raise ValueError('KB not found')
    if kb['status'] != 'active':
        raise ValueError('KB is disabled')
    require_open(db, kb_id)
    by_id = {}
    for row in db.execute('SELECT document_id, source_locator FROM current_documents WHERE kb_id=?', (kb_id,)):
        locator = row['source_locator']
        if (PureWindowsPath(locator).drive or '\\' in locator
                or any(part in ('', '.', '..') for part in locator.split('/'))):
            raise ValueError('Current document has an invalid relative source locator')
        by_id[row['document_id']] = locator
    documents = sorted(by_id.values())
    return {'kb_id': kb_id, 'count': len(documents), 'documents': documents}


def rename_kb(registry, store, *, kb_id, name, mode='production', require_unique=False):
    """Update display metadata in one transaction without changing the KB graph."""
    _id(kb_id); _display_name(name)
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        _binding(db, store, mode=mode)
        expected_table = next(sql for sql in migrations._V1 if sql.startswith('CREATE TABLE knowledge_bases '))
        expected_trigger = next(sql for sql in migrations._V1 if sql.startswith('CREATE TRIGGER immutable_kb_identity '))
        table = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='knowledge_bases'").fetchone()
        triggers = db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='knowledge_bases'").fetchall()
        identity = [row['sql'] for row in triggers if row['name'] == 'immutable_kb_identity']
        if (table is None or table['sql'] != expected_table or identity != [expected_trigger]
                or any(row['name'] != 'immutable_kb_identity' and re.search(r'\b(?:BEFORE|AFTER|INSTEAD OF)\s+UPDATE\b', row['sql'], re.I) for row in triggers)):
            raise ValueError('Unknown KB schema or update trigger')
        if mode == 'production':
            from agentic_rag.registry.production_drop_gate import require_open
            require_open(db, kb_id)
        elif db.execute("SELECT 1 FROM sqlite_master WHERE name='offline_drop_gate_schema'").fetchone():
            from agentic_rag.registry.offline_drop_gate import require_open
            require_open(db, kb_id)
        if mode == 'offline-test':
            from agentic_rag.registry.maintenance_admission import require_open as require_admission_open
            require_admission_open(db, kb_id)
        row = db.execute('SELECT name FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()
        if row is None:
            raise ValueError('KB not found')
        if require_unique and db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id!=? AND name=? COLLATE BINARY LIMIT 1', (kb_id, name)).fetchone():
            raise ValueError('KB name already belongs to another KB')
        db.execute('UPDATE knowledge_bases SET name=? WHERE kb_id=?', (name, kb_id))
        db.commit()
        return {'status': 'renamed', 'kb_id': kb_id, 'name': name, 'previous_name': row['name']}


def _binding(db, store, namespace=None, *, mode='production'):
    row = db.execute('SELECT * FROM publication_environment WHERE singleton=1').fetchone()
    if (row is None or row['mode'] != mode or row['store_root'] != str(store.root)
            or (namespace is not None and row['namespace'] != namespace)):
        raise ValueError('Registry production binding or namespace does not match the AssetStore')
    return row


def create_kb(registry, store, *, kb_id, kb_type=None, namespace=None, require_new=False, mode='production', name=None):
    """Create metadata and an empty asset directory, never an index/publication.

    The scenario type is a command-level declaration, not persisted by V4.
    An existing unbound or mismatched Registry is never adopted.
    """
    _id(kb_id)
    name = _display_name(kb_id if name is None else name)
    if mode not in ('production', 'offline-test'):
        raise ValueError('Unsupported Registry mode')
    if mode == 'offline-test':
        from agentic_rag.config import checked_local_path
        from agentic_rag.storage_paths import PROJECT_ROOT
        checked_local_path(PROJECT_ROOT / 'codex', registry.path)
        checked_local_path(PROJECT_ROOT / 'codex', store.root)
        if not registry.path.exists():
            raise ValueError('Offline Registry must already be initialized and bound')
    if kb_type is not None and kb_type not in ('B', 'C'):
        raise ValueError('KB type must be B or C')
    if namespace is not None and not re.fullmatch(r'[0-9a-f]{32}', namespace):
        raise ValueError('Namespace must be 32 lowercase hexadecimal characters')
    if registry.path.parent != store.root:
        raise ValueError('Registry and AssetStore must share a root')
    registry._check_path()
    store._safe(store.root)
    # Report production paths separately from the test-only backup. Existing
    # conservative init/adoption checks retain their original threshold.
    production_length, backup_length = _manifest_path_budgets(store, kb_id)
    publication_path_error = (f'Production Manifest path length {production_length} >= 260'
                              if production_length >= 260 else None)
    test_backup_path_warning = (f'Test backup path length {backup_length} >= 260'
                                if backup_length >= 260 else None)
    target = store._safe(store.root / store._kb(kb_id))
    if not registry.path.exists():
        if namespace is None:
            raise ValueError('A new Registry requires --namespace')
        if store.root.exists() and any(store.root.iterdir()):
            raise ValueError('Cannot initialize a nonempty unowned storage root')
        store._directory(store.root)
        # Exclusive creation prevents adopting another process's Registry.
        with registry.path.open('xb'):
            pass
        registry.initialize()
        with registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('INSERT INTO publication_environment VALUES (1,?,?,?)',
                       ('production', namespace, str(store.root)))
            db.commit()
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        migrations.check_current(db)
        binding = _binding(db, store, namespace, mode=mode)
        if mode == 'production':
            from agentic_rag.registry.production_drop_gate import require_open
            require_open(db, kb_id)
        if mode == 'offline-test' and db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_cleanup_schema'").fetchone():
            from agentic_rag.registry.offline_cleanup import ensure
            ensure(db)
            if db.execute("SELECT 1 FROM synthetic_cleanup_plans WHERE lower(kb_key)=lower(?) AND state!='complete'", (kb_id,)).fetchone():
                raise RegistryConflict('Incomplete cleanup reserves this KB ID')
        repo = CoreRepositories(db)
        if require_new and any(row[0].casefold() == kb_id.casefold() for row in
                              db.execute('SELECT kb_id FROM knowledge_bases')):
            raise RegistryConflict('KB ID already exists, or differs from an existing one only in letter case')
        existing = db.execute('SELECT * FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()
        if existing is None:
            if target.exists():
                raise RegistryConflict('Unregistered KB asset directory already exists; inspect manually')
            repo.create_knowledge_base(KnowledgeBase(kb_id=kb_id, name=name, status='active', config_revision='1'))
            store._directory(target)
            result = 'created'
        else:
            expected = KnowledgeBase(kb_id=kb_id, name=name, status='active', config_revision='1')
            if repo.get_knowledge_base(kb_id) != expected:
                raise RegistryConflict('KB identity already exists with different metadata')
            if not target.is_dir():
                raise RegistryConflict('Existing KB asset directory is missing; inspect manually')
            store._safe(target)
            result = 'exists'
        db.commit()
        return {'status': result, 'kb_id': kb_id, 'declared_type': kb_type,
                'type_persisted': False, 'registry_path': str(registry.path),
                'asset_root': str(store.root), 'kb_asset_directory': str(target),
                'namespace': binding['namespace'], 'published': False if result == 'created' else None,
                'publication_path_error': publication_path_error,
                'test_backup_path_warning': test_backup_path_warning}


def list_kbs(registry, store, kb_id=None, *, mode='production'):
    if kb_id is not None:
        _id(kb_id)
    with registry.connection() as db:
        db.execute('BEGIN')  # Effective and historical counts share one snapshot.
        binding = _binding(db, store, mode=mode)
        rows = db.execute('SELECT k.*,h.active_publication_id,h.revision AS head_revision, '
                          '(SELECT count(*) FROM documents d WHERE d.kb_id=k.kb_id) AS documents '
                          'FROM knowledge_bases k JOIN kb_heads h ON h.kb_id=k.kb_id '
                          'WHERE (? IS NULL OR k.kb_id=?) ORDER BY k.kb_id', (kb_id, kb_id)).fetchall()
        if kb_id is not None and not rows:
            raise ValueError('KB not found')
        from agentic_rag.registry.repositories import CoreRepositories
        repo = CoreRepositories(db)
        result = []
        for row in rows:
            item = dict(row)
            item['registered_documents'] = item['documents']
            if mode == 'offline-test':
                item['documents'] = db.execute(
                    'SELECT count(*) FROM current_documents WHERE kb_id=?',
                    (item['kb_id'],)).fetchone()[0]
            else:
                item['documents'] = len(repo.list_effective_documents(item['kb_id']))
            result.append(item)
        return {'registry_path': str(registry.path), 'asset_root': str(store.root),
                'namespace': binding['namespace'], 'knowledge_bases': result}


def _check_catalog_unbound(kb_id):
    """Reject a KB in the configured query catalog, if one exists."""
    from agentic_rag.config import runtime_value
    from agentic_rag.kb_catalog import DEFAULT_CATALOG, load_catalog, trusted_config_path
    configured = runtime_value('RAG_KB_CATALOG')
    path = trusted_config_path(configured or DEFAULT_CATALOG)
    if not path.exists() and not configured:
        return
    if kb_id in load_catalog(path):
        raise ValueError('KB is referenced by the configured query catalog')


def delete_empty_kb(registry, store, *, kb_id, confirm, mode='production'):
    """Delete only an unreferenced V4 KB; restore the exact Head guard in the transaction.

    A single trusted filesystem writer is required: SQLite cannot lock asset files
    or configuration. Directory removal follows commit and is non-recursive.
    """
    from agentic_rag.assets.store import AssetPathError

    _id(kb_id)
    if confirm != kb_id:
        raise ValueError('Confirmation must exactly match KB ID')
    if registry.path.parent != store.root:
        raise ValueError('Registry and AssetStore must share a root')
    _check_catalog_unbound(kb_id)
    directory = store._safe(store.root / store._kb(kb_id))
    expected_trigger = next(sql for sql in V2 if sql.startswith('CREATE TRIGGER preserve_kb_head '))
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        migrations.check_current(db)
        _binding(db, store, mode=mode)
        if db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone() is None:
            raise ValueError('KB not found')
        head = db.execute('SELECT active_publication_id, revision FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
        if head is None or head['active_publication_id'] is not None or head['revision'] != 0:
            raise ValueError('KB Head is not empty')
        # Inspect every V4 table with a KB scope, including workflow and session
        # history. Foreign keys remain enabled for all remaining references.
        tables = db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()
        for row in tables:
            table = row['name']
            if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', table):
                raise ValueError('Unexpected Registry table name')
            if table in ('knowledge_bases', 'kb_heads'):
                continue
            columns = db.execute(f'PRAGMA table_info("{table}")').fetchall()
            if any(column['name'] == 'kb_id' for column in columns):
                if db.execute(f'SELECT 1 FROM "{table}" WHERE kb_id=? LIMIT 1', (kb_id,)).fetchone():
                    raise ValueError(f'KB has associated {table} records')
        store._safe(directory)
        if not directory.is_dir() or any(directory.iterdir()):
            raise ValueError('KB asset directory is missing or not empty')
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='preserve_kb_head'").fetchone()
        if trigger is None or trigger['sql'] != expected_trigger:
            raise ValueError('KB Head guard is missing or differs from the V4 definition')
        # SQLite DDL is transactional; BEGIN IMMEDIATE serializes other writers.
        db.execute('DROP TRIGGER preserve_kb_head')
        db.execute('DELETE FROM kb_heads WHERE kb_id=?', (kb_id,))
        db.execute('DELETE FROM knowledge_bases WHERE kb_id=?', (kb_id,))
        db.execute(expected_trigger)
        db.commit()
    # Never recursively remove files. If this fails the committed deletion is
    # reported accurately and the empty or newly nonempty directory remains.
    removed = False
    try:
        store._safe(directory)
        directory.rmdir()
        removed = True
    except (OSError, AssetPathError):
        pass
    return {'status': 'deleted', 'kb_id': kb_id, 'registry_path': str(registry.path),
            'kb_asset_directory': str(directory), 'asset_directory_removed': removed}
