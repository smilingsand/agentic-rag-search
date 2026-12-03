"""Scoped synthetic Registry maintenance; rehearsal rolls back by default."""
import json
import re

from agentic_rag.config import checked_local_path
from agentic_rag.storage_paths import PROJECT_ROOT
from . import migrations, pending_preparation_schema, pending_publication_schema
from . import offline_drop_gate, drop_inventory

_TARGET_TABLES = (
    'session_operations', 'query_sessions', 'offline_drop_gates', 'pending_publications',
    'change_items', 'change_sets', 'activation_operations', 'candidate_deletions',
    'publication_lifecycle', 'kb_heads', 'publication_units', 'publication_derived_assets',
    'publication_entries', 'publication_validations', 'production_workflows', 'publications',
    'index_generations', 'index_definitions', 'document_relations', 'retrieval_units',
    'derived_assets', 'processing_revisions', 'document_versions', 'assets', 'documents',
    'knowledge_bases',
)


def _expected_schema(include_cleanup=False, include_b1=False, include_b2=False, include_b3=False, include_maintenance=False, include_inventory=True, include_aux=False, include_admission=False):
    tables, triggers, aux = {}, {}, {}
    steps = (*migrations._V1, *migrations._V2, *migrations._V3, *migrations._V4,
             *migrations._V5, *migrations._V6, *pending_preparation_schema._STEPS,
             *pending_publication_schema._STEPS, *offline_drop_gate._OBJECTS)
    if include_inventory:
        steps += drop_inventory._OBJECTS
    if include_cleanup:
        from .offline_cleanup import _OBJECTS as cleanup_objects
        steps += cleanup_objects
    if include_b1:
        from .source_roots import _OBJECTS as root_objects
        steps += root_objects
    if include_b2:
        from .link_snapshots import _OBJECTS as objects
        steps += objects
    if include_b3:
        from .version_roots import _OBJECTS as objects
        steps += objects
    if include_maintenance:
        from .session_maintenance import _OBJECTS as objects
        steps += objects
    if include_admission:
        from .maintenance_admission import _OBJECTS as objects
        steps += objects
    for sql in steps:
        create = re.match(r'CREATE (TABLE|TRIGGER) ([A-Za-z_][A-Za-z0-9_]*)\b', sql, re.I)
        drop = re.match(r'DROP TRIGGER ([A-Za-z_][A-Za-z0-9_]*)\b', sql, re.I)
        if create:
            (tables if create[1].upper() == 'TABLE' else triggers)[create[2]] = sql
        elif drop:
            triggers.pop(drop[1], None)
        extra = re.match(r'CREATE (?:UNIQUE )?(INDEX|VIEW) ([A-Za-z_][A-Za-z0-9_]*)\b', sql, re.I)
        remove = re.match(r'DROP (INDEX|VIEW) ([A-Za-z_][A-Za-z0-9_]*)\b', sql, re.I)
        if extra:
            aux[(extra[1].lower(), extra[2])] = sql
        elif remove:
            aux.pop((remove[1].lower(), remove[2]), None)
    return (tables, triggers, aux) if include_aux else (tables, triggers)


