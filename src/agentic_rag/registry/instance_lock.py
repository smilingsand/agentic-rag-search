"""Cooperative Windows lock for new synthetic instances; not a security boundary."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
from uuid import uuid4
from agentic_rag.config import checked_local_path
from agentic_rag.storage_paths import PROJECT_ROOT

LOCK = '.b3-instance.lock'
BINDING = '.b3-instance.json'
_held = {}


def _root(root):
    root = Path(root).absolute()
    checked_local_path(PROJECT_ROOT / 'codex', root)
    if not root.is_dir() or root.resolve() != root:
        raise ValueError('Instance root must be a real isolated directory')
    return root


def _identity(path):
    checked_local_path(PROJECT_ROOT / 'codex', path)
    info = path.stat()
    if path.is_file() and info.st_nlink != 1:
        raise ValueError('Instance file is hard linked')
    return [info.st_dev, info.st_ino]


def _binding(root):
    path = root / BINDING
    checked_local_path(root, path)
    data = json.loads(path.read_text(encoding='utf-8'))
    if set(data) != {'id', 'epoch', 'root', 'marker', 'lock', 'registry', 'index'}:
        raise ValueError('Unknown instance binding')
    for name, item in (('root', root), ('marker', root / '.synthetic-offline'),
                       ('lock', root / LOCK), ('registry', root / 'registry.sqlite3'),
                       ('index', root / 'fake-index.sqlite3')):
        if data[name] != _identity(item):
            raise ValueError('Instance file identity changed: ' + name)
    return data


def require(root):
    root = Path(root).absolute()
    lock, binding = root / LOCK, root / BINDING
    if not lock.exists() and not binding.exists():
        return
    root = _root(root)
    state = _held.get(str(root))
    if state is None or state['pid'] != os.getpid():
        raise ValueError('Bound instance requires its process lifetime lock')
    if _identity(lock) != state['lock_identity'] or _identity(root) != state['root_identity']:
        raise ValueError('Instance lock or root identity changed')
    if state['provisioning']:
        if binding.exists():
            raise ValueError('Unexpected binding during provisioning')
    elif _binding(root) != state['binding']:
        raise ValueError('Instance binding changed')


@contextmanager
def hold(root, *, create=False, recovery=None, acknowledge_dirty=False):
    """Hold until exit; abnormal exit leaves a persistent dirty marker."""
    if os.name != 'nt':
        raise ValueError('Bound instances currently require Windows')
    if (type(acknowledge_dirty) is not bool or (recovery is None and acknowledge_dirty)
            or (recovery is not None and (create or not acknowledge_dirty
                or not isinstance(recovery, tuple) or len(recovery) != 4))):
        raise ValueError('Invalid dirty recovery request')
    import msvcrt
    root = _root(root)
    key = str(root)
    if key in _held:
        raise ValueError('Instance already held by this process')
    path = root / LOCK
    checked_local_path(root, path)
    if create and {p.name for p in root.iterdir()} != {'.synthetic-offline'}:
        raise ValueError('Instance creation requires a fresh synthetic root')
    stream = path.open('x+b' if create else 'r+b')
    locked = False
    try:
        if create:
            stream.write(b'0'); stream.flush(); os.fsync(stream.fileno())
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        locked = True
        opened = os.fstat(stream.fileno())
        if _identity(path) != [opened.st_dev, opened.st_ino]:
            raise ValueError('Instance lock was replaced')
        stream.seek(0)
        previous = stream.read()
        if create:
            if (root / BINDING).exists():
                raise ValueError('Cannot adopt an existing binding')
            data = None
        else:
            if previous != b'0' and not (recovery is not None and previous == b'1'):
                raise ValueError('Instance owner did not exit cleanly')
            data = _binding(root)
        stream.seek(0); stream.write(b'1'); stream.truncate()
        stream.flush(); os.fsync(stream.fileno())
        _held[key] = {'pid': os.getpid(), 'provisioning': create, 'binding': data,
                      'root_identity': _identity(root), 'lock_identity': _identity(path)}
        try:
            verified = None
            if recovery is not None:
                # Validate existing state before a workflow factory can install
                # or repair any missing schema during dirty-owner recovery.
                from agentic_rag.assets import AssetStore
                from agentic_rag.registry import Registry, maintenance_admission, offline_drop_gate, pending_preparation_schema
                from agentic_rag.registry.offline_disposal_rehearsal import _preflight_b_drop
                kb_id, credential, instance_id, epoch = recovery
                registry, store = Registry(root / 'registry.sqlite3'), AssetStore(root)
                with registry.connection() as db:
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        maintenance_admission.verify(db)
                        offline_drop_gate.verify(db)
                        if not pending_preparation_schema.preparation_enabled(db):
                            raise ValueError('Prepared publication schema required')
                        _preflight_b_drop(db, kb_id, store)
                        exists = bool(db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone())
                        if not exists:
                            from agentic_rag.registry.offline_cleanup import get as get_cleanup
                            from agentic_rag.registry.drop_inventory import load as load_inventory
                            binding = _binding(root)
                            if instance_id != binding['id'] or type(epoch) is not int or epoch < 1:
                                raise ValueError('Instance identity or epoch differs')
                            tasks = db.execute("SELECT task_id FROM synthetic_cleanup_plans WHERE kb_key=? AND state IN ('registry_deleted','complete') ORDER BY task_id", (kb_id,)).fetchall()
                            if len(tasks) != 1:
                                raise ValueError('One exact postcommit cleanup receipt required')
                            receipt = get_cleanup(db, kb_id, tasks[0][0], _owner_credential=credential)
                            if receipt is None or receipt['state'] not in ('registry_deleted', 'complete'):
                                raise ValueError('Exact postcommit cleanup receipt required')
                            inventory = load_inventory(db, kb_id, receipt['task_id'])
                            gates = inventory['snapshot']['registry_primary_keys'].get('b3_admission_gate', [])
                            if len(gates) != 1 or gates[0]['epoch'] != epoch:
                                raise ValueError('Receipt epoch differs')
                            verified = {'status':'owner_verified_postcommit', 'kb_id':kb_id,
                                        'epoch':epoch, 'instance_id':instance_id,
                                        'task_id':receipt['task_id'], 'destructive_ready':False}
                    finally:
                        db.rollback()
                if exists:
                    from agentic_rag.offline_cli import workflow
                    verified = maintenance_admission.recover_supervised(
                        workflow(str(root)).pub, kb_id, credential, instance_id, epoch)
            yield verified
        except BaseException:
            raise
        else:
            if create:
                require(root)
                data = {'id': uuid4().hex, 'epoch': uuid4().hex, 'root': _identity(root),
                        'marker': _identity(root / '.synthetic-offline'), 'lock': _identity(path),
                        'registry': _identity(root / 'registry.sqlite3'),
                        'index': _identity(root / 'fake-index.sqlite3')}
                with (root / BINDING).open('x', encoding='utf-8') as output:
                    json.dump(data, output, sort_keys=True)
                    output.flush(); os.fsync(output.fileno())
                _held[key]['provisioning'] = False
                _held[key]['binding'] = data
            require(root)
            stream.seek(0); stream.write(b'0'); stream.truncate()
            stream.flush(); os.fsync(stream.fileno())
        finally:
            _held.pop(key, None)
    finally:
        if locked:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        stream.close()
