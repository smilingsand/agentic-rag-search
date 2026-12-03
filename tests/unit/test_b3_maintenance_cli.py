"""Maintenance CLI stays fail-closed where legacy operations are untracked."""
import hashlib
import json
import subprocess
import sys
from test_r2a6_subprocess_cli import offline_cli


def call(root,action):
    return subprocess.run([sys.executable,'-B',str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'),action,
                           '--kb','demo','--storage-root',str(root)],capture_output=True,text=True,timeout=30)


def test_status_works_and_begin_end_refuse_before_mutation(offline_cli):
    parent,root,run=offline_cli
    run('init','--kb','demo');run('new','--kb','demo')
    path=root/'registry.sqlite3'
    before=hashlib.sha256(path.read_bytes()).hexdigest()
    status=call(root,'b3-maintenance-status')
    assert status.returncode==0,(status.stdout,status.stderr)
    assert json.loads(status.stdout)['destructive_ready'] is False
    for action in ('b3-maintenance-begin','b3-maintenance-end'):
        result=call(root,action)
        assert result.returncode==2 and 'unregistered processes' in result.stderr
        assert not result.stdout
    assert hashlib.sha256(path.read_bytes()).hexdigest()==before
    help_result=subprocess.run([sys.executable,'-B',str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'),'--help'],capture_output=True,text=True,timeout=20)
    assert help_result.returncode==0 and 'b3-maintenance-begin' in help_result.stdout