def _checked_b_extensions(db, kb_id):
    """Verify optional B schema and selected identities, with no schema changes."""
    from . import source_roots, link_snapshots, version_roots, session_maintenance
    from agentic_rag.publication.manifest import canonical, digest
    modules = (source_roots, link_snapshots, version_roots, session_maintenance)
    present = [bool(module._definitions(db)) for module in modules]
    for module, exists in zip(modules, present):
        if exists:
            module.verify(db)
    if present[3] and db.execute('SELECT 1 FROM b3_maintenance WHERE kb_id=?', (kb_id,)).fetchone():
        raise ValueError('Active maintenance marker blocks disposal')
    if present[1]:
        for row in db.execute('SELECT publication_id,manifest_sha256,payload_json,payload_sha256 FROM b2_link_snapshots WHERE kb_id=?', (kb_id,)):
            raw = row['payload_json'].encode('utf-8')
            payload = json.loads(raw)
            if (not isinstance(payload, dict) or payload.get('revision') != 1 or canonical(payload) != raw or digest(raw) != row['payload_sha256']
                    or payload.get('kb_id') != kb_id or payload.get('publication_id') != row['publication_id']
                    or payload.get('manifest_sha256') != row['manifest_sha256']):
                raise ValueError('B2 snapshot identity or digest differs')
    if present[2]:
        bad = db.execute("""SELECT 1 FROM b3_version_roots p
            LEFT JOIN b1_source_roots r ON r.kb_id=p.kb_id AND r.root_id=p.root_id
            LEFT JOIN documents d ON d.kb_id=p.kb_id AND d.document_id=p.document_id
            LEFT JOIN document_versions v ON v.kb_id=p.kb_id AND v.document_id=p.document_id AND v.version_id=p.version_id
            WHERE p.kb_id=? AND (r.root_id IS NULL OR d.document_id IS NULL OR v.version_id IS NULL
                OR d.source_locator!=p.source_locator OR v.source_sha256!=p.source_sha256) LIMIT 1""", (kb_id,)).fetchone()
        if bad:
            raise ValueError('B3 version root provenance differs')
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Existing foreign key violation')
    return tuple(present)


def _preflight_b_drop(db, kb_id, store):
    """Preflight only the supported external-root synthetic subset before closing admission."""
    migrations.check_current(db)
    env = db.execute('SELECT mode,store_root FROM publication_environment WHERE singleton=1').fetchone()
    if env is None or env['mode'] != 'offline-test' or env['store_root'] != str(store.root):
        raise ValueError('Offline environment differs')
    present = _checked_b_extensions(db, kb_id)
    from . import maintenance_admission
    has_admission = bool(maintenance_admission._definitions(db))
    if has_admission:
        maintenance_admission.verify(db)
    if present[0]:
        target_dir = store._safe(store.root / store._kb(kb_id))
        from .source_roots import bound_root
        for row in db.execute('SELECT kb_id,root_id FROM b1_source_roots'):
            root = bound_root(db, row['kb_id'], row['root_id'])
            if root.is_relative_to(target_dir) or target_dir.is_relative_to(root):
                owned = store._safe(target_dir / 'compact_source')
                if row['kb_id'] != kb_id or root != owned:
                    raise ValueError('Source root overlaps target asset directory')
                import os
                import stat
                from pathlib import Path
                from agentic_rag.publication.manifest import digest
                from .offline_cleanup import verified_compact_source_files
                observed = []
                def fail_walk(exc):
                    raise ValueError('Cannot inspect Compact source') from exc
                for directory, dirs, files in os.walk(root, followlinks=False, onerror=fail_walk):
                    directory = store._safe(Path(directory))
                    for name in dirs:
                        child = store._safe(directory / name)
                        if not stat.S_ISDIR(child.lstat().st_mode):
                            raise ValueError('Invalid Compact directory')
                    for name in files:
                        child = store._safe(directory / name)
                        before = child.lstat()
                        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                            raise ValueError('Invalid Compact file')
                        data = store._read_file(child, limit=store.max_asset_bytes)
                        after = child.lstat()
                        if (before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns) != (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns):
                            raise ValueError('Compact file changed during inventory')
                        observed.append({'storage_ref':child.relative_to(store.root).as_posix(),'sha256':digest(data)})
                verified_compact_source_files(db, store, kb_id, observed)
    tables, triggers, aux = _expected_schema(include_cleanup=bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_cleanup_schema'").fetchone()),
        include_b1=present[0], include_b2=present[1], include_b3=present[2], include_maintenance=present[3],
        include_inventory=bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_inventory_schema'").fetchone()),
        include_aux=True, include_admission=has_admission)
    actual_tables = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
    actual_triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    actual_aux = {(r[0], r[1]):r[2] for r in db.execute("SELECT type,name,sql FROM sqlite_master WHERE type IN ('index','view') AND sql IS NOT NULL")}
    if (actual_tables, actual_triggers, actual_aux) != (tables, triggers, aux):
        raise ValueError('Unknown Registry table, index, view or trigger definitions')
    return present


