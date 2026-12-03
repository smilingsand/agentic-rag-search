"""Existing synthetic Drop receipt must remain bound to immutable inventory."""
import pytest
from agentic_rag.offline_cli import execute_drop, workflow
from agentic_rag.registry import offline_cleanup, offline_disposal_rehearsal
from agentic_rag.registry.migrations import RegistrySchemaError
from test_r2a6_subprocess_cli import offline_cli


def test_real_drop_receipt_inventory_binding_and_postcommit_retry(offline_cli, monkeypatch):
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    run('new', '--kb', 'other')
    source = parent / 'a.md'
    source.write_text('# synthetic receipt', encoding='utf-8')
    assert run('insert', '--kb', 'old', '--file', str(source))['status'] == 'activated'
    real = offline_disposal_rehearsal.rehearse
    def stop_before_commit(*args, **kwargs):
        raise RuntimeError('before commit')
    monkeypatch.setattr(offline_disposal_rehearsal, 'rehearse', stop_before_commit)
    with pytest.raises(RuntimeError, match='before commit'):
        execute_drop(str(root), 'old', 'old')
    monkeypatch.setattr(offline_disposal_rehearsal, 'rehearse', real)
    w = workflow(str(root))
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        receipt = offline_cleanup.get(db, 'old')
        assert receipt['state'] == 'planned'
        assert receipt['plan']['snapshot_sha256'] == receipt['snapshot_sha256']
        bad = dict(receipt['plan'], snapshot_sha256='0' * 64)
        with pytest.raises(RegistrySchemaError, match='inventory identity'):
            offline_cleanup.save(db, 'old', receipt['task_id'], receipt['snapshot_sha256'], bad)
        assert offline_cleanup.get(db, 'old') == receipt
        db.execute('CREATE INDEX foreign_cleanup_index ON synthetic_cleanup_plans(kb_key)')
        with pytest.raises(RegistrySchemaError, match='cleanup ledger schema'):
            offline_cleanup.get(db, 'old')
        db.rollback()
    for statement, message in (
        ('CREATE INDEX foreign_gate_index ON offline_drop_gates(kb_id)', 'offline drop gate definitions'),
        ('CREATE INDEX foreign_inventory_index ON synthetic_inventory_snapshots(kb_id)', 'synthetic inventory definitions'),
    ):
        with w.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(statement)
            with pytest.raises(RegistrySchemaError, match=message):
                offline_cleanup.get(db, 'old')
            db.rollback()
    with w.backend.io._connect() as db:
        count_before = db.execute('SELECT count(*) FROM fake_indices').fetchone()[0]
    with pytest.raises(ValueError, match='Committed matching cleanup receipt'):
        offline_cleanup.cleanup_resources(w, 'old', receipt['task_id'], receipt['plan'])
    with w.backend.io._connect() as db:
        assert db.execute('SELECT count(*) FROM fake_indices').fetchone()[0] == count_before
    def fault(stage):
        if stage == 'after_registry_commit':
            raise RuntimeError('after commit')
    partial = execute_drop(str(root), 'old', 'old', _fault=fault)
    assert partial['status'] == 'partial' and partial['task_id'] == receipt['task_id']
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        current = offline_cleanup.get(db, 'old', receipt['task_id'])
        assert current['state'] == 'registry_deleted'
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
        db.rollback()
    forged = dict(receipt['plan'], files=[])
    with pytest.raises(ValueError, match='Committed matching cleanup receipt'):
        offline_cleanup.cleanup_resources(w, 'old', receipt['task_id'], forged)
    with w.backend.io._connect() as db:
        assert db.execute('SELECT count(*) FROM fake_indices').fetchone()[0] == count_before
    complete = execute_drop(str(root), 'old', 'old')
    assert complete['status'] == 'deleted' and complete['task_id'] == receipt['task_id']
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        assert offline_cleanup.get(db, 'old', receipt['task_id'])['state'] == 'complete'
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
        assert not db.execute('PRAGMA foreign_key_check').fetchone()
        db.rollback()



def test_real_planned_receipt_rejects_later_admission_change(offline_cli, monkeypatch):
    from agentic_rag.registry import maintenance_admission
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    source = parent / 'a.md'
    source.write_text('# synthetic receipt', encoding='utf-8')
    assert run('insert', '--kb', 'old', '--file', str(source))['status'] == 'activated'
    def stop_before_commit(*args, **kwargs):
        raise RuntimeError('before commit')
    monkeypatch.setattr(offline_disposal_rehearsal, 'rehearse', stop_before_commit)
    with pytest.raises(RuntimeError, match='before commit'):
        execute_drop(str(root), 'old', 'old')
    w = workflow(str(root))
    maintenance_admission.install(w.pub)
    maintenance_admission.close(w.pub, 'old')
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(RegistrySchemaError, match='admission schema or gate changed'):
            offline_cleanup.get(db, 'old')
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='old'").fetchone()
        db.rollback()



