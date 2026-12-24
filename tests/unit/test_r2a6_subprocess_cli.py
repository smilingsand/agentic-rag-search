"""Separate-process synthetic CLI integration; no network, services, or real KB."""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def offline_cli(tmp_path_factory):
    parent = tmp_path_factory.mktemp('x')
    root = parent/'k'
    (parent/'sitecustomize.py').write_text("import socket\ndef no(*a,**k): raise AssertionError('network disabled')\nsocket.socket.connect=no\nsocket.create_connection=no\n", encoding='utf-8')
    env = {k:v for k,v in os.environ.items() if not k.startswith(('RAG_', 'ARP_', 'OPENSEARCH_', 'POSTGRES_', 'OPENAI_', 'LLM_', 'TEST_LLM_'))}
    env.update(PYTHONPATH=str(parent), PYTHONDONTWRITEBYTECODE='1', PYTHONUTF8='1')
    def run(*args, expected=0):
        process = subprocess.run([sys.executable, '-B', str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'), *args,
                                  '--offline-test', '--storage-root', str(root)],
                                 capture_output=True, text=True, env=env, timeout=90)
        assert process.returncode == expected, (process.stdout, process.stderr)
        return json.loads(process.stdout) if process.stdout else process.stderr
    return parent, root, run


def test_cross_process_write_read_and_failure(offline_cli):
    parent, root, run = offline_cli
    assert run('init', '--kb', 'demo')['status'] == 'initialized'
    assert run('new', '--kb', 'demo')['status'] == 'created'
    a, b = parent/'a.md', parent/'b.md'
    a.write_text('# Alpha\nold text\n', encoding='utf-8')
    b.write_text('# Beta\nother text\n', encoding='utf-8')
    def storage_snapshot():
        return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in root.rglob('*') if p.is_file()}
    before_dry_run = storage_snapshot()
    assert run('insert', '--kb', 'demo', '--file', str(parent/'*.md'), '--dry-run')['dry_run']
    assert storage_snapshot() == before_dry_run
    result = run('insert', '--kb', 'demo', '--file', str(parent/'*.md'))
    assert result['status'] == 'activated'
    first_cs = result['change_set_id']
    old = run('query', '--kb', 'demo', '--text', 'old text')
    assert old['mode'] == 'offline-test' and len(old['results']) == 1
    assert old['results'][0]['matches'][0]['start_line'] == 2
    ref = old['results'][0]['document_reference']
    assert ref['source_path'] == 'a.md'
    assert ref['source_sha256'] == hashlib.sha256(a.read_bytes()).hexdigest()
    assert ref['document_id'] and ref['published']['publication_id'] == old['publication_id']
    a.write_text('# Alpha\nnew text\n', encoding='utf-8')
    assert run('update', '--kb', 'demo', '--file', str(a))['status'] == 'activated'
    receipt = run('inspect', '--kb', 'demo', '--change-set', first_cs)
    assert receipt['state'] == 'committed' and receipt['result']['head']['revision'] == 1
    assert not run('query', '--kb', 'demo', '--text', 'old text')['results']
    result = run('query', '--kb', 'demo', '--text', 'new text')
    assert len(result['results']) == 1 and result['publication_id'] != old['publication_id']
    assert run('delete', '--kb', 'demo', '--doc_name', 'a.md')['status'] == 'activated'
    deleted = run('query', '--kb', 'demo', '--text', 'new text')
    assert not deleted['results'] and deleted['publication_id'] != result['publication_id']
    assert 'last effective document' in run('delete', '--kb', 'demo', '--doc_name', 'b.md', expected=2)
    assert len(run('query', '--kb', 'demo', '--text', 'other text')['results']) == 1
    assert 'new, nonexistent root' in run('init', '--kb', 'demo', expected=2)


def test_offline_refuses_unmarked_existing_root(offline_cli):
    _, root, run = offline_cli
    root.mkdir()
    assert 'initialized synthetic' in run('new', '--kb', 'demo', expected=2)
    assert list(root.iterdir()) == []


def test_inspect_cancel_and_tamper_rejected(offline_cli):
    import sqlite3
    parent, root, run = offline_cli
    run('init', '--kb', 'demo')
    run('new', '--kb', 'demo')
    good, bad = parent/'good.md', parent/'bad.md'
    good.write_bytes(b'# good')
    bad.write_bytes(b' ')
    failed = run('insert', '--kb', 'demo', '--file', str(parent/'*.md'), expected=1)
    cs = failed['change_set_id']
    # A failed batch closes itself, so the good file can be submitted again.
    assert failed['released'] is True
    assert run('inspect', '--kb', 'demo', '--change-set', cs)['state'] == 'cancelled'
    assert run('insert', '--kb', 'demo', '--file', str(good))['status'] == 'activated'
    with sqlite3.connect(root/'fake-index.sqlite3') as db:
        db.execute("UPDATE fake_indices SET documents='{}'")
    assert 'Index content differs' in run('query', '--kb', 'demo', '--text', 'good', expected=2)