def _delete_scoped(db, kb_id, targets, *, _fault=None):
    """Delete already-inventoried rows inside the caller's verified transaction."""
    target_triggers = []
    for row in db.execute("SELECT name,tbl_name,sql FROM sqlite_master WHERE type='trigger'"):
        if row['tbl_name'] in targets and re.search(r'\b(?:BEFORE|AFTER|INSTEAD OF)\s+DELETE\s+ON\b', row['sql'], re.I):
            target_triggers.append((row['name'], row['sql']))
    for name, _ in target_triggers:
        db.execute('DROP TRIGGER "' + name + '"')
    if _fault:
        _fault('after_trigger_removal')
    db.execute('PRAGMA defer_foreign_keys=ON')
    deleted = {}
    for table in targets:
        if table == 'session_operations':
            cur = db.execute('DELETE FROM session_operations WHERE session_id IN (SELECT session_id FROM query_sessions WHERE kb_id=?)', (kb_id,))
        else:
            cur = db.execute('DELETE FROM "' + table + '" WHERE kb_id=?', (kb_id,))
        if cur.rowcount:
            deleted[table] = cur.rowcount
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('Remaining Registry references target KB')
    if _fault:
        _fault('after_scoped_delete')
    for _, sql in target_triggers:
        db.execute(sql)
    if _fault:
        _fault('after_trigger_restore')
    return deleted, len(target_triggers)