def test_real_planned_drop_rejects_unknown_domain_index(offline_cli, monkeypatch):
    parent, root, run = offline_cli
    run('init', '--kb', 'old')
    run('new', '--kb', 'old')
    source = parent / 'a.md'
    source.write_text('# synthetic receipt', encoding='utf-8')
    assert run('insert', '--kb', 'old', '--file', str(source))['status'] == 'activated'
    real = offline_disposal_rehearsal.rehearse
    def stop_before_commit(*args, **kwargs):
        raise RuntimeError('before commit')
    monkeypatch.setattr(offline_disposal_rehearsal, 'rehearse', stop_before_commit)
    with pytest.raises(RuntimeError, match='before commit'):
        execute_drop(str(root), 'old', 'old')
    monkeypatch.setattr(offline_disposal_rehearsal, 'rehearse', real)
    w = workflow(str(root))
    with w.pub.registry.connection() as db:
        db.execute('CREATE INDEX foreign_domain_index ON knowledge_bases(name)')
    with w.backend.io._connect() as db:
        before = db.execute('SELECT count(*) FROM fake_indices').fetchone()[0]
    with pytest.raises(ValueError, match='Unknown Registry table, index, view or trigger'):
        execute_drop(str(root), 'old', 'old')
    with w.backend.io._connect() as db:
        assert db.execute('SELECT count(*) FROM fake_indices').fetchone()[0] == before
    with w.pub.registry.connection() as db:
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='old'").fetchone()



def test_bound_supervised_owner_is_frozen_in_real_planned_receipt(tmp_path_factory):
    from agentic_rag.offline_cli import prepare_drop, inventory_drop, drop_preview
    from agentic_rag.registry import maintenance_admission
    from agentic_rag.registry.instance_lock import hold
    from test_b3_bound_cli import run
    import hashlib
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'old').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    source = tmp / 'a.md'
    source.write_text('# synthetic receipt', encoding='utf-8')
    result = run(root, 'insert', '--kb', 'old', '--file', str(source))
    assert result.returncode == 0, (result.stdout, result.stderr)
    credential = 'a1' * 32
    with hold(root):
        gate = prepare_drop(str(root), 'old', 'old', _b_aware=True)
        w = workflow(str(root))
        owner = maintenance_admission.begin_supervised(w.pub, 'old', credential)
        from agentic_rag.publication.manifest import digest
        pending = w.prep.pending.register('other', expected_head=w.pub.get_head('other'),
            changes=[{'action':'insert', 'name':'pending.md', 'source_sha256':digest(b'# pending'),
                      'processing_profile':'markdown'}])
        with pytest.raises(RegistrySchemaError, match='Unsettled changes'):
            inventory_drop(str(root), 'old', 'old', gate['task_id'], _owner_credential=credential)
        with w.pub.registry.connection() as db:
            revision = db.execute("SELECT revision FROM change_sets WHERE kb_id='other' AND change_set_id=?", (pending,)).fetchone()[0]
        w.prep.pending.cancel('other', pending, expected_revision=revision)
        with pytest.raises(RegistrySchemaError, match='credential differs'):
            inventory_drop(str(root), 'old', 'old', gate['task_id'], _owner_credential='b2' * 32)
        saved = inventory_drop(str(root), 'old', 'old', gate['task_id'], _owner_credential=credential)
        with pytest.raises(RegistrySchemaError, match='credential differs'):
            inventory_drop(str(root), 'old', 'old', gate['task_id'], _owner_credential='b2' * 32)
        preview = drop_preview(str(root), 'old', 'old')
        plan = offline_cleanup.build_plan(w.pub.store, 'old', gate['task_id'],
            saved['snapshot'], saved['snapshot_sha256'], preview)
        with w.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            with pytest.raises(RegistrySchemaError, match='credential differs'):
                offline_cleanup.save(db, 'old', gate['task_id'], saved['snapshot_sha256'], plan, _owner_credential='b2' * 32)
            receipt = offline_cleanup.save(db, 'old', gate['task_id'], saved['snapshot_sha256'], plan, _owner_credential=credential)
            db.commit()
        frozen = saved['snapshot']['registry_primary_keys']['b3_admission_gate'][0]
        expected = maintenance_admission._supervised_digest(
            __import__('agentic_rag.registry.instance_lock', fromlist=['_binding'])._binding(root),
            'old', owner['epoch'], credential)
        assert frozen['epoch'] == owner['epoch'] and frozen['closed'] == 1
        assert frozen['owner_sha256'] == hashlib.sha256(expected.encode()).hexdigest()
        assert receipt['snapshot_sha256'] == saved['snapshot_sha256']
        assert credential not in str(receipt) and expected not in str(receipt)
        with pytest.raises(RegistrySchemaError, match='credential, owner or epoch'):
            maintenance_admission.recover_supervised(w.pub, 'old', 'b2' * 32, owner['instance_id'], owner['epoch'])
        with pytest.raises(RegistrySchemaError, match='credential, owner or epoch'):
            maintenance_admission.recover_supervised(w.pub, 'old', credential, owner['instance_id'], owner['epoch'] + 1)
        assert maintenance_admission.recover_supervised(w.pub, 'old', credential, owner['instance_id'], owner['epoch'])['status'] == 'owner_verified'
        with w.pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            assert offline_cleanup.get(db, 'old', gate['task_id'], _owner_credential=credential)['state'] == 'planned'
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
            db.rollback()



