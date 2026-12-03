"""Cooperative lock on fresh synthetic Registry and Fake index."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from agentic_rag.offline_cli import initialize, PersistentFakeIndex
from agentic_rag.registry import Registry
from agentic_rag.registry.instance_lock import hold

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows lock required')


def child(root, code):
    return subprocess.run([sys.executable, '-B', '-c', code, str(root)],
                          capture_output=True, text=True, timeout=30)


def test_bound_instance_requires_owner_in_both_processes(tmp_path):
    root = tmp_path / 'i'
    initialize(str(root), bound_instance=True)
    registry = Registry(root / 'registry.sqlite3')
    with pytest.raises(ValueError, match='lifetime lock'):
        with registry.connection():
            pass
    code = """
import sys
from pathlib import Path
from agentic_rag.registry import Registry
from agentic_rag.offline_cli import PersistentFakeIndex
from agentic_rag.assets import AssetStore
from agentic_rag.registry.instance_lock import hold
root = Path(sys.argv[1])
try:
    with hold(root): pass
except OSError: pass
else: raise AssertionError('second process acquired lock')
for action in (lambda: Registry(root/'registry.sqlite3').connection().__enter__(),
               lambda: PersistentFakeIndex(root),
               lambda: AssetStore(root)._safe(root / 'example')):
    try: action()
    except ValueError as e: assert 'lifetime lock' in str(e)
    else: raise AssertionError('unguarded access succeeded')
"""
    with hold(root):
        with registry.connection() as db:
            assert db.execute('SELECT 1').fetchone()[0] == 1
        PersistentFakeIndex(root)._connect().close()
        result = child(root, code)
        assert result.returncode == 0, (result.stdout, result.stderr)
        with pytest.raises((ValueError, OSError)):
            with hold(root):
                pass
    with hold(root):
        with registry.connection():
            pass


def test_crash_retains_dirty_state_and_replaced_file_is_rejected(tmp_path):
    root = tmp_path / 'i'
    initialize(str(root), bound_instance=True)
    result = child(root, """
import os, sys
from agentic_rag.registry.instance_lock import hold
with hold(sys.argv[1]):
    os._exit(7)
""")
    assert result.returncode == 7
    with pytest.raises(ValueError, match='did not exit cleanly'):
        with hold(root):
            pass
    root2 = tmp_path / 'j'
    initialize(str(root2), bound_instance=True)
    (root2 / '.synthetic-offline').rename(root2 / 'old-marker')
    (root2 / '.synthetic-offline').write_text('agentic-rag-offline-synthetic-v1', encoding='ascii')
    with pytest.raises(ValueError, match='identity changed'):
        with hold(root2):
            pass


def test_bound_instance_cannot_adopt_existing_root(tmp_path):
    root = tmp_path / 'i'
    initialize(str(root))
    with pytest.raises(ValueError, match='new, nonexistent'):
        initialize(str(root), bound_instance=True)