def test_mixed_batch_atomic(offline_cli):
    parent, _, run = offline_cli
    run('init', '--kb', 'demo')
    run('new', '--kb', 'demo')
    a, b, c = parent/'a.md', parent/'b.md', parent/'c.md'
    a.write_bytes(b'# old a')
    b.write_bytes(b'# old b')
    assert run('insert', '--kb', 'demo', '--file', str(parent/'*.md'))['status'] == 'activated'
    a.write_bytes(b'# updated a')
    c.write_bytes(b'# new c')
    batch = parent/'batch.json'
    batch.write_text(json.dumps([{'action':'update','file':str(a)}, {'action':'delete','name':'b.md'},
                                 {'action':'insert','file':str(c)}]), encoding='utf-8')
    assert run('batch', '--kb', 'demo', '--batch-file', str(batch))['status'] == 'activated'
    assert len(run('query', '--kb', 'demo', '--text', 'updated a')['results']) == 1
    assert not run('query', '--kb', 'demo', '--text', 'old b')['results']
    before_failure = run('query', '--kb', 'demo', '--text', 'new c')
    assert len(before_failure['results']) == 1
    batch.write_text(json.dumps([{'action':'delete','name':'c.md'}, {'action':'insert','file':str(parent/'missing.md')}]), encoding='utf-8')
    run('batch', '--kb', 'demo', '--batch-file', str(batch), expected=2)
    assert run('query', '--kb', 'demo', '--text', 'new c')['publication_id'] == before_failure['publication_id']
    a.write_bytes(b' ')
    batch.write_text(json.dumps([{'action':'update','file':str(a)}, {'action':'delete','name':'c.md'}]), encoding='utf-8')
    assert run('batch', '--kb', 'demo', '--batch-file', str(batch), expected=1)['status'] == 'failed'
    assert len(run('query', '--kb', 'demo', '--text', 'updated a')['results']) == 1
    after_failure = run('query', '--kb', 'demo', '--text', 'new c')
    assert len(after_failure['results']) == 1 and after_failure['publication_id'] == before_failure['publication_id']