def test_bound_inventory_rejects_unsupervised_gate(tmp_path_factory):
    from agentic_rag.offline_cli import prepare_drop, inventory_drop
    from agentic_rag.registry import maintenance_admission
    from agentic_rag.registry.instance_lock import hold
    from test_b3_bound_cli import run
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'old').returncode == 0
    source = tmp / 'a.md'
    source.write_text('# synthetic receipt', encoding='utf-8')
    result = run(root, 'insert', '--kb', 'old', '--file', str(source))
    assert result.returncode == 0, (result.stdout, result.stderr)
    with hold(root):
        task = prepare_drop(str(root), 'old', 'old', _b_aware=True)['task_id']
        w = workflow(str(root))
        maintenance_admission.install(w.pub)
        maintenance_admission.close(w.pub, 'old')
        with pytest.raises(RegistrySchemaError, match='supervised admission owner'):
            inventory_drop(str(root), 'old', 'old', task)
        with w.pub.registry.connection() as db:
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='old'").fetchone()
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='synthetic_inventory_snapshots'").fetchone():
                assert db.execute("SELECT count(*) FROM synthetic_inventory_snapshots").fetchone()[0] == 0



def test_bound_supervised_real_drop_postcommit_retry(tmp_path_factory):
    import sqlite3
    from agentic_rag.registry import maintenance_admission
    from agentic_rag.registry.instance_lock import hold
    from test_b3_bound_cli import run
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'old').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    source = tmp / 'a.md'
    source.write_text('# synthetic supervised drop', encoding='utf-8')
    result = run(root, 'insert', '--kb', 'old', '--file', str(source))
    assert result.returncode == 0, (result.stdout, result.stderr)
    credential = 'a1' * 32
    with hold(root):
        w = workflow(str(root))
        owner = maintenance_admission.begin_supervised(w.pub, 'old', credential)
        before = w.pub.get_head('old')
        from agentic_rag.publication.manifest import digest
        pending = w.prep.pending.register('other', expected_head=w.pub.get_head('other'),
            changes=[{'action':'insert', 'name':'pending.md', 'source_sha256':digest(b'# pending'),
                      'processing_profile':'markdown'}])
        with pytest.raises(RegistrySchemaError, match='Unsettled changes'):
            execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential=credential)
        with w.pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM offline_drop_gates WHERE kb_id='old'").fetchone()
            rev = db.execute("SELECT revision FROM change_sets WHERE kb_id='other' AND change_set_id=?", (pending,)).fetchone()[0]
        w.prep.pending.cancel('other', pending, expected_revision=rev)
        with pytest.raises(RegistrySchemaError):
            execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential='b2'*32)
        assert w.pub.get_head('old') == before
        def fault(stage):
            if stage == 'after_registry_commit':
                raise RuntimeError('synthetic crash')
        partial = execute_drop(str(root), 'old', 'old', _b_aware=True,
                               _owner_credential=credential, _fault=fault)
        assert partial['status'] == 'partial', partial
        with w.pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='old'").fetchone()
            assert not db.execute("SELECT 1 FROM b3_admission_gate WHERE kb_id='old'").fetchone()
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
            maintenance_admission.verify(db)
            assert not db.execute('PRAGMA foreign_key_check').fetchone()
        with pytest.raises(RegistrySchemaError):
            execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential='b2'*32)
        extra = w.pub.store.root / w.pub.store._kb('old') / 'unexpected.txt'
        extra.write_text('synthetic extra', encoding='utf-8')
        with sqlite3.connect(root / 'fake-index.sqlite3') as db:
            indices_before = db.execute('SELECT count(*) FROM fake_indices').fetchone()[0]
        blocked = execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential=credential)
        assert blocked['status'] == 'partial' and 'Unknown cleanup file' in blocked['error']
        with sqlite3.connect(root / 'fake-index.sqlite3') as db:
            assert db.execute('SELECT count(*) FROM fake_indices').fetchone()[0] == indices_before
        extra.unlink()
        with w.pub.registry.connection() as db:
            db.execute('CREATE INDEX synthetic_unexpected ON knowledge_bases(name)')
        with pytest.raises(ValueError, match='Unknown Registry table, index, view or trigger'):
            execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential=credential)
        with sqlite3.connect(root / 'fake-index.sqlite3') as db:
            assert db.execute('SELECT count(*) FROM fake_indices').fetchone()[0] == indices_before
        with w.pub.registry.connection() as db:
            db.execute('DROP INDEX synthetic_unexpected')
        complete = execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential=credential)
        assert complete['status'] == 'deleted' and complete['task_id'] == partial['task_id']
        replay = execute_drop(str(root), 'old', 'old', _b_aware=True,
                              _owner_credential=credential, _receipt_id=partial['task_id'])
        assert replay['replayed'] and replay['task_id'] == partial['task_id']
        assert source.read_text(encoding='utf-8') == '# synthetic supervised drop'
        assert not (w.pub.store.root / w.pub.store._kb('old')).exists()
        with sqlite3.connect(root / 'fake-index.sqlite3') as db:
            assert db.execute('SELECT count(*) FROM fake_indices').fetchone()[0] == 0
        assert owner['destructive_ready'] is False



