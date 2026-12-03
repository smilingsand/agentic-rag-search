"""Demonstrate the existing uncooperative-client boundary, not a drain permit."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from agentic_rag.registry import Registry


@pytest.mark.skipif(os.name != 'nt', reason='Windows byte-range locking test')
def test_separate_lock_does_not_block_existing_registry_entry(tmp_path):
    import msvcrt

    registry = Registry(tmp_path / 'registry.sqlite3')
    registry.initialize()
    lock_path = tmp_path / 'instance.lock'
    with lock_path.open('x+b') as lock:
        lock.write(b'0')
        lock.flush()
        lock.seek(0)
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            script = '''
import msvcrt, sys
from pathlib import Path
from agentic_rag.registry import Registry
with open(sys.argv[1], 'r+b') as lock:
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        pass
    else:
        raise AssertionError('second process acquired held lock')
with Registry(Path(sys.argv[2])).connection() as db:
    db.execute('BEGIN IMMEDIATE')
    db.rollback()
print('registry writer acquired without instance lock')
'''
            result = subprocess.run(
                [sys.executable, '-B', '-c', script, str(lock_path), str(registry.path)],
                capture_output=True, text=True, timeout=30,
            )
            assert result.returncode == 0, (result.stdout, result.stderr)
            assert 'registry writer acquired without instance lock' in result.stdout
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
