"""Fail closed before offline disposal admission for unsupported B3 assets."""
import pytest

from agentic_rag.offline_rooted_compact import compact_rooted_b
from agentic_rag.registry import offline_drop_gate
from agentic_rag.registry.migrations import RegistrySchemaError
from test_b3b2_compact_rooted import b_workflow
from test_b3b2_compact_mixed import make_mixed


def test_mixed_compact_drop_refused_before_gate(b_workflow, tmp_path):
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'activated'
    heads = {kb: workflow.pub.get_head(kb) for kb in ('c', 'copy', 'other')}
    manifest = workflow.pub.get_manifest('copy', heads['copy'].active_publication_id)
    assert manifest.format == 'arp-publication-v2'
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        with pytest.raises(RegistrySchemaError, match='B3 version roots'):
            offline_drop_gate.close(db, 'copy')
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='copy'").fetchone()[0] == 0
        db.commit()
    assert {kb: workflow.pub.get_head(kb) for kb in heads} == heads
    assert workflow.pub.get_manifest('copy', heads['copy'].active_publication_id) == manifest
    assert (workflow.pub.store.root / workflow.pub.store._kb('copy') / 'compact_source').is_dir()


def test_unknown_b3_trigger_rejected_before_gate(b_workflow):
    workflow, _, _ = b_workflow
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        db.execute('CREATE TRIGGER unexpected_b3 BEFORE DELETE ON b3_version_roots BEGIN SELECT 1; END')
        with pytest.raises(RegistrySchemaError, match='Unknown version root definitions'):
            offline_drop_gate.close(db, 'c')
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='c'").fetchone()[0] == 0
        db.rollback()


def test_maintenance_only_rejected_before_gate(wf):
    from agentic_rag.registry import session_maintenance
    from agentic_rag.sessions import SessionService
    service = SessionService.for_offline_tests(wf.pub.registry, wf.pub.store, wf.backend)
    with wf.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        session_maintenance.install(db, service)
        offline_drop_gate.install(db)
        with pytest.raises(RegistrySchemaError, match='B3 maintenance'):
            offline_drop_gate.close(db, 'c')
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='c'").fetchone()[0] == 0
        db.commit()


from test_r2a3_pending_publication import wf
from test_m2_a_publication import platform, forbid_network