def test_offline_lifecycle_readiness_and_safe_drop(offline_cli):
    parent, root, run = offline_cli
    run('init', '--kb', 'demo')
    for kb in ('demo', 'other', 'empty', 'pending'):
        assert run('new', '--kb', kb)['status'] == 'created'
    a, b = parent/'a.md', parent/'b.md'
    a.write_text('# Alpha\nprimary text\n', encoding='utf-8')
    b.write_text('# Beta\nsecond text\n', encoding='utf-8')
    assert run('insert', '--kb', 'demo', '--file', str(parent/'*.md'))['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(a))['status'] == 'activated'
    old = run('query', '--kb', 'demo', '--text', 'primary text')
    other = run('query', '--kb', 'other', '--text', 'primary text')
    rows = run('list')['knowledge_bases']
    assert {row['kb_id'] for row in rows} == {'demo', 'other', 'empty', 'pending'}
    status = run('status', '--kb', 'demo')['knowledge_bases'][0]
    assert status['documents'] == 2 and status['active_publication_id'] == old['publication_id']
    assert 'no longer accepts --confirm' in run('drop', '--kb', 'demo', '--confirm', 'wrong', expected=2)
    preview = run('drop', '--kb', 'demo', '--dry-run')
    assert preview['head']['active_publication_id'] == old['publication_id']
    assert run('query', '--kb', 'demo', '--text', 'primary text')['publication_id'] == old['publication_id']
    assert run('query', '--kb', 'other', '--text', 'primary text')['publication_id'] == other['publication_id']
    bad = parent/'bad.md'
    bad.write_bytes(b' ')
    assert run('insert', '--kb', 'pending', '--file', str(bad), expected=1)['status'] == 'failed'
    assert 'associated' in run('drop', '--kb', 'pending', '--force', expected=2)
    assert run('drop', '--kb', 'empty', '--force')['status'] == 'deleted'
    assert 'KB not found' in run('status', '--kb', 'empty', expected=2)
    assert {row['kb_id'] for row in run('list')['knowledge_bases']} == {'demo', 'other', 'pending'}


def test_nonempty_drop_refuses_active_session_and_preserves_guards(offline_cli):
    import sqlite3
    from agentic_rag.offline_cli import workflow
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService

    parent, root, run = offline_cli
    run('init', '--kb', 'demo')
    run('new', '--kb', 'demo')
    run('new', '--kb', 'other')
    (parent/'a.md').write_bytes(b'# primary content')
    (parent/'b.md').write_bytes(b'# secondary content')
    assert run('insert', '--kb', 'demo', '--file', str(parent/'*.md'))['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(parent/'a.md'))['status'] == 'activated'
    w = workflow(str(root))
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    active = QueryApplication.open(sessions, kb_id='demo', ttl_seconds=600)
    try:
        with w.pub.registry.connection() as db:
            assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
            assert db.execute("SELECT count(*) FROM query_sessions WHERE kb_id='demo' AND state='active'").fetchone()[0] == 1
            for table in ('change_items', 'change_sets', 'publication_lifecycle', 'pending_publications', 'query_sessions'):
                with pytest.raises(sqlite3.IntegrityError):
                    db.execute(f'DELETE FROM {table} WHERE kb_id=?', ('demo',))
                db.rollback()
            owned = []
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"):
                table = row[0]
                columns = db.execute('PRAGMA table_info("' + table + '")').fetchall()
                if any(c[1] == 'kb_id' for c in columns):
                    count = db.execute('SELECT count(*) FROM "' + table + '" WHERE kb_id=?', ('demo',)).fetchone()[0]
                    if count:
                        owned.append((table, count))
            print('SYNTHETIC_KB_TABLES', owned)
        blocked = run('drop', '--kb', 'demo', '--force', expected=1)
        assert blocked['status'] == 'blocked' and 'active_sessions' in blocked['blockers']
        assert run('query', '--kb', 'other', '--text', 'primary content')['results']
        from agentic_rag.registry.pending import current_snapshot
        document_id = current_snapshot(w.pub, 'demo').documents[0]['document_id']
        assert active.repository.get_markdown(document_id).text
    finally:
        active.close()


def test_offline_compact_copies_active_snapshot(offline_cli):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.pending import current_snapshot

    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    a, b, c = parent/'a.md', parent/'b.md', parent/'c.md'
    a.write_bytes(b'# alpha original')
    b.write_bytes(b'# beta remains')
    c.write_bytes(b'# deleted source')
    assert run('insert', '--kb', 'source', '--file', str(parent/'*.md'))['status'] == 'activated'
    a.write_bytes(b'# alpha updated')
    assert run('update', '--kb', 'source', '--file', str(a))['status'] == 'activated'
    assert run('delete', '--kb', 'source', '--doc_name', 'c.md')['status'] == 'activated'
    assert not run('query', '--kb', 'source', '--text', 'deleted source')['results']
    source_before = run('query', '--kb', 'source', '--text', 'alpha updated')
    preview = run('compact', '--kb', 'target', '--source-kb', 'source', '--dry-run')
    assert preview['dry_run'] and len(preview['compact']['documents']) == 2
    assert {row['kb_id'] for row in run('list')['knowledge_bases']} == {'source'}
    result = run('compact', '--kb', 'target', '--source-kb', 'source')
    assert result['status'] == 'activated' and result['compact']['source_publication_id'] == source_before['publication_id']
    target = run('query', '--kb', 'target', '--text', 'alpha updated')
    assert len(target['results']) == 1 and not run('query', '--kb', 'target', '--text', 'alpha original')['results']
    assert run('query', '--kb', 'target', '--text', 'beta remains')['results']
    assert not run('query', '--kb', 'target', '--text', 'deleted source')['results']
    assert run('query', '--kb', 'source', '--text', 'alpha updated')['publication_id'] == source_before['publication_id']
    w = workflow(str(root))
    s = current_snapshot(w.pub, 'source')
    t = current_snapshot(w.pub, 'target')
    sm = w.pub.get_manifest('source', s.head.active_publication_id)
    tm = w.pub.get_manifest('target', t.head.active_publication_id)
    left = {e.document.source_locator: e for e in sm.entries}
    right = {e.document.source_locator: e for e in tm.entries}
    assert left.keys() == right.keys() == {'a.md', 'b.md'}
    for name in left:
        src, dst = left[name], right[name]
        assert src.document.document_id != dst.document.document_id
        assert src.version.source_sha256 == dst.version.source_sha256
        assert src.version.source_asset.storage_ref != dst.version.source_asset.storage_ref
        assert w.pub.store.read_asset('source', src.version.source_asset) == w.pub.store.read_asset('target', dst.version.source_asset)
    assert sm.generation.physical_index_name != tm.generation.physical_index_name
    assert 'new KB' in run('compact', '--kb', 'target', '--source-kb', 'source', expected=2)


def test_offline_compact_refuses_damaged_source_before_target_creation(offline_cli):
    import sqlite3
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    (parent/'a.md').write_bytes(b'# content')
    assert run('insert', '--kb', 'source', '--file', str(parent/'a.md'))['status'] == 'activated'
    with sqlite3.connect(root/'fake-index.sqlite3') as db:
        db.execute("UPDATE fake_indices SET documents='{}'")
    assert 'Index content differs' in run('compact', '--kb', 'target', '--source-kb', 'source', expected=2)
    assert {row['kb_id'] for row in run('list')['knowledge_bases']} == {'source'}


def test_offline_compact_build_failure_keeps_source(offline_cli, monkeypatch):
    import agentic_rag.offline_cli as offline
    from agentic_rag.registry.pending import current_snapshot

    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    (parent/'a.md').write_bytes(b'# source still readable')
    assert run('insert', '--kb', 'source', '--file', str(parent/'a.md'))['status'] == 'activated'
    w = offline.workflow(str(root))
    before = current_snapshot(w.pub, 'source').head
    monkeypatch.setattr(offline, 'workflow', lambda value: w)
    def fail(*args, **kwargs):
        raise RuntimeError('synthetic compact index failure')
    monkeypatch.setattr(w.backend.io, 'write', fail)
    result = offline.compact(str(root), 'source', 'failed')
    assert result['status'] == 'failed' and result['stage'] == 'build'
    assert 'synthetic compact index failure' in result['error']
    assert current_snapshot(w.pub, 'source').head == before
    assert current_snapshot(w.pub, 'failed').head.active_publication_id is None
    assert run('query', '--kb', 'source', '--text', 'still readable')['results']


def test_offline_drop_preview_is_readonly_and_reports_blockers(offline_cli):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    from test_r2a2_pending_c import content

    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    run('new', '--kb', 'other')
    a = parent/'a.md'
    a.write_bytes(b'# preview content')
    assert run('insert', '--kb', 'source', '--file', str(a))['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(a))['status'] == 'activated'
    bad = parent/'bad.md'
    bad.write_bytes(b' ')
    assert run('insert', '--kb', 'source', '--file', str(bad), expected=1)['status'] == 'failed'
    w = workflow(str(root))
    # A failed command releases its own batch; only an interrupted one stays open.
    w.prep.pending.register('source', expected_head=w.pub.get_head('source'),
                            changes=[content('pending.md', b'pending')])
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    active = QueryApplication.open(sessions, kb_id='source', ttl_seconds=600)
    try:
        before = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in root.rglob('*') if p.is_file()}
        assert 'no longer accepts --confirm' in run('drop', '--kb', 'source', '--confirm', 'other', '--dry-run', expected=2)
        preview = run('drop', '--kb', 'source', '--dry-run')
        after = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in root.rglob('*') if p.is_file()}
        assert before == after
        assert preview['dry_run'] and preview['registry_record_counts']['documents'] >= 1
        assert preview['verified_asset_bytes'] > 0 and all(a['verified'] for a in preview['assets'])
        assert len(preview['generations']) == 1 and preview['generations'][0]['ownership'] == 'matched'
        assert preview['generations'][0]['bytes'] is None
        assert {'active_sessions', 'unsettled_changesets', 'single_admin_quiescence_required'} <= set(preview['blockers'])
        assert preview['unsettled_changesets'][0]['state'] == 'open'
        blocked = run('drop', '--kb', 'source', '--force', expected=1)
        assert blocked['status'] == 'blocked' and 'active_sessions' in blocked['blockers']
        assert run('query', '--kb', 'other', '--text', 'preview content')['results']
        assert active.repository.list_documents()
    finally:
        active.close()


def test_offline_drop_preview_marks_unowned_fake_index(offline_cli):
    import sqlite3
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    (parent/'a.md').write_bytes(b'# owned')
    assert run('insert', '--kb', 'source', '--file', str(parent/'a.md'))['status'] == 'activated'
    with sqlite3.connect(root/'fake-index.sqlite3') as db:
        raw = db.execute('SELECT target FROM fake_indices').fetchone()[0]
        target = json.loads(raw)
        target['cluster_uuid'] = 'unexpected-cluster'
        db.execute('UPDATE fake_indices SET target=?', (json.dumps(target),))
    preview = run('drop', '--kb', 'source', '--dry-run')
    assert preview['generations'][0]['ownership'] == 'unknown'
    assert 'unverified_indices' in preview['blockers']
    assert 'single_admin_quiescence_required' in preview['blockers']
    with sqlite3.connect(root/'fake-index.sqlite3') as db:
        db.execute('UPDATE fake_indices SET target=?,uuid=?', (raw, 'replaced-uuid'))
    preview = run('drop', '--kb', 'source', '--dry-run')
    assert preview['generations'][0]['ownership'] == 'unknown'
    assert 'unverified_indices' in preview['blockers']


def test_offline_drop_preview_refuses_sqlite_sidecar(offline_cli):
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    sidecar = Path(str(root/'registry.sqlite3') + '-journal')
    sidecar.write_bytes(b'synthetic active journal')
    assert 'quiescent SQLite' in run('drop', '--kb', 'source', '--dry-run', expected=2)
    assert sidecar.read_bytes() == b'synthetic active journal'


def test_drop_gate_session_orderings_and_persistence(offline_cli, monkeypatch):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    from agentic_rag.registry.migrations import RegistrySchemaError
    from agentic_rag.registry.pending import current_snapshot

    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    for kb in ('source', 'race', 'other'):
        run('new', '--kb', kb)
    (parent/'a.md').write_bytes(b'# active snapshot')
    for kb in ('source', 'race', 'other'):
        assert run('insert', '--kb', kb, '--file', str(parent/'a.md'))['status'] == 'activated'
    w = workflow(str(root))
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    existing = QueryApplication.open(sessions, kb_id='source', ttl_seconds=600)
    try:
        doc = current_snapshot(w.pub, 'source').documents[0]['document_id']
        gate = run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')
        assert gate['admission'] == 'closed' and gate['active_sessions'] == 1
        assert 'active_sessions' in gate['blockers'] and 'cleanup_not_started' in gate['blockers']
        again = run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')
        assert again['task_id'] == gate['task_id']
        assert 'active snapshot' in existing.repository.get_markdown(doc).text
        with pytest.raises(RegistrySchemaError, match='admission is closed'):
            QueryApplication.open(sessions, kb_id='source')
        assert run('query', '--kb', 'other', '--text', 'active snapshot')['results']
        original = sessions._publication.query_publication
        def close_between_checks(kb, pub):
            result = original(kb, pub)
            assert run('drop', '--kb', 'race', '--confirm', 'race', '--prepare-drop')['admission'] == 'closed'
            return result
        monkeypatch.setattr(sessions._publication, 'query_publication', close_between_checks)
        with pytest.raises(RegistrySchemaError, match='admission is closed'):
            sessions.create_session('race', operation_id='racing-session', token='x'*40)
        with w.pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM query_sessions WHERE create_operation_id='racing-session'").fetchone()
    finally:
        existing.close()
    assert run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')['active_sessions'] == 0


def test_drop_gate_changeset_orderings(offline_cli, monkeypatch):
    import agentic_rag.registry.pending as pending_module
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.migrations import RegistrySchemaError
    from test_r2a2_pending_c import content

    parent, root, run = offline_cli
    run('init', '--kb', 'first')
    for kb in ('first', 'race', 'other'):
        run('new', '--kb', kb)
    w = workflow(str(root))
    first = w.prep.pending.register('first', expected_head=w.pub.get_head('first'), changes=[content('x.md', b'x')])
    gate = run('drop', '--kb', 'first', '--confirm', 'first', '--prepare-drop')
    assert gate['unsettled_changesets'] == 1 and 'unsettled_changesets' in gate['blockers']
    with pytest.raises(RegistrySchemaError, match='admission is closed'):
        w.prep.pending.register('first', expected_head=w.pub.get_head('first'), changes=[content('y.md', b'y')])
    original = pending_module.current_snapshot
    def close_between_checks(pub, kb):
        snapshot = original(pub, kb)
        if kb == 'race':
            assert run('drop', '--kb', 'race', '--confirm', 'race', '--prepare-drop')['admission'] == 'closed'
        return snapshot
    monkeypatch.setattr(pending_module, 'current_snapshot', close_between_checks)
    with pytest.raises(RegistrySchemaError, match='admission is closed'):
        w.prep.pending.register('race', expected_head=w.pub.get_head('race'), changes=[content('r.md', b'r')])
    with w.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM change_sets WHERE kb_id='race'").fetchone()
        revision = db.execute('SELECT revision FROM change_sets WHERE change_set_id=?', (first,)).fetchone()[0]
    w.prep.pending.cancel('first', first, expected_revision=revision)
    assert run('drop', '--kb', 'first', '--confirm', 'first', '--prepare-drop')['unsettled_changesets'] == 0
    assert w.prep.pending.register('other', expected_head=w.pub.get_head('other'), changes=[content('z.md', b'z')])


def test_drop_gate_refuses_bad_confirmation_and_schema_drift(offline_cli):
    import sqlite3
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    assert 'matching --confirm' in run('drop', '--kb', 'source', '--confirm', 'wrong', '--prepare-drop', expected=2)
    with sqlite3.connect(root/'registry.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM offline_drop_gates').fetchone()[0] == 0
        db.execute('DROP TRIGGER offline_drop_gate_update')
    assert 'Unknown offline drop gate definitions' in run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop', expected=2)
    with sqlite3.connect(root/'registry.sqlite3') as db:
        assert db.execute('SELECT count(*) FROM offline_drop_gates').fetchone()[0] == 0


def test_drop_gate_existing_session_can_close_but_not_renew(offline_cli):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.migrations import RegistrySchemaError
    from agentic_rag.sessions import SessionService
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    (parent/'a.md').write_bytes(b'# lease')
    assert run('insert', '--kb', 'source', '--file', str(parent/'a.md'))['status'] == 'activated'
    w = workflow(str(root))
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    token = 's' * 40
    snap = sessions.create_session('source', operation_id='lease-create', token=token)
    assert run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')['active_sessions'] == 1
    with pytest.raises(RegistrySchemaError, match='admission is closed'):
        sessions.renew_session('source', snap.session_id, token=token, operation_id='lease-renew', expected_revision=snap.revision)
    assert sessions.get_session('source', snap.session_id, token=token).state == 'active'
    assert sessions.close_session('source', snap.session_id, token=token).state == 'closed'


def test_offline_drop_inventory_is_durable_and_non_destructive(offline_cli, monkeypatch):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.query import QueryApplication
    from agentic_rag.registry.pending_preparation_schema import preparation_enabled
    from agentic_rag.sessions import SessionService

    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    run('new', '--kb', 'other')
    a, b = parent/'a.md', parent/'b.md'
    a.write_bytes(b'# original content')
    b.write_bytes(b'# independent content')
    assert run('insert', '--kb', 'source', '--file', str(parent/'*.md'))['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(a))['status'] == 'activated'
    a.write_bytes(b'# updated content')
    assert run('update', '--kb', 'source', '--file', str(a))['status'] == 'activated'
    w = workflow(str(root))
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    active = QueryApplication.open(sessions, kb_id='source', ttl_seconds=600)
    gate = run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')
    task = gate['task_id']
    assert 'Active sessions' in run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', task, expected=2)
    active.close()
    assert 'Exact existing' in run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', 'wrong', expected=2)
    with w.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_inventory_snapshots'").fetchone()
    first = run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', task)
    snapshot = first['snapshot']
    assert first['status'] == 'provisional' and snapshot['status'] == 'provisional_not_a_deletion_plan'
    assert len(snapshot['generations']) == 2 and all(g['index_uuid'] and g['target_identity']['kb_id'] == 'source' for g in snapshot['generations'])
    assert all(asset['verified'] and len(asset['sha256']) == 64 for asset in snapshot['registered_assets'])
    assert len(snapshot['registry_primary_keys']['documents']) == 2
    assert {'inflight_operations_not_verified', 'all_files_not_inventoried', 'cleanup_not_started'} <= set(snapshot['blockers'])
    again = run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', task)
    assert again == first
    import agentic_rag.offline_cli as offline
    def reject_preview(*args, **kwargs):
        raise AssertionError('saved inventory must not require a live resource scan')
    monkeypatch.setattr(offline, 'drop_preview', reject_preview)
    assert offline.inventory_drop(str(root), 'source', 'source', task) == first
    with pytest.raises(ValueError, match='Confirmation'):
        offline.inventory_drop(str(root), 'source', 'wrong', task)
    assert run('query', '--kb', 'other', '--text', 'original content')['results']
    with w.pub.registry.connection() as db:
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert preparation_enabled(db)
        assert db.execute('SELECT count(*) FROM synthetic_inventory_snapshots').fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id IN ('source','other')").fetchone()[0] == 2


def test_offline_drop_inventory_refuses_unsettled_batch(offline_cli):
    from agentic_rag.offline_cli import workflow
    from test_r2a2_pending_c import content
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    w = workflow(str(root))
    w.prep.pending.register('source', expected_head=w.pub.get_head('source'), changes=[content('pending.md', b'pending')])
    task = run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')['task_id']
    assert 'unsettled workflows' in run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', task, expected=2)
    with w.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_inventory_snapshots'").fetchone()
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='source' AND state='open'").fetchone()[0] == 1


def test_offline_drop_inventory_observes_unknown_files_and_indices(offline_cli):
    import sqlite3
    from agentic_rag.offline_cli import workflow
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    (parent/'a.md').write_bytes(b'# synthetic data')
    assert run('insert', '--kb', 'source', '--file', str(parent/'a.md'))['status'] == 'activated'
    w = workflow(str(root))
    extra = w.pub.store.root/w.pub.store._kb('source')/'unregistered.bin'
    extra.write_bytes(b'synthetic unknown')
    with sqlite3.connect(root/'fake-index.sqlite3') as db:
        row = db.execute('SELECT target,mapping,documents FROM fake_indices').fetchone()
        target = json.loads(row[0])
        target['physical_index_name'] = 'unregistered-index'
        target['generation_id'] = 'unregistered-generation'
        db.execute('INSERT INTO fake_indices VALUES(?,?,?,?,?,?)',
                   ('unregistered-index', json.dumps(target), 'unregistered-uuid', 1, row[1], row[2]))
    task = run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')['task_id']
    snap = run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', task)['snapshot']
    assert any(f['storage_ref'].endswith('/unregistered.bin') and not f['registered'] and f['sha256'] == hashlib.sha256(b'synthetic unknown').hexdigest() for f in snap['observed_files'])
    assert any(i['physical_index_name'] == 'unregistered-index' and i['index_uuid'] == 'unregistered-uuid' and i['ownership'] == 'unknown' for i in snap['orphan_indices'])
    assert {'unregistered_file_ownership', 'unknown_index_ownership'} <= set(snap['observed_preview_blockers'])
    assert 'cleanup_not_started' in snap['blockers']
    assert extra.read_bytes() == b'synthetic unknown'


def test_offline_registry_disposal_rehearsal_always_rolls_back(offline_cli):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.offline_disposal_rehearsal import rehearse
    from agentic_rag.registry.pending import current_snapshot
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    run('new', '--kb', 'other')
    a, b = parent/'a.md', parent/'b.md'
    a.write_bytes(b'# first')
    b.write_bytes(b'# second')
    assert run('insert', '--kb', 'source', '--file', str(parent/'*.md'))['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(a))['status'] == 'activated'
    a.write_bytes(b'# changed')
    assert run('update', '--kb', 'source', '--file', str(a))['status'] == 'activated'
    task = run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')['task_id']
    run('drop', '--kb', 'source', '--confirm', 'source', '--inventory-drop', '--drop-task', task)
    w = workflow(str(root))
    old = current_snapshot(w.pub, 'source')
    other = current_snapshot(w.pub, 'other')
    with w.pub.registry.connection() as db:
        schema = [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
        before = {row[0]: row[1] for row in db.execute("SELECT name,(SELECT count(*) FROM pragma_table_info(name)) FROM sqlite_master WHERE type='table'")}
    files = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in root.rglob('*') if p.is_file()}
    outcome = run('drop', '--kb', 'source', '--confirm', 'source', '--rehearse-drop', '--drop-task', task)
    assert outcome['status'] == 'rolled_back_rehearsal' and outcome['physical_drop'] is False
    assert outcome['simulated_rows']['knowledge_bases'] == 1 and outcome['simulated_rows']['documents'] == 2
    assert outcome['triggers_restored'] > 0
    for point in ('after_trigger_removal', 'after_scoped_delete', 'after_trigger_restore'):
        def fail(stage):
            if stage == point:
                raise RuntimeError('synthetic rehearsal fault')
        with pytest.raises(RuntimeError, match='synthetic rehearsal fault'):
            rehearse(w, 'source', task, _fault=fail)
    assert current_snapshot(w.pub, 'source') == old and current_snapshot(w.pub, 'other') == other
    with w.pub.registry.connection() as db:
        assert schema == [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name")]
        assert before == {row[0]: row[1] for row in db.execute("SELECT name,(SELECT count(*) FROM pragma_table_info(name)) FROM sqlite_master WHERE type='table'")}
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
    assert files == {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                     for p in root.rglob('*') if p.is_file()}
    assert run('query', '--kb', 'other', '--text', 'first')['results']
    from agentic_rag.domain.contracts import Document
    from agentic_rag.registry.migrations import RegistrySchemaError
    with pytest.raises(RegistrySchemaError, match='admission is closed'):
        with w.pub.registry.transaction() as repo:
            repo.create_document(Document(kb_id='source', document_id='late-raw-doc', source_locator='late.md'))
    # Explicit raw SQL simulates an uncooperative writer; the rehearsal must detect drift.
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute("INSERT INTO documents(kb_id,document_id,source_locator) VALUES('source','late-raw-doc','late.md')")
        db.commit()
    with pytest.raises(ValueError, match='Registry objects changed since inventory'):
        rehearse(w, 'source', task)
    with w.pub.registry.connection() as db:
        db.execute("CREATE TRIGGER synthetic_unexpected_guard BEFORE DELETE ON documents BEGIN SELECT RAISE(ABORT,'guard'); END")
    with pytest.raises(ValueError, match='Unknown Registry table, index, view or trigger definitions'):
        rehearse(w, 'source', task)
    assert current_snapshot(w.pub, 'other') == other


def test_rehearse_drop_rejects_invalid_flags_before_storage(offline_cli):
    parent, root, run = offline_cli
    assert 'requires --drop-task' in run('drop', '--kb', 'source', '--confirm', 'source', '--rehearse-drop', expected=2)
    assert 'matching --confirm' in run('drop', '--kb', 'source', '--confirm', 'wrong', '--rehearse-drop', '--drop-task', 'task', expected=2)
    assert 'Exactly one' in run('drop', '--kb', 'source', '--confirm', 'source', '--rehearse-drop', '--inventory-drop', '--drop-task', 'task', expected=2)
    assert not root.exists()


def test_closed_gate_blocks_direct_core_registration_only_for_target(offline_cli):
    from agentic_rag.domain.contracts import Document
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.migrations import RegistrySchemaError
    parent, root, run = offline_cli
    run('init', '--kb', 'source')
    run('new', '--kb', 'source')
    run('new', '--kb', 'other')
    run('drop', '--kb', 'source', '--confirm', 'source', '--prepare-drop')
    w = workflow(str(root))
    with pytest.raises(RegistrySchemaError, match='admission is closed'):
        with w.pub.registry.transaction() as repo:
            repo.create_document(Document(kb_id='source', document_id='blocked', source_locator='a.md'))
    with w.pub.registry.transaction() as repo:
        repo.create_document(Document(kb_id='other', document_id='allowed', source_locator='a.md'))
    with w.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM documents WHERE kb_id='source'").fetchone()
        assert db.execute("SELECT 1 FROM documents WHERE kb_id='other' AND document_id='allowed'").fetchone()


def test_offline_full_drop_after_compact(offline_cli):
    import sqlite3
    from agentic_rag.offline_cli import workflow
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    a, b = parent/'a.md', parent/'b.md'
    a.write_bytes(b'# old original')
    b.write_bytes(b'# deleted document')
    assert run('insert', '--kb', 'old', '--file', str(parent/'*.md'))['status'] == 'activated'
    a.write_bytes(b'# retained current')
    assert run('update', '--kb', 'old', '--file', str(a))['status'] == 'activated'
    assert run('delete', '--kb', 'old', '--doc_name', 'b.md')['status'] == 'activated'
    assert run('compact', '--kb', 'new', '--source-kb', 'old')['status'] == 'activated'
    assert run('query', '--kb', 'new', '--text', 'retained current')['results']
    assert not run('query', '--kb', 'new', '--text', 'deleted document')['results']
    before_preview = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in root.rglob('*') if p.is_file()}
    assert 'no longer accepts --confirm' in run('drop', '--kb', 'old', '--confirm', 'wrong', expected=2)
    preview = run('drop', '--kb', 'old', '--dry-run')
    assert preview['dry_run'] and len(preview['generations']) == 3
    assert before_preview == {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
                              for p in root.rglob('*') if p.is_file()}
    w = workflow(str(root))
    with w.pub.registry.connection() as db:
        original_triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger'"))
    sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
    active = QueryApplication.open(sessions, kb_id='old', ttl_seconds=600)
    blocked = run('drop', '--kb', 'old', '--force', expected=1)
    assert blocked['status'] == 'blocked' and 'active_sessions' in blocked['blockers']
    active.close()
    result = run('drop', '--kb', 'old', '--force')
    assert result['status'] == 'deleted'
    assert 'KB not found' in run('status', '--kb', 'old', expected=2)
    assert run('query', '--kb', 'old', '--text', 'retained current', expected=2)
    assert run('query', '--kb', 'new', '--text', 'retained current')['results']
    assert not (w.pub.store.root/w.pub.store._kb('old')).exists()
    with sqlite3.connect(root/'registry.sqlite3') as db:
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='old'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM documents WHERE kb_id='old'").fetchone()[0] == 0
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute("SELECT count(*) FROM synthetic_cleanup_plans WHERE kb_key='old' AND state='complete'").fetchone()[0] == 1
    with sqlite3.connect(root/'fake-index.sqlite3') as db:
        targets = [json.loads(r[0]) for r in db.execute('SELECT target FROM fake_indices')]
        assert targets and all(t['kb_id'] == 'new' for t in targets)
    from agentic_rag.registry.pending_preparation_schema import preparation_enabled
    with w.pub.registry.connection() as db:
        assert db.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert preparation_enabled(db)
        restored = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name NOT GLOB 'synthetic_cleanup_*' AND name NOT GLOB 'synthetic_inventory_*'"))
        assert restored == original_triggers
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='old'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM publications WHERE kb_id='old'").fetchone()[0] == 0


def test_offline_full_drop_resume_after_commit_failure(offline_cli):
    from agentic_rag.offline_cli import execute_drop
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    run('new', '--kb', 'other')
    (parent/'a.md').write_bytes(b'# preserved other content')
    assert run('insert', '--kb', 'old', '--file', str(parent/'a.md'))['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(parent/'a.md'))['status'] == 'activated'
    def fail(stage):
        if stage == 'after_registry_commit':
            raise RuntimeError('synthetic interruption')
    partial = execute_drop(str(root), 'old', 'old', _fault=fail)
    assert partial['status'] == 'partial' and 'synthetic interruption' in partial['error']
    assert run('query', '--kb', 'other', '--text', 'preserved other')['results']
    assert 'Incomplete cleanup' in run('new', '--kb', 'old', expected=2)
    for point in ('after_index_delete', 'after_file_delete'):
        def interrupt(stage):
            if stage == point:
                raise RuntimeError('synthetic partial cleanup')
        step = execute_drop(str(root), 'old', 'old', _fault=interrupt)
        assert step['status'] == 'partial' and step['task_id'] == partial['task_id']
    result = run('drop', '--kb', 'old', '--force')
    assert result['status'] == 'deleted' and result['task_id'] == partial['task_id']
    assert run('query', '--kb', 'other', '--text', 'preserved other')['results']


def test_offline_full_drop_refuses_unsettled_changeset(offline_cli):
    from agentic_rag.offline_cli import workflow
    from test_r2a2_pending_c import content
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    (parent/'a.md').write_bytes(b'# source document')
    assert run('insert', '--kb', 'old', '--file', str(parent/'a.md'))['status'] == 'activated'
    w = workflow(str(root))
    before = w.pub.get_head('old')
    cs = w.prep.pending.register('old', expected_head=before, changes=[content('pending.md', b'pending')])
    blocked = run('drop', '--kb', 'old', '--force', expected=1)
    assert blocked['status'] == 'blocked' and 'unsettled_changesets' in blocked['blockers']
    assert w.pub.get_head('old') == before
    with w.pub.registry.connection() as db:
        assert db.execute('SELECT state FROM change_sets WHERE change_set_id=?', (cs,)).fetchone()[0] == 'open'
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='old'").fetchone()


def test_offline_full_drop_refuses_unknown_file(offline_cli):
    from agentic_rag.offline_cli import workflow
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    (parent/'a.md').write_bytes(b'# source document')
    assert run('insert', '--kb', 'old', '--file', str(parent/'a.md'))['status'] == 'activated'
    w = workflow(str(root))
    before = w.pub.get_head('old')
    unknown = w.pub.store.root/w.pub.store._kb('old')/'unknown.bin'
    unknown.write_bytes(b'unowned synthetic file')
    assert 'Unknown file ownership' in run('drop', '--kb', 'old', '--force', expected=2)
    assert w.pub.get_head('old') == before and unknown.read_bytes() == b'unowned synthetic file'
