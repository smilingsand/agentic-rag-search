"""Operator-supervised continuity and credential-gated synthetic Drop."""
import json
import os
import subprocess
import sys
import pytest

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows instance lock required')
TOKEN = 'a1' * 32
BAD = 'b2' * 32


def call(root, action, *args, token=TOKEN):
    env = dict(os.environ, B3_SYNTHETIC_OWNER_TOKEN=token)
    return subprocess.run([sys.executable, '-B', str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'), action,
        '--offline-test', '--bound-instance', '--storage-root', str(root), *args],
        capture_output=True, text=True, env=env, timeout=90)


def initialize(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    for action, args in [('init', ()), ('new', ('--kb', 'demo')), ('new', ('--kb', 'other'))]:
        result = call(root, action, *args)
        assert result.returncode == 0, (result.stdout, result.stderr)
    source = tmp / 'a.md'
    source.write_text('# synthetic', encoding='utf-8')
    result = call(root, 'insert', '--kb', 'demo', '--file', str(source))
    assert result.returncode == 0, (result.stdout, result.stderr)
    return root


def recover(root, data, *args, token=TOKEN):
    return call(root, 'b3-maintenance-recover', '--kb', 'demo', '--confirm', 'demo',
        '--instance-id', data['instance_id'], '--epoch', str(data['epoch']), *args, token=token)


def test_supervised_cli_handoff_and_dirty_crash(tmp_path_factory):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.instance_lock import hold
    root = initialize(tmp_path_factory)
    result = call(root, 'b3-maintenance-begin', '--kb', 'demo', '--confirm', 'demo')
    assert result.returncode == 0, (result.stdout, result.stderr)
    data = json.loads(result.stdout)
    assert data['status'] == 'closed' and data['destructive_ready'] is False
    assert data['drop_authorization'] == 'not_evaluated'
    assert data['maintenance_state'] == 'admission_closed'
    assert TOKEN not in result.stdout and TOKEN not in result.stderr
    with hold(root):
        pub = workflow(str(root)).pub
        with pub.registry.connection() as db:
            row = db.execute("SELECT owner_id,epoch,closed FROM b3_admission_gate WHERE kb_id='demo'").fetchone()
            assert row['owner_id'] != TOKEN and len(row['owner_id']) == 64
            assert row['epoch'] == data['epoch'] and row['closed'] == 1
            stored_owner = row['owner_id']
        from agentic_rag.registry import maintenance_admission
        from agentic_rag.registry.migrations import RegistrySchemaError
        with pytest.raises(RegistrySchemaError, match='legacy API'):
            maintenance_admission.reopen(pub, {'kb_id':'demo', 'epoch':data['epoch'], 'owner_id':stored_owner})
    wrong = recover(root, data, '--acknowledge-dirty', token=BAD)
    assert wrong.returncode != 0 and BAD not in wrong.stderr
    wrong_epoch = recover(root, dict(data, epoch=data['epoch']+1), '--acknowledge-dirty')
    assert wrong_epoch.returncode != 0
    wrong_instance = recover(root, dict(data, instance_id='0'*32), '--acknowledge-dirty')
    assert wrong_instance.returncode != 0
    correct = recover(root, data, '--acknowledge-dirty')
    assert correct.returncode == 0 and json.loads(correct.stdout)['destructive_ready'] is False
    crash = subprocess.run([sys.executable, '-B', '-c', """import os,sys
from agentic_rag.registry.instance_lock import hold
with hold(sys.argv[1]):
    os._exit(7)
""", str(root)], capture_output=True, text=True, timeout=30)
    assert crash.returncode == 7
    assert recover(root, data).returncode != 0
    assert recover(root, data, '--acknowledge-dirty', token=BAD).returncode != 0
    valid = recover(root, data, '--acknowledge-dirty')
    assert valid.returncode == 0, (valid.stdout, valid.stderr)
    assert json.loads(valid.stdout)['status'] == 'owner_verified'
    denied = call(root, 'drop', '--kb', 'demo', '--force', '--experimental-b', token=BAD)
    assert denied.returncode != 0
    assert recover(root, data, '--acknowledge-dirty').returncode == 0
    dropped = call(root, 'drop', '--kb', 'demo', '--force', '--experimental-b')
    assert dropped.returncode == 0, (dropped.stdout, dropped.stderr)


def test_recovery_rejects_crashed_other_kb_lease(tmp_path_factory):
    root = initialize(tmp_path_factory)
    begin = call(root, 'b3-maintenance-begin', '--kb', 'demo', '--confirm', 'demo')
    assert begin.returncode == 0, (begin.stdout, begin.stderr)
    data = json.loads(begin.stdout)
    crash = subprocess.run([sys.executable, '-B', '-c', """import os,sys
from agentic_rag.offline_cli import workflow
from agentic_rag.registry.instance_lock import hold
from agentic_rag.registry.maintenance_admission import operation
with hold(sys.argv[1]):
    pub = workflow(sys.argv[1]).pub
    with operation(pub, 'other', 'query'):
        os._exit(9)
""", str(root)], capture_output=True, text=True, timeout=30)
    assert crash.returncode == 9, (crash.stdout, crash.stderr)
    result = recover(root, data, '--acknowledge-dirty')
    assert result.returncode != 0 and 'lease' in result.stderr.lower()



def test_begin_rejects_unknown_schema_and_plain_boolean_recovery(tmp_path_factory):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.instance_lock import hold
    root = initialize(tmp_path_factory)
    with hold(root):
        pub = workflow(str(root)).pub
        with pub.registry.connection() as db:
            db.execute('CREATE INDEX foreign_unknown_index ON knowledge_bases(name)')
    rejected = call(root, 'b3-maintenance-begin', '--kb', 'demo', '--confirm', 'demo')
    assert rejected.returncode != 0 and 'unknown registry' in rejected.stderr.lower()
    assert TOKEN not in rejected.stderr
    with pytest.raises(ValueError, match='Invalid dirty recovery'):
        with hold(root, recovery=True, acknowledge_dirty=True):
            pass


def test_begin_rejects_active_query_session(tmp_path_factory):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.instance_lock import hold
    from agentic_rag.sessions import SessionService
    root = initialize(tmp_path_factory)
    with hold(root):
        w = workflow(str(root))
        sessions = SessionService.for_offline_tests(w.pub.registry, w.pub.store, w.backend)
        sessions.create_session('demo', operation_id='synthetic', token='x' * 40)
    rejected = call(root, 'b3-maintenance-begin', '--kb', 'demo', '--confirm', 'demo')
    assert rejected.returncode != 0 and 'active sessions' in rejected.stderr.lower()
    assert TOKEN not in rejected.stderr



def test_recovery_rejects_unknown_schema_without_clearing_dirty(tmp_path_factory):
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry.instance_lock import hold
    root = initialize(tmp_path_factory)
    begin = call(root, 'b3-maintenance-begin', '--kb', 'demo', '--confirm', 'demo')
    assert begin.returncode == 0, (begin.stdout, begin.stderr)
    data = json.loads(begin.stdout)
    with hold(root):
        pub = workflow(str(root)).pub
        with pub.registry.connection() as db:
            db.execute('CREATE INDEX foreign_recovery_index ON knowledge_bases(name)')
    result = recover(root, data, '--acknowledge-dirty')
    assert result.returncode != 0 and 'unknown registry' in result.stderr.lower()
    assert TOKEN not in result.stderr
    assert (root / '.b3-instance.lock').read_bytes() == b'1'