def rehearse(workflow, kb_id, task_id, *, _fault=None, _commit=False, _owner_credential=None):
    """Rehearse by default; commit only with an existing validated cleanup plan.

    External resources are handled separately by the offline cleanup executor.
    """
    from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
    from agentic_rag.offline_cli import PersistentFakeIndex, _marker
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    if type(workflow) is not PendingPublicationWorkflow or type(workflow.backend) is not OfflineGenerationVerifier or type(workflow.backend.io) is not PersistentFakeIndex:
        raise ValueError('Exact synthetic offline workflow and Fake Index required')
    workflow.prep.pending._check_offline_paths()
    registry, store = workflow.pub.registry, workflow.pub.store
    _marker(store.root)
    if workflow.backend.io.root != store.root or workflow.backend.store is not store:
        raise ValueError('Synthetic backend binding differs from AssetStore')
    checked_local_path(PROJECT_ROOT / 'codex', registry.path)
    checked_local_path(PROJECT_ROOT / 'codex', store.root)
    if registry.path.parent != store.root or workflow.pub._mode != 'offline-test':
        raise ValueError('Synthetic offline Registry and AssetStore required')
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            migrations.check_current(db)
            env = db.execute('SELECT mode,store_root FROM publication_environment WHERE singleton=1').fetchone()
            if env is None or env['mode'] != 'offline-test' or env['store_root'] != str(store.root):
                raise ValueError('Offline environment mismatch')
            if db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
                raise ValueError('Foreign keys must remain enabled')
            offline_drop_gate.verify(db)
            if not pending_preparation_schema.preparation_enabled(db):
                raise ValueError('Preparation extension is required')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_publication_migration'").fetchone():
                raise ValueError('Publication extension is required')
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_inventory_snapshots'").fetchone():
                raise ValueError('Existing inventory is required')
            drop_inventory._ensure(db)
            row = db.execute('SELECT task_id FROM offline_drop_gates WHERE kb_id=?', (kb_id,)).fetchone()
            if row is None or row[0] != task_id:
                raise ValueError('Exact drop task is required')
            inventory = db.execute('SELECT snapshot_json,snapshot_sha256 FROM synthetic_inventory_snapshots WHERE task_id=? AND kb_id=?', (task_id, kb_id)).fetchone()
            if inventory is None:
                raise ValueError('Matching inventory is required')
            from agentic_rag.publication.manifest import digest
            if digest(inventory['snapshot_json'].encode('utf-8')) != inventory['snapshot_sha256']:
                raise ValueError('Inventory digest differs')
            snapshot = json.loads(inventory['snapshot_json'])
            from . import maintenance_admission
            has_admission = bool(maintenance_admission._definitions(db))
            if has_admission:
                from .offline_cleanup import _verify_supervised_receipt
                _verify_supervised_receipt(db, kb_id, {'snapshot':snapshot}, _owner_credential, planned=True)
            head = db.execute('SELECT active_publication_id,revision FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
            if snapshot.get('kb_id') != kb_id or snapshot.get('task_id') != task_id or head is None or snapshot.get('head') != dict(head):
                raise ValueError('Inventory identity or HEAD changed')
            if db.execute("SELECT 1 FROM query_sessions WHERE kb_id=? AND state='active'", (kb_id,)).fetchone():
                raise ValueError('Active sessions block rehearsal')
            if db.execute("SELECT 1 FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired')", (kb_id,)).fetchone():
                raise ValueError('Unsettled changesets block rehearsal')
            if db.execute("SELECT 1 FROM pending_publications WHERE kb_id=? AND stage NOT IN ('activated','conflict')", (kb_id,)).fetchone():
                raise ValueError('Incomplete publication blocks rehearsal')
            if db.execute('SELECT 1 FROM production_workflows WHERE kb_id=?', (kb_id,)).fetchone():
                raise ValueError('Legacy workflow blocks rehearsal')
            has_cleanup = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_cleanup_schema'").fetchone())
            if _commit:
                from .offline_cleanup import get as get_cleanup
                if not has_cleanup:
                    raise ValueError('Durable cleanup plan is required')
                plan = get_cleanup(db, kb_id, task_id, _owner_credential=_owner_credential)
                if plan is None or plan['state'] != 'planned' or plan['snapshot_sha256'] != inventory['snapshot_sha256']:
                    raise ValueError('Exact planned cleanup is required')
                target_prefix = store._kb(kb_id) + '/'
                if db.execute('SELECT 1 FROM assets WHERE kb_id!=? AND substr(storage_ref,1,?)=? LIMIT 1',
                              (kb_id,len(target_prefix),target_prefix)).fetchone():
                    raise ValueError('Other KB references target asset directory')
            has_b1, has_b2, has_b3, has_maintenance = _checked_b_extensions(db, kb_id)
            if has_b2 or has_b3 or has_maintenance:
                _preflight_b_drop(db, kb_id, store)
            extras = tuple(name for present, name in ((has_b3, 'b3_version_roots'), (has_b2, 'b2_link_snapshots'), (has_maintenance, 'b3_maintenance')) if present)
            targets = extras + ((*_TARGET_TABLES[:-1], 'b1_source_roots', _TARGET_TABLES[-1]) if has_b1 else _TARGET_TABLES)
            if has_admission:
                targets = ('b3_admission_leases', 'b3_admission_gate') + targets
            expected_tables, expected_triggers, expected_aux = _expected_schema(
                include_cleanup=has_cleanup, include_b1=has_b1, include_b2=has_b2,
                include_b3=has_b3, include_maintenance=has_maintenance, include_aux=True,
                include_admission=has_admission)
            before = [tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            tables = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"))
            triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            aux = {(r[0], r[1]):r[2] for r in db.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE type IN ('index','view') AND sql IS NOT NULL")}
            if tables != expected_tables or triggers != expected_triggers or aux != expected_aux:
                raise ValueError('Unknown Registry table, index, view or trigger definitions')
            objects, _, receipts = drop_inventory.scoped_registry_keys(db, kb_id)
            def keyset(rows):
                return sorted(json.dumps(row, sort_keys=True, separators=(',', ':')) for row in rows)
            frozen = snapshot.get('registry_primary_keys')
            if not isinstance(frozen, dict) or set(objects) != set(frozen) or any(keyset(objects[name]) != keyset(frozen[name]) for name in objects) or receipts != snapshot.get('session_operation_ids'):
                raise ValueError('Registry objects changed since inventory')
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('Existing foreign key violation')
            deleted, restored_count = _delete_scoped(db, kb_id, targets, _fault=_fault)
            after = [tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            if before != after or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
                raise ValueError('Registry schema or foreign keys changed')
            migrations.check_current(db)
            pending_preparation_schema.preparation_enabled(db)
            if has_admission:
                maintenance_admission.verify(db)
            if _commit:
                changed = db.execute("UPDATE synthetic_cleanup_plans SET state='registry_deleted' WHERE task_id=? AND kb_key=? AND state='planned'", (task_id,kb_id))
                if changed.rowcount != 1:
                    raise ValueError('Cleanup state changed')
                db.commit()
                return {'status': 'registry_deleted', 'kb_id': kb_id, 'task_id': task_id, 'deleted_rows': deleted}
            return {'status': 'rolled_back_rehearsal', 'kb_id': kb_id, 'task_id': task_id,
                    'simulated_rows': deleted, 'triggers_restored': restored_count,
                    'physical_drop': False, 'blockers': ['inflight_operations_not_verified',
                        'rehearsal_does_not_clean_resources']}
        finally:
            if db.in_transaction:
                db.rollback()



def rehearse_admission_scoped_cleanup(pub, kb_id, token, *, _fault=None):
    """Rollback-only proof of scoped admission cleanup, never a Drop permit."""
    from . import maintenance_admission, instance_lock
    maintenance_admission._scope(pub)
    root = pub.store.root
    if not (root / instance_lock.BINDING).is_file():
        raise ValueError('Admission cleanup rehearsal requires a bound instance')
    instance_lock.require(root)
    if not isinstance(token, dict) or set(token) != {'kb_id', 'epoch', 'owner_id'} or token['kb_id'] != kb_id:
        raise ValueError('Admission owner or epoch differs')
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        try:
            migrations.check_current(db)
            if not db.execute('PRAGMA foreign_keys').fetchone()[0]:
                raise ValueError('Foreign keys required')
            maintenance_admission.verify(db)
            gate = db.execute('SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id=?', (kb_id,)).fetchone()
            if gate is None or tuple(gate) != (token['epoch'], token['owner_id'], 1):
                raise ValueError('Admission owner or epoch differs')
            if db.execute('SELECT 1 FROM b3_admission_leases WHERE kb_id=?', (kb_id,)).fetchone():
                raise ValueError('Admission leases have not drained')
            if db.execute("SELECT 1 FROM query_sessions WHERE kb_id=? AND state='active'", (kb_id,)).fetchone():
                raise ValueError('Active sessions have not drained')
            if db.execute("SELECT 1 FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired')", (kb_id,)).fetchone():
                raise ValueError('Pending changes have not drained')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pending_publications'").fetchone():
                if db.execute("SELECT 1 FROM pending_publications WHERE kb_id=? AND stage NOT IN ('activated','conflict')", (kb_id,)).fetchone():
                    raise ValueError('Pending publication has not drained')
            if db.execute('SELECT 1 FROM production_workflows WHERE kb_id=?', (kb_id,)).fetchone():
                raise ValueError('Legacy workflows have not drained')
            before = [tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            other_gates = [tuple(r) for r in db.execute('SELECT * FROM b3_admission_gate WHERE kb_id!=? ORDER BY kb_id', (kb_id,))]
            deleted, restored = _delete_scoped(db, kb_id, ('b3_admission_gate',), _fault=_fault)
            if deleted != {'b3_admission_gate':1}:
                raise ValueError('Admission scoped row changed')
            if [tuple(r) for r in db.execute('SELECT * FROM b3_admission_gate WHERE kb_id!=? ORDER BY kb_id', (kb_id,))] != other_gates:
                raise ValueError('Other KB admission changed')
            maintenance_admission.verify(db)
            after = [tuple(r) for r in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            if before != after:
                raise ValueError('Registry schema changed')
            return {'status':'rolled_back_rehearsal', 'kb_id':kb_id, 'simulated_rows':deleted,
                    'triggers_restored':restored, 'physical_drop':False, 'destructive_ready':False}
        finally:
            db.rollback()