def test_existing_immutable_extensions_block_target_deletion(b_workflow):
    import sqlite3
    from agentic_rag.registry.link_snapshots import analyze_current
    from agentic_rag.registry import source_roots, link_snapshots, version_roots

    workflow, _, _ = b_workflow
    before = workflow.pub.get_head('c')
    analyze_current(workflow.pub, 'c')
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        source_roots.verify(db)
        link_snapshots.verify(db)
        version_roots.verify(db)
        tables = ('b3_version_roots', 'b2_link_snapshots', 'b1_source_roots')
        counts = {table: db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=?', ('c',)).fetchone()[0] for table in tables}
        assert all(counts.values())
        for table, message in (('b3_version_roots', 'version root is immutable'),
                               ('b2_link_snapshots', 'link snapshot is immutable'),
                               ('b1_source_roots', 'source root binding is immutable')):
            with pytest.raises(sqlite3.IntegrityError, match=message):
                db.execute(f'DELETE FROM {table} WHERE kb_id=?', ('c',))
        assert {table: db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=?', ('c',)).fetchone()[0] for table in tables} == counts
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        db.rollback()
    assert workflow.pub.get_head('c') == before


def test_existing_scoped_deletion_rolls_back_b_extensions(b_workflow):
    from agentic_rag.registry.link_snapshots import analyze_current
    from agentic_rag.registry import source_roots, link_snapshots, version_roots
    from agentic_rag.registry.offline_disposal_rehearsal import _delete_scoped
    workflow, _, _ = b_workflow
    analyze_current(workflow.pub, 'c')
    tables = ('b3_version_roots', 'b2_link_snapshots', 'b1_source_roots')
    head = workflow.pub.get_head('c')
    with workflow.pub.registry.connection() as db:
        before = [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
        for injected in (True, False):
            db.execute('BEGIN IMMEDIATE')
            source_roots.verify(db)
            link_snapshots.verify(db)
            version_roots.verify(db)
            counts = {table:db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=?', ('c',)).fetchone()[0] for table in tables}
            assert all(counts.values())
            def fault(stage):
                if injected and stage == 'after_scoped_delete':
                    raise RuntimeError('synthetic interruption')
            if injected:
                with pytest.raises(RuntimeError, match='synthetic interruption'):
                    _delete_scoped(db, 'c', tables, _fault=fault)
            else:
                deleted, restored = _delete_scoped(db, 'c', tables, _fault=fault)
                assert deleted == counts
                assert restored >= 3
                assert [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")] == before
                source_roots.verify(db)
                link_snapshots.verify(db)
                version_roots.verify(db)
            db.rollback()
            assert [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")] == before
            assert {table:db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=?', ('c',)).fetchone()[0] for table in tables} == counts
            assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
    assert workflow.pub.get_head('c') == head


def test_c_offline_full_drop_uses_refactored_transaction(offline_cli):
    import sqlite3
    from agentic_rag.offline_cli import execute_drop
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    source = parent / 'article.md'
    source.write_bytes(b'# synthetic article')
    assert run('insert', '--kb', 'old', '--file', str(source))['status'] == 'activated'
    assert execute_drop(str(root), 'old', 'old')['status'] == 'deleted'
    with sqlite3.connect(root / 'registry.sqlite3') as db:
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='old'").fetchone()[0] == 0
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute("SELECT count(*) FROM synthetic_cleanup_plans WHERE kb_key='old' AND state='complete'").fetchone()[0] == 1


from test_r2a6_subprocess_cli import offline_cli


def test_compact_copy_inventory_requires_pinned_owned_files(b_workflow, tmp_path):
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.offline_cleanup import verified_compact_source_files
    workflow, root, _ = b_workflow
    make_mixed(workflow, 'c', root, tmp_path)
    assert compact_rooted_b(workflow, 'c', 'copy')['status'] == 'activated'
    store = workflow.pub.store
    target_root = store.root / store._kb('copy') / 'compact_source'
    files = [p for p in target_root.rglob('*') if p.is_file()]
    observed = [{'storage_ref':p.relative_to(store.root).as_posix(), 'sha256':digest(p.read_bytes())} for p in files]
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN')
        accepted = verified_compact_source_files(db, store, 'copy', observed)
        assert set(accepted) == {row['storage_ref'] for row in observed}
        altered = [dict(row) for row in observed]
        altered[0]['sha256'] = '0' * 64
        with pytest.raises(ValueError, match='Compact files differ'):
            verified_compact_source_files(db, store, 'copy', altered)
        with pytest.raises(ValueError, match='Compact files differ'):
            verified_compact_source_files(db, store, 'copy', observed[:-1])
        extra = observed + [{'storage_ref':target_root.relative_to(store.root).as_posix() + '/unexpected.md', 'sha256':'0'*64}]
        with pytest.raises(ValueError, match='Compact files differ'):
            verified_compact_source_files(db, store, 'copy', extra)
        db.rollback()


def test_mixed_old_kb_full_drop_keeps_compact_and_external_root(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('x')
    import json
    import sqlite3
    from agentic_rag.offline_cli import initialize, workflow as offline_workflow, execute_drop
    from agentic_rag.kb_lifecycle import create_kb, rename_kb, resolve_kb_name
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.link_snapshots import analyze_current
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    from test_b3b2_compact_mixed import publish

    storage = tmp_path / 'db'
    initialize(str(storage))
    base = offline_workflow(str(storage))
    for kb in ('old', 'other'):
        create_kb(base.pub.registry, base.pub.store, kb_id=kb, require_new=True, mode='offline-test', name=kb)
    workflow = PendingPublicationWorkflow(base.prep, experimental_relations=True)
    root = tmp_path / 'external'
    (root / 'nested').mkdir(parents=True)
    contents = {'index.html':b'<a href="nested/page.md">next</a><a href="flat.md">C</a>',
                'nested/page.md':b'# page\n[home](../index.html)'}
    for name, data in contents.items():
        (root / name).write_bytes(data)
    changes = [{'action':'insert','name':name,'source_sha256':digest(data),
                'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in contents.items()]
    publish(workflow, 'old', changes, {name:root/name for name in contents}, root)
    flat = tmp_path / 'flat.md'
    flat.write_bytes(b'# independent C')
    publish(workflow, 'old', [{'action':'insert','name':'flat.md','source_sha256':digest(flat.read_bytes()),
                               'processing_profile':'markdown'}], {'flat.md':flat})
    analyze_current(workflow.pub, 'old')
    result = compact_rooted_b(workflow, 'old', 'new')
    assert result['status'] == 'activated', result
    old_head = workflow.pub.get_head('old')
    new_head = workflow.pub.get_head('new')
    new_manifest = workflow.pub.get_manifest('new', new_head.active_publication_id)
    copied_page = workflow.pub.store.root / workflow.pub.store._kb('new') / 'compact_source' / 'nested' / 'page.md'
    original_copy = copied_page.read_bytes()
    copied_page.write_bytes(b'tampered')
    try:
        with workflow.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            with pytest.raises(ValueError, match='Compact files differ'):
                offline_drop_gate.close(db, 'new', _b_store=workflow.pub.store)
            assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='new'").fetchone()[0] == 0
            db.rollback()
    finally:
        copied_page.write_bytes(original_copy)
    rename_kb(workflow.pub.registry, workflow.pub.store, kb_id='old', name='retired', mode='offline-test')
    rename_kb(workflow.pub.registry, workflow.pub.store, kb_id='new', name='old', mode='offline-test')
    assert resolve_kb_name(workflow.pub.registry, workflow.pub.store, 'old', mode='offline-test') == 'new'
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    pinned = QueryApplication.open(sessions, kb_id='new')
    new_docs = {entry.document.source_locator:entry.document.document_id for entry in new_manifest.entries}
    assert '# independent C' in pinned.execute({'action':'read','document_id':new_docs['flat.md']}).text
    old_session = QueryApplication.open(sessions, kb_id='old')
    blocked = execute_drop(str(storage), 'old', 'old', _b_aware=True)
    assert blocked['status'] == 'blocked' and 'active_sessions' in blocked['blockers']
    assert workflow.pub.get_head('old') == old_head
    old_session.close()
    with workflow.pub.registry.connection() as db:
        original_triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    def interrupt(stage):
        if stage == 'after_registry_commit':
            raise RuntimeError('synthetic interruption after commit')
    first = execute_drop(str(storage), 'old', 'old', _b_aware=True, _fault=interrupt)
    assert first['status'] == 'partial', first
    assert (workflow.pub.store.root / workflow.pub.store._kb('old')).is_dir()
    assert '# independent C' in pinned.execute({'action':'read','document_id':new_docs['flat.md']}).text
    outcome = execute_drop(str(storage), 'old', 'old', _b_aware=True)
    assert outcome['status'] == 'deleted' and outcome['task_id'] == first['task_id'], outcome
    with workflow.pub.registry.connection() as db:
        restored = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        assert all(restored.get(name) == sql for name, sql in original_triggers.items())
    assert workflow.pub.get_head('new') == new_head
    assert workflow.pub.get_manifest('new', new_head.active_publication_id) == new_manifest
    assert '# independent C' in pinned.execute({'action':'read','document_id':new_docs['flat.md']}).text
    assert resolve_kb_name(workflow.pub.registry, workflow.pub.store, 'old', mode='offline-test') == 'new'
    assert all((root / name).read_bytes() == data for name,data in contents.items())
    assert not (workflow.pub.store.root / workflow.pub.store._kb('old')).exists()
    with workflow.pub.registry.connection() as db:
        for table in ('knowledge_bases','documents','document_versions','publications','b1_source_roots','b2_link_snapshots','b3_version_roots'):
            assert db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=?', ('old',)).fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('new','other')").fetchone()[0] == 2
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute("SELECT state FROM synthetic_cleanup_plans WHERE kb_key='old'").fetchone()[0] == 'complete'
    with sqlite3.connect(storage/'fake-index.sqlite3') as db:
        targets = [json.loads(r[0])['kb_id'] for r in db.execute('SELECT target FROM fake_indices')]
        assert 'old' not in targets and 'new' in targets
    assert old_head.active_publication_id != new_head.active_publication_id
    pinned.close()


def test_b_aware_drop_rejects_schema_tampering_before_gate(b_workflow):
    workflow, _, _ = b_workflow
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        db.execute('CREATE TRIGGER foreign_extra BEFORE DELETE ON b3_version_roots BEGIN SELECT 1; END')
        with pytest.raises(RegistrySchemaError, match='Unknown version root definitions'):
            offline_drop_gate.close(db, 'c', _b_store=workflow.pub.store)
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='c'").fetchone()[0] == 0
        db.rollback()


def test_b_aware_drop_rejects_unknown_index_before_gate(b_workflow):
    workflow, _, _ = b_workflow
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        db.execute('CREATE INDEX unexpected_extra ON b3_version_roots(kb_id)')
        with pytest.raises(ValueError, match='Unknown Registry table, index, view or trigger definitions'):
            offline_drop_gate.close(db, 'c', _b_store=workflow.pub.store)
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='c'").fetchone()[0] == 0
        db.rollback()


def test_two_compacts_drop_both_old_kbs(tmp_path_factory):
    import json
    import sqlite3
    from agentic_rag.offline_cli import initialize, workflow as offline_workflow, execute_drop
    from agentic_rag.kb_lifecycle import create_kb, rename_kb, resolve_kb_name
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.link_snapshots import analyze_current
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    from test_b3b2_compact_mixed import publish
    parent = tmp_path_factory.mktemp('z')
    storage = parent / 'db'
    initialize(str(storage))
    base = offline_workflow(str(storage))
    for kb in ('old', 'other'):
        create_kb(base.pub.registry, base.pub.store, kb_id=kb, require_new=True, mode='offline-test', name=kb)
    workflow = PendingPublicationWorkflow(base.prep, experimental_relations=True)
    root = parent / 'external'
    (root / 'nested').mkdir(parents=True)
    pages = {'index.html':b'<a href="nested/page.md">next</a><a href="flat.md">C</a>',
             'nested/page.md':b'# rooted page\n[home](../index.html)'}
    for name, data in pages.items():
        (root / name).write_bytes(data)
    publish(workflow, 'old', [{'action':'insert','name':name,'source_sha256':digest(data),
        'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
        {name:root/name for name in pages}, root)
    flat = parent / 'flat.md'
    flat.write_bytes(b'# independent C')
    publish(workflow, 'old', [{'action':'insert','name':'flat.md','source_sha256':digest(flat.read_bytes()),
                               'processing_profile':'markdown'}], {'flat.md':flat})
    analyze_current(workflow.pub, 'old')
    first = compact_rooted_b(workflow, 'old', 'middle')
    assert first['status'] == 'activated', first
    analyze_current(workflow.pub, 'middle')
    second = compact_rooted_b(workflow, 'middle', 'final')
    assert second['status'] == 'activated', second
    final_head = workflow.pub.get_head('final')
    manifest = workflow.pub.get_manifest('final', final_head.active_publication_id)
    assert manifest.format == 'arp-publication-v2' and manifest.relations
    rename_kb(workflow.pub.registry, workflow.pub.store, kb_id='old', name='retired-old', mode='offline-test')
    rename_kb(workflow.pub.registry, workflow.pub.store, kb_id='final', name='old', mode='offline-test')
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    pinned = QueryApplication.open(sessions, kb_id='final')
    doc = next(e.document.document_id for e in manifest.entries if e.document.source_locator == 'flat.md')
    assert '# independent C' in pinned.execute({'action':'read','document_id':doc}).text
    assert execute_drop(str(storage), 'old', 'old', _b_aware=True)['status'] == 'deleted'
    copied = workflow.pub.store.root / workflow.pub.store._kb('middle') / 'compact_source' / 'nested' / 'page.md'
    original = copied.read_bytes()
    copied.write_bytes(b'tampered')
    try:
        with pytest.raises(ValueError, match='Compact files differ'):
            execute_drop(str(storage), 'middle', 'middle', _b_aware=True)
        with workflow.pub.registry.connection() as db:
            assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='middle'").fetchone()[0] == 0
        assert workflow.pub.get_head('middle').active_publication_id is not None
    finally:
        copied.write_bytes(original)
    def interrupt(stage):
        if stage == 'after_registry_commit':
            raise RuntimeError('synthetic interruption')
    partial = execute_drop(str(storage), 'middle', 'middle', _b_aware=True, _fault=interrupt)
    assert partial['status'] == 'partial', partial
    assert copied.is_file()
    result = execute_drop(str(storage), 'middle', 'middle', _b_aware=True)
    assert result['status'] == 'deleted' and result['task_id'] == partial['task_id']
    assert not (workflow.pub.store.root / workflow.pub.store._kb('old')).exists()
    assert not (workflow.pub.store.root / workflow.pub.store._kb('middle')).exists()
    assert all((root / name).read_bytes() == data for name,data in pages.items())
    assert workflow.pub.get_head('final') == final_head
    assert workflow.pub.get_manifest('final', final_head.active_publication_id) == manifest
    assert resolve_kb_name(workflow.pub.registry, workflow.pub.store, 'old', mode='offline-test') == 'final'
    assert '# independent C' in pinned.execute({'action':'read','document_id':doc}).text
    with workflow.pub.registry.connection() as db:
        for table in ('knowledge_bases','documents','document_versions','publications','b1_source_roots','b2_link_snapshots','b3_version_roots'):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE kb_id IN ('old','middle')").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('final','other')").fetchone()[0] == 2
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    with sqlite3.connect(storage/'fake-index.sqlite3') as db:
        targets = [json.loads(r[0])['kb_id'] for r in db.execute('SELECT target FROM fake_indices')]
        assert 'old' not in targets and 'middle' not in targets and 'final' in targets
    pinned.close()


def test_cli_experimental_mixed_compact_drop_and_replay(offline_cli):
    import json
    import sqlite3
    from agentic_rag.offline_cli import workflow as offline_workflow
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    from test_b3b2_compact_mixed import publish
    parent, storage, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    run('new', '--kb', 'other')
    base = offline_workflow(str(storage))
    workflow = PendingPublicationWorkflow(base.prep, experimental_relations=True)
    source = parent / 'site'
    (source / 'nested').mkdir(parents=True)
    pages = {'index.html': b'<a href="nested/page.md">B</a><a href="flat.md">C</a>',
             'nested/page.md': b'# rooted page\n[home](../index.html)'}
    for name, data in pages.items():
        (source/name).write_bytes(data)
    publish(workflow, 'old', [{'action':'insert','name':name,'source_sha256':digest(data),
        'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
        {name:source/name for name in pages}, source)
    assert run('compact','--kb','pure','--source-kb','old','--experimental-b')['status'] == 'activated'
    flat = parent/'flat.md'
    flat.write_bytes(b'# independent C')
    publish(workflow, 'old', [{'action':'insert','name':'flat.md','source_sha256':digest(flat.read_bytes()),
                               'processing_profile':'markdown'}], {'flat.md':flat})
    assert 'Manifest v2' in run('compact','--kb','guarded','--source-kb','old',expected=2)
    first = run('compact','--kb','middle','--source-kb','old','--experimental-b')
    assert first['status'] == 'activated' and first['mode'] == 'offline-test-experimental-b'
    receipt = run('compact','--kb','middle','--change-set',first['change_set_id'],'--experimental-b')
    assert receipt['status'] == 'activated' and receipt['publication_id'] == first['publication_id']
    second = run('compact','--kb','final','--source-kb','middle','--experimental-b')
    assert second['status'] == 'activated'
    run('rename','--kb','old','--kb-name','retired-old')
    run('rename','--kb','final','--kb-name','old')
    assert run('query','--kb-name','old','--text','independent C')['results']
    first_drop = run('drop','--kb','old','--force','--experimental-b')
    assert first_drop['status'] == 'deleted'
    replay = run('drop','--kb','old','--force','--experimental-b','--drop-task',first_drop['task_id'])
    assert replay['status'] == 'deleted' and replay['replayed'] and replay['task_id'] == first_drop['task_id']
    assert 'Exact completed Drop receipt not found' in run('drop','--kb','old','--force','--experimental-b','--drop-task','bad',expected=2)
    assert run('drop','--kb','middle','--force','--experimental-b')['status'] == 'deleted'
    assert run('query','--kb-name','old','--text','independent C')['results']
    assert all((source/name).read_bytes() == data for name,data in pages.items())
    with sqlite3.connect(storage/'registry.sqlite3') as db:
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('old','middle')").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('final','other')").fetchone()[0] == 2
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    with sqlite3.connect(storage/'fake-index.sqlite3') as db:
        targets = [json.loads(row[0])['kb_id'] for row in db.execute('SELECT target FROM fake_indices')]
        assert 'old' not in targets and 'middle' not in targets and 'final' in targets


def test_experimental_b_cli_rejects_nonoffline_before_opening_storage(monkeypatch, capsys):
    from agentic_rag import kb_admin
    def forbidden(*args, **kwargs):
        raise AssertionError('storage must not be opened')
    monkeypatch.setattr(kb_admin, '_admin_targets', forbidden)
    with pytest.raises(SystemExit) as exc:
        kb_admin._legacy_main(['compact','--kb','x','--source-kb','y','--experimental-b'])
    assert exc.value.code == 2
    assert 'only available for offline-test' in capsys.readouterr().err


def test_cli_completed_drop_receipt_rejects_reused_kb_id(offline_cli):
    parent, storage, run = offline_cli
    run('init','--kb','old')
    run('new','--kb','old')
    source = parent / 'a.md'
    source.write_bytes(b'# c document')
    assert run('insert','--kb','old','--file',str(source))['status'] == 'activated'
    receipt = run('drop','--kb','old','--force','--experimental-b')
    assert receipt['status'] == 'deleted'
    replay = run('drop','--kb','old','--force','--experimental-b','--drop-task',receipt['task_id'])
    assert replay['replayed'] and replay['task_id'] == receipt['task_id']
    run('new','--kb','old')
    error = run('drop','--kb','old','--force','--experimental-b','--drop-task',receipt['task_id'],expected=2)
    assert 'absent KB' in error


def test_cli_pure_b_two_compacts_two_drops(offline_cli):
    import json
    import sqlite3
    from agentic_rag.offline_cli import workflow as offline_workflow
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    from agentic_rag.registry.version_roots import lookup
    from test_b3b2_compact_mixed import publish
    parent, storage, run = offline_cli
    run('init','--kb','old')
    run('new','--kb','old')
    run('new','--kb','other')
    base = offline_workflow(str(storage))
    w = PendingPublicationWorkflow(base.prep, experimental_relations=True)
    source = parent/'site'
    (source/'nested').mkdir(parents=True)
    pages = {'index.html':b'<a href="nested/page.md">next</a>',
             'nested/page.md':b'# rooted target\n[home](../index.html)'}
    for name,data in pages.items():
        (source/name).write_bytes(data)
    changes = [{'action':'insert','name':name,'source_sha256':digest(data),
                'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()]
    publish(w, 'old', changes, {name:source/name for name in pages}, source)
    other = parent/'other.md'
    other.write_bytes(b'# independent third KB')
    publish(w, 'other', [{'action':'insert','name':'other.md','source_sha256':digest(other.read_bytes()),
                           'processing_profile':'markdown'}], {'other.md':other})
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    third_pin = QueryApplication.open(sessions, kb_id='other')
    old_pin = QueryApplication.open(sessions, kb_id='old')
    old_head = w.pub.get_head('old')
    old_manifest = w.pub.get_manifest('old', old_head.active_publication_id)
    old_page = next(e.document.document_id for e in old_manifest.entries if e.document.source_locator == 'nested/page.md')
    third_manifest = w.pub.get_manifest('other', w.pub.get_head('other').active_publication_id)
    third_doc = third_manifest.entries[0].document.document_id
    (source/'nested/page.md').write_bytes(b'# subsequently changed external source')
    first = run('compact','--kb','middle','--source-kb','old','--experimental-b')
    assert first['status'] == 'activated' and w.pub.get_head('old') == old_head
    assert first['compact']['document_count'] == 2
    assert 'old (old) to middle (middle), 2 documents' in first['summary']['message']
    assert '# rooted target' in old_pin.execute({'action':'read','document_id':old_page}).text
    receipt = run('compact','--kb','middle','--change-set',first['change_set_id'],'--experimental-b')
    assert receipt['status'] == 'activated' and receipt['publication_id'] == first['publication_id']
    assert receipt['compact']['document_count'] == 2
    with w.pub.registry.connection() as db:
        request = json.loads(db.execute('SELECT request_json FROM change_sets WHERE kb_id=? AND change_set_id=?', ('middle',first['change_set_id'])).fetchone()[0])
        assert request['unscoped_names'] == [] and request['compact_source']['kb_id'] == 'old'
        rows = db.execute('SELECT p.source_locator,p.source_sha256,p.root_id,r.root_id AS actual_root FROM b3_version_roots p JOIN b1_source_roots r ON r.kb_id=p.kb_id WHERE p.kb_id=?', ('middle',)).fetchall()
        assert {r['source_locator']:r['source_sha256'] for r in rows} == {name:digest(data) for name,data in pages.items()}
        assert all(r['root_id'] == r['actual_root'] for r in rows)
    manifest = w.pub.get_manifest('middle', first['publication_id'])
    assert manifest.format == 'arp-publication-v2' and any(r.status == 'resolved' for r in manifest.relations)
    old_pin.close()
    run('rename','--kb','old','--kb-name','retired')
    run('rename','--kb','middle','--kb-name','old')
    assert run('drop','--kb','old','--force','--experimental-b')['status'] == 'deleted'
    assert run('query','--kb-name','old','--text','rooted target')['results']
    second = run('compact','--kb','final','--source-kb','middle','--experimental-b')
    assert second['status'] == 'activated'
    final_head = w.pub.get_head('final')
    final_manifest = w.pub.get_manifest('final', final_head.active_publication_id)
    assert final_manifest.format == 'arp-publication-v2'
    assert final_manifest.source_root_id not in (old_manifest.source_root_id, manifest.source_root_id)
    assert {e.document.source_locator:e.version.source_sha256 for e in final_manifest.entries} == {name:digest(data) for name,data in pages.items()}
    assert any(r.status == 'resolved' for r in final_manifest.relations)
    with w.pub.registry.connection() as db:
        assert all(lookup(db, e.version.ref) == final_manifest.source_root_id for e in final_manifest.entries)
    final_pin = QueryApplication.open(sessions, kb_id='final')
    final_page = next(e.document.document_id for e in final_manifest.entries if e.document.source_locator == 'nested/page.md')
    run('rename','--kb','middle','--kb-name','retired-middle')
    run('rename','--kb','final','--kb-name','old')
    assert run('drop','--kb','middle','--force','--experimental-b')['status'] == 'deleted'
    assert run('query','--kb-name','old','--text','rooted target')['results']
    assert w.pub.get_head('final') == final_head
    assert '# rooted target' in final_pin.execute({'action':'read','document_id':final_page}).text
    assert '# independent third KB' in third_pin.execute({'action':'read','document_id':third_doc}).text
    final_pin.close()
    third_pin.close()
    assert (source/'nested/page.md').read_bytes() == b'# subsequently changed external source'
    with sqlite3.connect(storage/'registry.sqlite3') as db:
        for table in ('knowledge_bases','documents','document_versions','publications','b1_source_roots','b3_version_roots'):
            assert db.execute(f"SELECT count(*) FROM {table} WHERE kb_id IN ('old','middle')").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('final','other')").fetchone()[0] == 2
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    with sqlite3.connect(storage/'fake-index.sqlite3') as db:
        targets = [json.loads(row[0])['kb_id'] for row in db.execute('SELECT target FROM fake_indices')]
        assert 'old' not in targets and 'middle' not in targets and 'final' in targets


def test_empty_unscoped_cannot_claim_mixed_source(b_workflow, tmp_path):
    from agentic_rag.registry import RegistryConflict
    from agentic_rag.registry.pending import current_snapshot
    workflow, source_root, _ = b_workflow
    make_mixed(workflow, 'c', source_root, tmp_path)
    head = workflow.pub.get_head('c')
    manifest = workflow.pub.get_manifest('c', head.active_publication_id)
    target_root = workflow.pub.store.root / workflow.pub.store._kb('other') / 'compact_source'
    workflow.pub.store._directory(target_root)
    changes = [{'action':'insert', 'name':e.document.source_locator, 'source_sha256':e.version.source_sha256,
                'processing_profile':'html-text' if e.document.source_locator.endswith('.html') else 'markdown'} for e in manifest.entries]
    with pytest.raises(RegistryConflict, match='unscoped selection differs'):
        workflow.prep.pending._register_mixed_compact('other', expected_head=workflow.pub.get_head('other'),
            changes=changes, source_root=target_root, unscoped_names=[], source_head=head, manifest_sha256=manifest.sha256)
    assert current_snapshot(workflow.pub, 'other').head.active_publication_id is None
    with workflow.pub.registry.connection() as db:
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='other'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM b1_source_roots WHERE kb_id='other'").fetchone()[0] == 0


def test_b3_mixed_production_mock_drop_refuses_before_gate(production, http_state):
    from agentic_rag.offline_rooted_compact import compact_rooted_b
    from agentic_rag.production_drop import execute
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from test_b3b2_compact_mixed import publish
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        root = parent/'site'
        (root/'nested').mkdir(parents=True)
        pages = {'index.html':b'<a href="nested/page.md">B</a><a href="flat.md">C</a>',
                 'nested/page.md':b'# synthetic target'}
        for name,data in pages.items():
            (root/name).write_bytes(data)
        publish(workflow,'demo',[{'action':'insert','name':name,'source_sha256':digest(data),
            'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
            {name:root/name for name in pages},root)
        flat=parent/'flat.md'
        flat.write_bytes(b'# independent C')
        publish(workflow,'demo',[{'action':'insert','name':'flat.md','source_sha256':digest(flat.read_bytes()),
            'processing_profile':'markdown'}], {'flat.md':flat})
        old_head = pub.get_head('demo')
        source_manifest = pub.get_manifest('demo',old_head.active_publication_id)
        pinned_target = backend.target(source_manifest,marker['namespace'])
        index_uuid = backend.index_uuid
        def verifier(kb_id, publication_id):
            manifest = pub.get_manifest(kb_id,publication_id)
            return manifest,None,backend.inspect(manifest,pinned_target,sealed=True,uuid=index_uuid)
        result=compact_rooted_b(workflow,'demo','copy',source_verifier=verifier)
        assert result['status']=='activated',result
        copy_head=pub.get_head('copy')
        copy_manifest=pub.get_manifest('copy',copy_head.active_publication_id)
        before_indices=set(state['indices'])
        before_requests=len(state['requests'])
        with pytest.raises(ValueError,match='Unknown Registry schema'):
            execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
                    url='http://127.0.0.1:9200',_transport=transport)
        assert pub.get_head('demo')==old_head and pub.get_head('copy')==copy_head
        assert pub.get_manifest('copy',copy_head.active_publication_id)==copy_manifest
        assert set(state['indices'])==before_indices
        assert not any(method=='DELETE' for method,_ in state['requests'][before_requests:])
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        backend.close()


from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


@pytest.mark.parametrize('attack', ['extra', 'symlink'])
def test_cli_compact_source_rejects_extra_or_outside_link_before_gate(offline_cli, attack):
    from agentic_rag.offline_cli import workflow as offline_workflow
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    from test_b3b2_compact_mixed import publish
    parent, storage, run = offline_cli
    run('init','--kb','old')
    run('new','--kb','old')
    run('new','--kb','other')
    base=offline_workflow(str(storage))
    workflow=PendingPublicationWorkflow(base.prep,experimental_relations=True)
    source=parent/'site'
    (source/'nested').mkdir(parents=True)
    pages={'index.html':b'<a href="nested/page.md">target</a>', 'nested/page.md':b'# synthetic target'}
    for name,data in pages.items():
        (source/name).write_bytes(data)
    publish(workflow,'old',[{'action':'insert','name':name,'source_sha256':digest(data),
        'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
        {name:source/name for name in pages},source)
    result=run('compact','--kb','copy','--source-kb','old','--experimental-b')
    assert result['status']=='activated'
    heads={kb:workflow.pub.get_head(kb) for kb in ('old','copy','other')}
    target=workflow.pub.store.root/workflow.pub.store._kb('copy')/'compact_source'
    outside=parent/'outside'
    outside.mkdir()
    sentinel=outside/'untouched.md'
    sentinel.write_bytes(b'# external sentinel')
    if attack=='extra':
        (target/'unexpected.md').write_bytes(b'# unlisted')
    else:
        try:
            (target/'escape').symlink_to(outside, target_is_directory=True)
        except (OSError,NotImplementedError) as exc:
            pytest.skip('Windows directory symlink unavailable: '+str(exc))
    error=run('drop','--kb','copy','--force','--experimental-b',expected=2)
    assert error and (('Compact files differ' in error) if attack=='extra' else ('link' in error.lower() or 'path' in error.lower()))
    assert {kb:workflow.pub.get_head(kb) for kb in heads}==heads
    assert sentinel.read_bytes()==b'# external sentinel'
    assert all((source/name).read_bytes()==data for name,data in pages.items())
    with workflow.pub.registry.connection() as db:
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='copy'").fetchone()[0]==0
        assert not db.execute('PRAGMA foreign_key_check').fetchall()


def test_simulated_reparse_point_blocks_compact_drop_before_gate(b_workflow, monkeypatch):
    import stat
    from pathlib import Path
    from types import SimpleNamespace
    from agentic_rag import config
    from agentic_rag.assets.store import AssetPathError
    workflow, source, originals = b_workflow
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'activated', result
    head = workflow.pub.get_head('copy')
    suspect = workflow.pub.store.root/workflow.pub.store._kb('copy')/'compact_source'/'simulated-link'
    suspect.mkdir()
    original = config.lstat_or_none
    fake = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_reparse_tag=0, st_file_attributes=0, st_nlink=1)
    monkeypatch.setattr(config, 'lstat_or_none', lambda path: fake if Path(path) == suspect else original(path))
    with workflow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        with pytest.raises(AssetPathError, match='(?i)(unsafe|link|path)'):
            offline_drop_gate.close(db, 'copy', _b_store=workflow.pub.store)
        assert db.execute("SELECT count(*) FROM offline_drop_gates WHERE kb_id='copy'").fetchone()[0] == 0
        db.rollback()
    assert workflow.pub.get_head('copy') == head
    assert all((source/name).read_bytes() == data for name,data in originals.items())


def test_production_mock_mixed_external_root_drop_retry(production, http_state, monkeypatch):
    import copy
    import httpx
    from agentic_rag.offline_rooted_compact import compact_rooted_b
    from agentic_rag.production_drop import execute
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.kb_lifecycle import create_kb, rename_kb, resolve_kb_name
    from test_b3b2_compact_mixed import publish
    parent, marker, pub, prep = production
    state, original = http_state
    def handler(request):
        if request.method == 'DELETE':
            name=request.url.path.strip('/')
            state['requests'].append(('DELETE',request.url.path))
            if name not in state['indices']:
                return httpx.Response(404,json={})
            del state['indices'][name]
            return httpx.Response(200,json={'acknowledged':True})
        return original.handle_request(request)
    transport=httpx.MockTransport(handler)
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep,experimental_relations=True)
        root=parent/'site'
        (root/'nested').mkdir(parents=True)
        pages={'index.html':b'<a href="nested/page.md">B</a><a href="flat.md">C</a>',
               'nested/page.md':b'# target page'}
        for name,data in pages.items(): (root/name).write_bytes(data)
        publish(w,'demo',[{'action':'insert','name':name,'source_sha256':digest(data),
            'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
            {name:root/name for name in pages},root)
        flat=parent/'flat.md';flat.write_bytes(b'# independent C')
        publish(w,'demo',[{'action':'insert','name':'flat.md','source_sha256':digest(flat.read_bytes()),
            'processing_profile':'markdown'}],{'flat.md':flat})
        create_kb(pub.registry,pub.store,kb_id='other',namespace=marker['namespace'])
        old_head=pub.get_head('demo')
        source=pub.get_manifest('demo',old_head.active_publication_id)
        source_target=backend.target(source,marker['namespace']);source_uuid=backend.index_uuid
        def verifier(kb,publication):
            selected=pub.get_manifest(kb,publication)
            return selected,None,backend.inspect(selected,source_target,sealed=True,uuid=source_uuid)
        result=compact_rooted_b(w,'demo','copy',source_verifier=verifier)
        assert result['status']=='activated',result
        new_head=pub.get_head('copy');new_manifest=pub.get_manifest('copy',new_head.active_publication_id)
        from agentic_rag.publication.index_validation import ProductionIndexEvidence
        from agentic_rag.sessions import SessionService
        from agentic_rag.query import QueryApplication
        with pub.registry.connection() as db:
            proof=ProductionIndexEvidence.model_validate_json(db.execute(
                'SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                ('copy',new_head.active_publication_id)).fetchone()[0])
            original_triggers=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            source_indices={row[0] for row in db.execute('SELECT physical_index_name FROM index_generations WHERE kb_id=?',('demo',))}
        real_client=httpx.Client
        def mocked_client(*args,**kwargs):
            if kwargs.get('transport') is None: kwargs['transport']=transport
            return real_client(*args,**kwargs)
        monkeypatch.setattr(httpx,'Client',mocked_client)
        service=SessionService.for_verified_publication(pub.registry,pub.store,kb_id='copy',
            publication_id=proof.publication_id,generation_id=proof.generation_id,namespace=marker['namespace'],
            url='http://127.0.0.1:9200',cluster_uuid=marker['cluster_uuid'],index_uuid=proof.index_uuid,manifest_sha256=proof.manifest_sha256)
        app=QueryApplication.open(service,kb_id='copy')
        doc=next(e.document.document_id for e in new_manifest.entries if e.document.source_locator=='flat.md')
        assert 'independent C' in app.read_tool.read(doc).text
        rename_kb(pub.registry,pub.store,kb_id='demo',name='retired',mode='production')
        rename_kb(pub.registry,pub.store,kb_id='copy',name='demo',mode='production')
        kwargs=dict(namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],url='http://127.0.0.1:9200',_transport=transport,_mock_b=True)
        before=copy.deepcopy(state['indices'])
        requests_before=len(state['requests'])
        with pytest.raises(ValueError,match='Unknown Registry schema'):
            execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
                    url='http://127.0.0.1:9200',_transport=transport)
        copied=pub.store.root/pub.store._kb('copy')/'compact_source'/'nested'/'page.md'
        original_copy=copied.read_bytes()
        copied.write_bytes(b'tampered')
        try:
            with pytest.raises(ValueError,match='Compact files differ'):
                execute(prep,'copy','copy',**kwargs)
        finally:
            copied.write_bytes(original_copy)
        with pytest.raises(ValueError,match='requires isolated HTTP MockTransport'):
            execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
                    url='http://127.0.0.1:9200',_mock_b=True)
        assert not any(method=='DELETE' for method,_ in state['requests'][requests_before:])
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()
        def fault(stage):
            if stage=='after_registry_commit':raise RuntimeError('synthetic interruption')
        partial=execute(prep,'demo','demo',_fault=fault,**kwargs)
        assert partial['status']=='partial',partial
        assert pub.get_head('copy')==new_head
        outcome=execute(prep,'demo','demo',**kwargs)
        assert outcome['status']=='deleted' and outcome['task_id']==partial['task_id'],outcome
        assert pub.get_head('copy')==new_head
        assert pub.get_manifest('copy',new_head.active_publication_id)==new_manifest
        assert 'independent C' in app.read_tool.read(doc).text
        app.close()
        assert resolve_kb_name(pub.registry,pub.store,'demo',mode='production')=='copy'
        assert all((root/name).read_bytes()==data for name,data in pages.items())
        assert not (pub.store.root/pub.store._kb('demo')).exists()
        assert state['indices'] and set(state['indices']) < set(before)
        assert source_indices.isdisjoint(state['indices'])
        assert state['indices'][proof.physical_index_name]['uuid']==proof.index_uuid
        assert any(method=='DELETE' for method,_ in state['requests'])
        with pub.registry.connection() as db:
            for table in ('knowledge_bases','documents','document_versions','publications','b1_source_roots','b3_version_roots'):
                assert db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=?',('demo',)).fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('copy','other')").fetchone()[0]==2
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            assert db.execute('PRAGMA foreign_keys').fetchone()[0]==1
            restored=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            assert all(restored.get(name)==sql for name,sql in original_triggers.items())
        copy_target=backend.target(new_manifest,marker['namespace'])
        def verify_copy(kb,publication):
            selected=pub.get_manifest(kb,publication)
            return selected,None,backend.inspect(selected,copy_target,sealed=True,uuid=proof.index_uuid)
        second=compact_rooted_b(w,'copy','third',source_verifier=verify_copy)
        assert second['status']=='activated',second
        third_head=pub.get_head('third')
        third_manifest=pub.get_manifest('third',third_head.active_publication_id)
        with pub.registry.connection() as db:
            third_proof=ProductionIndexEvidence.model_validate_json(db.execute(
                'SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                ('third',third_head.active_publication_id)).fetchone()[0])
        third_service=SessionService.for_verified_publication(pub.registry,pub.store,kb_id='third',
            publication_id=third_proof.publication_id,generation_id=third_proof.generation_id,namespace=marker['namespace'],
            url='http://127.0.0.1:9200',cluster_uuid=marker['cluster_uuid'],index_uuid=third_proof.index_uuid,manifest_sha256=third_proof.manifest_sha256)
        third_app=QueryApplication.open(third_service,kb_id='third')
        third_doc=next(e.document.document_id for e in third_manifest.entries if e.document.source_locator=='flat.md')
        rename_kb(pub.registry,pub.store,kb_id='copy',name='retired-copy',mode='production')
        rename_kb(pub.registry,pub.store,kb_id='third',name='demo',mode='production')
        second_drop=execute(prep,'copy','copy',**kwargs)
        assert second_drop['status']=='deleted',second_drop
        assert not (pub.store.root/pub.store._kb('copy')).exists()
        assert pub.get_head('third')==third_head
        assert pub.get_manifest('third',third_head.active_publication_id)==third_manifest
        assert proof.physical_index_name not in state['indices']
        assert state['indices'][third_proof.physical_index_name]['uuid']==third_proof.index_uuid
        assert 'independent C' in third_app.read_tool.read(third_doc).text
        assert resolve_kb_name(pub.registry,pub.store,'demo',mode='production')=='third'
        assert all((root/name).read_bytes()==data for name,data in pages.items())
        third_app.close()
        with pub.registry.connection() as db:
            assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('third','other')").fetchone()[0]==2
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            restored=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            assert all(restored.get(name)==sql for name,sql in original_triggers.items())
    finally:
        backend.close()


@pytest.mark.parametrize('kind', ['table','index','trigger'])
def test_production_mock_b_rejects_unknown_schema_before_gate(production, http_state, kind):
    from agentic_rag.production_drop import execute
    parent,marker,pub,prep=production
    state,transport=http_state
    statement={'table':'CREATE TABLE unexpected_b_probe(id INTEGER)',
               'index':'CREATE INDEX unexpected_b_probe ON knowledge_bases(kb_id)',
               'trigger':'CREATE TRIGGER unexpected_b_probe BEFORE DELETE ON knowledge_bases BEGIN SELECT 1; END'}[kind]
    with pub.registry.connection() as db:
        db.execute(statement)
        db.commit()
    with pytest.raises(ValueError,match='Unknown Registry'):
        execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
            url='http://127.0.0.1:9200',_transport=transport,_mock_b=True)
    assert not any(method=='DELETE' for method,_ in state['requests'])
    with pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='demo'").fetchone()[0]==1


def test_production_mock_b2_empty_schema_and_offline_only_writer(production):
    from agentic_rag.registry import link_snapshots, production_drop_gate
    from agentic_rag.production_drop import _schema_check
    from agentic_rag.registry.migrations import RegistrySchemaError
    _,_,pub,_=production
    with pytest.raises(RegistrySchemaError,match='offline-test'):
        link_snapshots.analyze_current(pub,'demo')
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for statement in link_snapshots._OBJECTS:
            db.execute(statement)
        db.execute('INSERT INTO b2_link_schema VALUES(1,?)',(link_snapshots.CHECKSUM,))
        production_drop_gate.install(db)
        _schema_check(db,kb_id='demo',_mock_b=True)
        assert db.execute('SELECT count(*) FROM b2_link_snapshots').fetchone()[0]==0
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        db.rollback()


def test_mock_b_receipt_cannot_resume_without_isolation(production, http_state):
    import json
    import httpx
    from agentic_rag.production_drop import execute
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from test_r2a8_production_pending import prepare
    parent,marker,pub,prep=production
    state,original=http_state
    def handler(request):
        if request.method=='DELETE':
            name=request.url.path.strip('/')
            state['requests'].append(('DELETE',request.url.path))
            if name not in state['indices']:return httpx.Response(404,json={})
            del state['indices'][name]
            return httpx.Response(200,json={'acknowledged':True})
        return original.handle_request(request)
    transport=httpx.MockTransport(handler)
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep)
        pin=prepare(w,parent,'doc.md',b'# receipt control')
        w.build(pin);w.publish(pin)
        kwargs=dict(namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],url='http://127.0.0.1:9200',_transport=transport)
        def fault(stage):
            if stage=='after_registry_commit':raise RuntimeError('synthetic interruption')
        partial=execute(prep,'demo','demo',_mock_b=True,_fault=fault,**kwargs)
        assert partial['status']=='partial'
        with pub.registry.connection() as db:
            raw=db.execute('SELECT plan_json FROM r2a8_drop_tasks WHERE task_id=?',(partial['task_id'],)).fetchone()[0]
            assert json.loads(raw)['isolation']=='mock-b-v1'
        before=len(state['requests'])
        with pytest.raises(ValueError,match='Mock B Drop receipt requires'):
            execute(prep,'demo','demo',**kwargs)
        assert not any(method=='DELETE' for method,_ in state['requests'][before:])
        assert execute(prep,'demo','demo',_mock_b=True,**kwargs)['status']=='deleted'
    finally:
        backend.close()


def test_production_mock_pure_b_drop_preserves_external_root(production, http_state):
    import httpx
    from agentic_rag.production_drop import execute
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.kb_lifecycle import create_kb
    from test_b3b2_compact_mixed import publish
    parent,marker,pub,prep=production
    state,original=http_state
    def handler(request):
        if request.method=='DELETE':
            name=request.url.path.strip('/')
            state['requests'].append(('DELETE',request.url.path))
            if name not in state['indices']:return httpx.Response(404,json={})
            del state['indices'][name]
            return httpx.Response(200,json={'acknowledged':True})
        return original.handle_request(request)
    transport=httpx.MockTransport(handler)
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep,experimental_relations=True)
        root=parent/'site';(root/'nested').mkdir(parents=True)
        pages={'index.html':b'<a href="nested/page.md">B</a>', 'nested/page.md':b'# B target'}
        for name,data in pages.items():(root/name).write_bytes(data)
        publish(w,'demo',[{'action':'insert','name':name,'source_sha256':digest(data),
            'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
            {name:root/name for name in pages},root)
        create_kb(pub.registry,pub.store,kb_id='other',namespace=marker['namespace'])
        result=execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
            url='http://127.0.0.1:9200',_transport=transport,_mock_b=True)
        assert result['status']=='deleted',result
        assert not state['indices'] and any(method=='DELETE' for method,_ in state['requests'])
        assert all((root/name).read_bytes()==data for name,data in pages.items())
        assert not (pub.store.root/pub.store._kb('demo')).exists()
        with pub.registry.connection() as db:
            assert db.execute("SELECT count(*) FROM b3_version_roots WHERE kb_id='demo'").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM b1_source_roots WHERE kb_id='demo'").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='other'").fetchone()[0]==1
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
    finally:
        backend.close()


def test_b2_snapshot_cannot_rebind_offline_environment_to_production(b_workflow):
    import sqlite3
    from agentic_rag.registry.link_snapshots import analyze_current, read_snapshot, verify
    from agentic_rag.publication.index_validation import IndexEvidence, IndexNotVerified, check_evidence
    workflow, _, _ = b_workflow
    report = analyze_current(workflow.pub, 'c')
    head = workflow.pub.get_head('c')
    manifest = workflow.pub.get_manifest('c', head.active_publication_id)
    with workflow.pub.registry.connection() as db:
        row = db.execute('SELECT environment,evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                         ('c', head.active_publication_id)).fetchone()
        assert row['environment'] == 'offline-test'
        evidence = IndexEvidence.model_validate_json(row['evidence_json'])
        db.execute('BEGIN IMMEDIATE')
        verify(db)
        with pytest.raises(sqlite3.IntegrityError, match='immutable publication metadata'):
            db.execute("UPDATE publication_environment SET mode='production' WHERE singleton=1")
        assert db.execute('SELECT mode FROM publication_environment WHERE singleton=1').fetchone()[0] == 'offline-test'
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        db.rollback()
    with pytest.raises(IndexNotVerified, match='Typed index evidence required'):
        check_evidence(manifest, evidence.namespace, evidence, environment='production')
    assert workflow.pub.get_head('c') == head
    assert read_snapshot(workflow.pub, 'c', head.active_publication_id) == report


def test_offline_real_b2_snapshots_scoped_drop_and_retry(offline_cli):
    import json
    import sqlite3
    from agentic_rag.offline_cli import workflow as offline_workflow, execute_drop
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.link_snapshots import analyze_current, read_snapshot
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    from test_b3b2_compact_mixed import publish
    parent, storage, run = offline_cli
    run('init','--kb','old')
    run('new','--kb','old')
    run('new','--kb','other')
    base=offline_workflow(str(storage))
    w=PendingPublicationWorkflow(base.prep,experimental_relations=True)
    source=parent/'site'
    (source/'nested').mkdir(parents=True)
    pages={'index.html':b'<a href="nested/page.md">target</a>', 'nested/page.md':b'# old B page'}
    for name,data in pages.items():(source/name).write_bytes(data)
    publish(w,'old',[{'action':'insert','name':name,'source_sha256':digest(data),
        'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
        {name:source/name for name in pages},source)
    other=parent/'other.md';other.write_bytes(b'# protected other')
    publish(w,'other',[{'action':'insert','name':'other.md','source_sha256':digest(other.read_bytes()),
                        'processing_profile':'markdown'}],{'other.md':other})
    first=analyze_current(w.pub,'old')
    protected=analyze_current(w.pub,'other')
    assert first['kb_id']=='old' and protected['kb_id']=='other'
    other_head=w.pub.get_head('other')
    sessions=SessionService.for_offline_tests(w.pub.registry,w.pub.store,w.backend)
    pinned=QueryApplication.open(sessions,kb_id='other')
    other_manifest=w.pub.get_manifest('other',other_head.active_publication_id)
    doc=other_manifest.entries[0].document.document_id
    with w.pub.registry.connection() as db:
        original=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    def fault(stage):
        if stage=='after_registry_commit':raise RuntimeError('synthetic interruption')
    partial=execute_drop(str(storage),'old','old',_b_aware=True,_fault=fault)
    assert partial['status']=='partial',partial
    with w.pub.registry.connection() as db:
        frozen=json.loads(db.execute('SELECT snapshot_json FROM synthetic_inventory_snapshots WHERE task_id=?',
                                     (partial['task_id'],)).fetchone()[0])
        assert frozen['registry_primary_keys']['b2_link_snapshots']==[{'kb_id':'old','publication_id':first['publication_id']}]
        assert db.execute("SELECT count(*) FROM b2_link_snapshots WHERE kb_id='old'").fetchone()[0]==0
        assert db.execute("SELECT count(*) FROM b2_link_snapshots WHERE kb_id='other'").fetchone()[0]==1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        restored=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
        assert all(restored.get(name)==sql for name,sql in original.items())
    assert w.pub.get_head('other')==other_head
    assert read_snapshot(w.pub,'other',other_head.active_publication_id)==protected
    assert '# protected other' in pinned.execute({'action':'read','document_id':doc}).text
    result=execute_drop(str(storage),'old','old',_b_aware=True)
    assert result['status']=='deleted' and result['task_id']==partial['task_id']
    assert not (w.pub.store.root/w.pub.store._kb('old')).exists()
    assert all((source/name).read_bytes()==data for name,data in pages.items())
    with sqlite3.connect(storage/'fake-index.sqlite3') as db:
        targets=[json.loads(r[0])['kb_id'] for r in db.execute('SELECT target FROM fake_indices')]
        assert 'old' not in targets and 'other' in targets
    pinned.close()


def test_b2_insert_trigger_rejects_production_even_with_writer_capability(production):
    import sqlite3
    from agentic_rag.registry import link_snapshots
    _,_,pub,_ = production
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for sql in link_snapshots._OBJECTS:
            db.execute(sql)
        db.execute('INSERT INTO b2_link_schema VALUES(1,?)',(link_snapshots.CHECKSUM,))
        db.create_function('b2_link_writer',2,lambda kb,publication:1)
        with pytest.raises(sqlite3.IntegrityError, match='guarded offline link analysis required'):
            db.execute('INSERT INTO b2_link_snapshots VALUES(?,?,?,?,?)',('demo','synthetic','0'*64,'{}','0'*64))
        assert db.execute('SELECT count(*) FROM b2_link_snapshots').fetchone()[0]==0
        link_snapshots.verify(db)
        assert db.execute("SELECT mode FROM publication_environment WHERE singleton=1").fetchone()[0]=='production'
        db.rollback()


@pytest.mark.parametrize('damage',['stamp','trigger'])
def test_production_mock_rejects_damaged_b2_schema_before_task(production, http_state, damage):
    from agentic_rag.production_drop import execute
    from agentic_rag.registry import link_snapshots
    from agentic_rag.registry.migrations import RegistrySchemaError
    _,marker,pub,prep=production
    state,transport=http_state
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for sql in link_snapshots._OBJECTS:db.execute(sql)
        checksum='0'*64 if damage=='stamp' else link_snapshots.CHECKSUM
        db.execute('INSERT INTO b2_link_schema VALUES(1,?)',(checksum,))
        if damage=='trigger':
            db.execute('CREATE TRIGGER forged_b2 BEFORE DELETE ON b2_link_snapshots BEGIN SELECT 1; END')
        db.commit()
    with pytest.raises(RegistrySchemaError,match='Unknown B2 link snapshot'):
        execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
                url='http://127.0.0.1:9200',_transport=transport,_mock_b=True)
    assert not any(method=='DELETE' for method,_ in state['requests'])
    with pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='demo'").fetchone()[0]==1


def test_production_b2_snapshots_scoped_drop_retry(production, http_state, monkeypatch):
    import httpx
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.publication.manifest import canonical,digest
    from agentic_rag.publication.index_validation import ProductionIndexEvidence
    from agentic_rag.production_drop import execute
    from agentic_rag.registry.link_snapshots import analyze_production_mock, verify, PRODUCTION_CHECKSUM
    from agentic_rag.kb_lifecycle import create_kb
    from agentic_rag.sessions import SessionService
    from agentic_rag.query import QueryApplication
    from test_b3b2_compact_mixed import publish
    parent,marker,pub,prep=production
    state,original=http_state
    def handler(request):
        if request.method=='DELETE':
            name=request.url.path.strip('/')
            state['requests'].append(('DELETE',request.url.path))
            if name not in state['indices']:return httpx.Response(404,json={})
            del state['indices'][name]
            return httpx.Response(200,json={'acknowledged':True})
        return original.handle_request(request)
    transport=httpx.MockTransport(handler)
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep,experimental_relations=True)
        create_kb(pub.registry,pub.store,kb_id='other',namespace=marker['namespace'])
        roots={}
        for kb in ('demo','other'):
            root=parent/('site-'+kb);(root/'nested').mkdir(parents=True)
            pages={'index.html':b'<a href="nested/page.md">target</a>', 'nested/page.md':b'# root target'}
            for name,data in pages.items():(root/name).write_bytes(data)
            publish(w,kb,[{'action':'insert','name':name,'source_sha256':digest(data),
                'processing_profile':'html-text' if name.endswith('.html') else 'markdown'} for name,data in pages.items()],
                {name:root/name for name in pages},root)
            roots[kb]=(root,pages)
        flat=parent/'flat.md';flat.write_bytes(b'# independent C')
        publish(w,'demo',[{'action':'insert','name':'flat.md','source_sha256':digest(flat.read_bytes()),
            'processing_profile':'markdown'}],{'flat.md':flat})
        first=analyze_production_mock(pub,'demo',backend)
        other=analyze_production_mock(pub,'other',backend)
        assert first['revision']==1 and first['kb_id']=='demo' and other['kb_id']=='other'
        head=pub.get_head('demo');other_head=pub.get_head('other')
        demo_manifest=pub.get_manifest('demo',head.active_publication_id)
        other_manifest=pub.get_manifest('other',other_head.active_publication_id)
        assert first['manifest_sha256']==demo_manifest.sha256 and first['root_id']==demo_manifest.source_root_id
        assert first['links']==[r.model_dump(mode='json') for r in demo_manifest.relations]
        assert other['links']==[r.model_dump(mode='json') for r in other_manifest.relations]
        with pub.registry.connection() as db:
            verify(db)
            assert tuple(db.execute('SELECT revision,checksum FROM b2_link_schema').fetchone())==(2,PRODUCTION_CHECKSUM)
            rows=db.execute('SELECT kb_id,publication_id,manifest_sha256,payload_json,payload_sha256 FROM b2_link_snapshots ORDER BY kb_id').fetchall()
            assert len(rows)==2 and all(digest(r['payload_json'].encode())==r['payload_sha256'] and canonical(__import__('json').loads(r['payload_json']))==r['payload_json'].encode() for r in rows)
            proof=ProductionIndexEvidence.model_validate_json(db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',('other',other_head.active_publication_id)).fetchone()[0])
            originals=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            target_indices={row[0] for row in db.execute('SELECT physical_index_name FROM index_generations WHERE kb_id=?',('demo',))}
        original_client=httpx.Client
        def client(*args,**kwargs):
            if kwargs.get('transport') is None:kwargs['transport']=transport
            return original_client(*args,**kwargs)
        monkeypatch.setattr(httpx,'Client',client)
        service=SessionService.for_verified_publication(pub.registry,pub.store,kb_id='other',publication_id=proof.publication_id,
            generation_id=proof.generation_id,namespace=marker['namespace'],url='http://127.0.0.1:9200',
            cluster_uuid=marker['cluster_uuid'],index_uuid=proof.index_uuid,manifest_sha256=proof.manifest_sha256)
        pinned=QueryApplication.open(service,kb_id='other')
        doc=next(e.document.document_id for e in other_manifest.entries if e.document.source_locator=='nested/page.md')
        def fault(stage):
            if stage=='after_registry_commit':raise RuntimeError('synthetic interruption')
        kwargs=dict(namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],url='http://127.0.0.1:9200',_transport=transport)
        from pathlib import Path
        from agentic_rag.registry.migrations import RegistrySchemaError
        path_type=type(Path())
        real_is_symlink=path_type.is_symlink
        with monkeypatch.context() as path_patch:
            suspect=roots['demo'][0]
            path_patch.setattr(path_type,'is_symlink',lambda path: path==suspect or real_is_symlink(path))
            with pytest.raises(RegistrySchemaError,match='link or junction'):
                execute(prep,'demo','demo',**kwargs)
        assert not any(method=='DELETE' for method,_ in state['requests'])
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()
        partial=execute(prep,'demo','demo',_fault=fault,**kwargs)
        assert partial['status']=='partial',partial
        with pub.registry.connection() as db:
            import json
            frozen=json.loads(db.execute('SELECT plan_json FROM r2a8_drop_tasks WHERE task_id=?',(partial['task_id'],)).fetchone()[0])
            assert frozen['objects']['b2_link_snapshots']==[{'kb_id':'demo','publication_id':head.active_publication_id}]
            assert db.execute("SELECT count(*) FROM b2_link_snapshots WHERE kb_id='demo'").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM b2_link_snapshots WHERE kb_id='other'").fetchone()[0]==1
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
        result=execute(prep,'demo','demo',**kwargs)
        assert result['status']=='deleted' and result['task_id']==partial['task_id']
        assert pub.get_head('other')==other_head
        assert '# root target' in pinned.read_tool.read(doc).text
        assert state['indices'][proof.physical_index_name]['uuid']==proof.index_uuid
        deleted={path.strip('/') for method,path in state['requests'] if method=='DELETE'}
        assert deleted==target_indices and proof.physical_index_name not in deleted
        assert analyze_production_mock(pub,'other',backend)==other
        assert all((root/name).read_bytes()==data for root,pages in roots.values() for name,data in pages.items())
        with pub.registry.connection() as db:
            assert db.execute("SELECT count(*) FROM b1_source_roots WHERE kb_id='demo'").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM b3_version_roots WHERE kb_id='demo'").fetchone()[0]==0
            assert db.execute("SELECT count(*) FROM b2_link_snapshots WHERE kb_id='other'").fetchone()[0]==1
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
            restored=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
            assert all(restored.get(name)==sql for name,sql in originals.items())
        pinned.close()
    finally:
        backend.close()


@pytest.mark.parametrize('damage',['revision','hash','relations'])
def test_mock_production_drop_rejects_forged_b2_payload_before_task(production,http_state,monkeypatch,damage):
    from agentic_rag.registry import link_snapshots as b2
    from agentic_rag.publication.manifest import canonical,digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.production_drop import execute
    from test_b3b2_compact_mixed import publish
    parent,marker,pub,prep=production
    state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep,experimental_relations=True)
        root=parent/'site';root.mkdir()
        data=b'# synthetic B\n[self](page.md)';(root/'page.md').write_bytes(data)
        publish(w,'demo',[{'action':'insert','name':'page.md','source_sha256':digest(data),
            'processing_profile':'markdown'}],{'page.md':root/'page.md'},root)
        head=pub.get_head('demo')
        # Simulate a compromised producer while retaining the guarded writer and DDL.
        with monkeypatch.context() as patch:
            if damage in ('revision','relations'):
                def forged_canonical(value):
                    if isinstance(value,dict) and 'links' in value and 'manifest_sha256' in value:
                        value=({**value,'revision':2} if damage=='revision' else {**value,'links':[]})
                    return canonical(value)
                patch.setattr(b2,'canonical',forged_canonical)
            else:
                patch.setattr(b2,'digest',lambda value:'0'*64 if isinstance(value,bytes) and b'"links"' in value else digest(value))
            b2.analyze_production_mock(pub,'demo',backend)
        before=set(state['indices'])
        expected='Production B2 snapshot differs' if damage=='relations' else 'B2 snapshot identity or digest differs'
        with pytest.raises(ValueError,match=expected):
            execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
                url='http://127.0.0.1:9200',_transport=transport)
        assert pub.get_head('demo')==head and set(state['indices'])==before
        assert not any(method=='DELETE' for method,_ in state['requests'])
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()
            assert db.execute("SELECT count(*) FROM b2_link_snapshots WHERE kb_id='demo'").fetchone()[0]==1
    finally:
        backend.close()


@pytest.mark.parametrize('damage',['stamp','trigger'])
def test_mock_production_b2_v2_schema_damage_rejected(production,http_state,damage):
    from agentic_rag.registry import link_snapshots as b2
    from agentic_rag.registry.migrations import RegistrySchemaError
    from agentic_rag.production_drop import execute
    _,marker,pub,prep=production
    state,transport=http_state
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for sql in b2._PROD_OBJECTS:db.execute(sql)
        db.execute('INSERT INTO b2_link_schema VALUES(2,?)',('0'*64 if damage=='stamp' else b2.PRODUCTION_CHECKSUM,))
        if damage=='trigger':db.execute('CREATE TRIGGER forged_b2_v2 BEFORE DELETE ON b2_link_snapshots BEGIN SELECT 1; END')
        db.commit()
    with pytest.raises(RegistrySchemaError,match='Unknown B2 link snapshot'):
        execute(prep,'demo','demo',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],
                url='http://127.0.0.1:9200',_transport=transport,_mock_b=True)
    assert not any(method=='DELETE' for method,_ in state['requests'])
    with pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_drop_tasks'").fetchone()


def test_production_b2_writer_requires_bound_mock_transport(production,http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.registry.link_snapshots import analyze_production_mock
    from agentic_rag.registry.migrations import RegistrySchemaError
    _,marker,pub,prep=production
    _,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        backend.transport=None
        with pytest.raises(RegistrySchemaError,match='isolated HTTP Mock backend'):
            analyze_production_mock(pub,'demo',backend)
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b2_link_schema'").fetchone()
    finally:
        backend.close()


def test_b2_v1_schema_checksum_is_unchanged():
    from agentic_rag.registry import link_snapshots as b2
    assert b2.CHECKSUM=='adabdc66e9b7b37951bb047f302a1de1a6ea622136e7c09c2836df0989e03f7a'
    assert b2.PRODUCTION_CHECKSUM != b2.CHECKSUM


def test_production_b2_writer_rejects_changed_source(production,http_state,monkeypatch):
    from agentic_rag.registry.link_snapshots import analyze_production_mock
    from agentic_rag.registry.migrations import RegistrySchemaError
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from test_b3b2_compact_mixed import publish
    parent,marker,pub,prep=production
    _,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep,experimental_relations=True)
        root=parent/'site';root.mkdir()
        data=b'# synthetic source';(root/'a.md').write_bytes(data)
        publish(w,'demo',[{'action':'insert','name':'a.md','source_sha256':digest(data),
            'processing_profile':'markdown'}],{'a.md':root/'a.md'},root)
        head=pub.get_head('demo')
        original=pub.store.read_asset_with_kind
        def corrupted(kb,ref):
            content,kind=original(kb,ref)
            return (b'changed source',kind) if kb=='demo' and kind=='source' else (content,kind)
        monkeypatch.setattr(pub.store,'read_asset_with_kind',corrupted)
        with pytest.raises(RegistrySchemaError,match='source asset hash differs'):
            analyze_production_mock(pub,'demo',backend)
        assert pub.get_head('demo')==head
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b2_link_schema'").fetchone()
    finally:
        backend.close()


def test_production_b2_writer_refuses_head_race(production,http_state,monkeypatch):
    from agentic_rag.registry.link_snapshots import analyze_production_mock
    from agentic_rag.registry.migrations import RegistrySchemaError
    from agentic_rag.publication.manifest import digest
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from test_b3b2_compact_mixed import publish
    parent,marker,pub,prep=production
    _,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        w=PendingPublicationWorkflow(prep,experimental_relations=True)
        root=parent/'site';root.mkdir()
        data=b'# rooted source';(root/'page.md').write_bytes(data)
        publish(w,'demo',[{'action':'insert','name':'page.md','source_sha256':digest(data),
            'processing_profile':'markdown'}],{'page.md':root/'page.md'},root)
        before=pub.get_head('demo')
        extra=parent/'extra.md';extra.write_bytes(b'# new C')
        original=backend.inspect
        def race(manifest,target,*,sealed,uuid=None):
            observed=original(manifest,target,sealed=sealed,uuid=uuid)
            monkeypatch.setattr(backend,'inspect',original)
            publish(w,'demo',[{'action':'insert','name':'extra.md','source_sha256':digest(extra.read_bytes()),
                'processing_profile':'markdown'}],{'extra.md':extra})
            return original(manifest,target,sealed=sealed,uuid=uuid)
        monkeypatch.setattr(backend,'inspect',race)
        with pytest.raises(RegistrySchemaError,match='HEAD or Manifest changed'):
            analyze_production_mock(pub,'demo',backend)
        assert pub.get_head('demo').revision==before.revision+1
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b2_link_schema'").fetchone()
    finally:
        backend.close()