def test_bound_supervised_drop_os_crash_and_receipt_recovery(tmp_path_factory):
    import json
    import os
    import sqlite3
    import subprocess
    import sys
    from agentic_rag.registry import maintenance_admission
    from agentic_rag.registry.instance_lock import hold
    from test_b3_bound_cli import run
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'old').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    old_source = tmp / 'a.md'
    other_source = tmp / 'b.md'
    old_source.write_text('# synthetic old', encoding='utf-8')
    other_source.write_text('# protected other', encoding='utf-8')
    assert run(root, 'insert', '--kb', 'old', '--file', str(old_source)).returncode == 0
    assert run(root, 'insert', '--kb', 'other', '--file', str(other_source)).returncode == 0
    credential = 'a1' * 32
    with hold(root):
        w = workflow(str(root))
        owner = maintenance_admission.begin_supervised(w.pub, 'old', credential)
        other_owner = maintenance_admission.begin_supervised(w.pub, 'other', 'c3' * 32)
        other_head = w.pub.get_head('other')
    env = dict(os.environ, B3_SYNTHETIC_OWNER_TOKEN=credential)
    code = """import os,sys
from agentic_rag.offline_cli import execute_drop
from agentic_rag.registry.instance_lock import hold
def fault(stage):
    if stage == 'after_registry_commit':
        os._exit(17)
with hold(sys.argv[1]):
    execute_drop(sys.argv[1], 'old', 'old', _b_aware=True,
                 _owner_credential=os.environ['B3_SYNTHETIC_OWNER_TOKEN'], _fault=fault)
"""
    child = subprocess.run([sys.executable, '-B', '-c', code, str(root)],
                           capture_output=True, text=True, env=env, timeout=90)
    assert child.returncode == 17, (child.stdout, child.stderr)
    for supplied, epoch in (('b2'*32, owner['epoch']), (credential, owner['epoch'] + 1)):
        with pytest.raises((ValueError, RegistrySchemaError)):
            with hold(root, recovery=('old', supplied, owner['instance_id'], epoch), acknowledge_dirty=True):
                pass
    with hold(root, recovery=('old', credential, owner['instance_id'], owner['epoch']),
              acknowledge_dirty=True) as proof:
        assert proof['status'] == 'owner_verified_postcommit'
        w = workflow(str(root))
        assert w.pub.get_head('other') == other_head
        result = execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential=credential)
        assert result['status'] == 'deleted' and result['task_id'] == proof['task_id']
        replay = execute_drop(str(root), 'old', 'old', _b_aware=True,
                              _owner_credential=credential, _receipt_id=result['task_id'])
        assert replay['replayed']
        assert not (root / w.pub.store._kb('old')).exists()
        assert old_source.read_text(encoding='utf-8') == '# synthetic old'
        with sqlite3.connect(root / 'fake-index.sqlite3') as db:
            targets = [json.loads(row[0])['kb_id'] for row in db.execute('SELECT target FROM fake_indices')]
            assert 'old' not in targets and 'other' in targets
        with w.pub.registry.connection() as db:
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
            assert not db.execute("SELECT 1 FROM b3_admission_gate WHERE kb_id='old'").fetchone()
            other_gate = db.execute("SELECT epoch,closed FROM b3_admission_gate WHERE kb_id='other'").fetchone()
            assert tuple(other_gate) == (other_owner['epoch'], 1)
            maintenance_admission.verify(db)
            assert not db.execute('PRAGMA foreign_key_check').fetchone()
    replay_crash = """import os,sys
from agentic_rag.offline_cli import execute_drop
from agentic_rag.registry.instance_lock import hold
with hold(sys.argv[1]):
    result = execute_drop(sys.argv[1], 'old', 'old', _b_aware=True,
        _owner_credential=os.environ['B3_SYNTHETIC_OWNER_TOKEN'], _receipt_id=sys.argv[2])
    assert result['replayed']
    os._exit(19)
"""
    child = subprocess.run([sys.executable, '-B', '-c', replay_crash, str(root), result['task_id']],
                           capture_output=True, text=True, env=env, timeout=90)
    assert child.returncode == 19, (child.stdout, child.stderr)
    with hold(root, recovery=('old', credential, owner['instance_id'], owner['epoch']),
              acknowledge_dirty=True) as proof:
        assert proof['status'] == 'owner_verified_postcommit'
        again = execute_drop(str(root), 'old', 'old', _b_aware=True,
                             _owner_credential=credential, _receipt_id=result['task_id'])
        assert again['replayed']



def test_bound_supervised_mixed_drop_preserves_other_and_source(tmp_path_factory):
    import json
    import sqlite3
    from agentic_rag.registry import maintenance_admission
    from agentic_rag.registry.instance_lock import hold
    from test_b3_bound_cli import run
    tmp = tmp_path_factory.mktemp('x')
    root, site = tmp / 'i', tmp / 's'
    (site / 'n').mkdir(parents=True)
    pages = {'index.html':'<a href="n/p.md">B</a><a href="flat.md">C</a>',
             'n/p.md':'# rooted page'}
    for name, text in pages.items():
        (site / name).write_text(text, encoding='utf-8')
    flat, other = tmp / 'c.md', tmp / 'o.md'
    flat.write_text('# independent C', encoding='utf-8')
    other.write_text('# protected other KB', encoding='utf-8')
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'old').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    for args in (('old','--source-root',str(site),'--file_type','*.html','*.md','--recursive'),
                 ('old','--file',str(flat)), ('other','--file',str(other))):
        result = run(root, 'insert', '--kb', args[0], *args[1:])
        assert result.returncode == 0, (result.stdout, result.stderr)
    credential = 'a1' * 32
    with hold(root):
        w = workflow(str(root))
        old_head, other_head = w.pub.get_head('old'), w.pub.get_head('other')
        manifest = w.pub.get_manifest('old', old_head.active_publication_id)
        assert manifest.format == 'arp-publication-v2'
        assert 'resolved' in {r.status for r in manifest.relations}
        from agentic_rag.registry.link_snapshots import analyze_current
        snapshot = analyze_current(w.pub, 'old')
        assert snapshot['publication_id'] == old_head.active_publication_id
        maintenance_admission.begin_supervised(w.pub, 'old', credential)
        result = execute_drop(str(root), 'old', 'old', _b_aware=True, _owner_credential=credential)
        assert result['status'] == 'deleted', result
        assert w.pub.get_head('other') == other_head
        with w.pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='old'").fetchone()
            assert not db.execute("SELECT 1 FROM b3_version_roots WHERE kb_id='old'").fetchone()
            assert not db.execute("SELECT 1 FROM b2_link_snapshots WHERE kb_id='old'").fetchone()
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
            assert not db.execute('PRAGMA foreign_key_check').fetchone()
            maintenance_admission.verify(db)
        with sqlite3.connect(root / 'fake-index.sqlite3') as db:
            targets = [json.loads(row[0])['kb_id'] for row in db.execute('SELECT target FROM fake_indices')]
            assert 'old' not in targets and 'other' in targets
    for name, text in pages.items():
        assert (site / name).read_text(encoding='utf-8') == text
    result = run(root, 'query', '--kb', 'other', '--text', 'protected other KB')
    assert result.returncode == 0 and 'protected other KB' in result.stdout, (result.stdout, result.stderr)
