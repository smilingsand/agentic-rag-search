"""Real Windows filesystem tests in codex; no workspace KB data is touched."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier

import pytest

from agentic_rag.assets import (
    AssetStore, AssetStoreError, AssetConflict, AssetIntegrityError, AssetPathError,
    AssetMissing, AssetSizeError,
)
from agentic_rag.assets import windows_io
from agentic_rag.assets.store import DEFAULT_ROOT, PROJECT_ROOT
from agentic_rag.domain.contracts import AssetRef, KnowledgeBase, KBScopeViolation
from agentic_rag.registry import Registry


def digest(data):
    return hashlib.sha256(data).hexdigest()


@pytest.fixture
def store(tmp_path):
    return AssetStore(tmp_path / 'knowledge_bases')


def path_for(store, ref):
    path = store.root.joinpath(*ref.storage_ref.split('/'))
    assert path.absolute().is_relative_to(PROJECT_ROOT / 'codex')
    return path


def expected_source(store, kb='a', data=b'synthetic'):
    return store._source_ref(kb, digest(data))


def test_as_01_02_08_23_source_bytes_hash_and_idempotence(store):
    data = b'Original synthetic source\n'
    ref = store.put_source('a', data)
    target = path_for(store, ref)
    before = target.stat()
    assert target.read_bytes() == data
    assert ref.sha256 == digest(data)
    assert ref.asset_id == 'source-' + ref.sha256
    assert ref.storage_ref == f'kb_61/sources/sha256/{ref.sha256[:2]}/{ref.sha256}'
    assert not Path(ref.storage_ref).is_absolute()
    assert store.put_source('a', data) == ref
    after = target.stat()
    assert (before.st_ino, before.st_mtime_ns) == (after.st_ino, after.st_mtime_ns)
    assert store.read_asset('a', ref) == data
    result = store.verify_asset('a', ref)
    assert (result.kind, result.size_bytes, result.actual_sha256) == ('source', len(data), ref.sha256)


def test_as_03_same_hash_different_kbs_and_case_are_isolated(store):
    refs = [store.put_source(kb, b'same bytes') for kb in ('a', 'b', 'A')]
    assert len({r.sha256 for r in refs}) == 1
    assert len({path_for(store, r).stat().st_ino for r in refs}) == 3
    for ref in refs:
        assert store.read_asset(ref.kb_id, ref) == b'same bytes'
    assert refs[0].storage_ref != refs[2].storage_ref


@pytest.mark.parametrize('kind,data,directory', [('markdown', b'# Original\n', 'markdown'),
                                               ('docling_json', b'{"synthetic":true}', 'docling-json')])
def test_as_04_05_06_24_derived_kind_mapping(store, kind, data, directory):
    ref = store.put_derived('a', 'asset1', kind, data)
    target = path_for(store, ref)
    before = target.stat()
    assert ref.asset_id == 'asset1'
    assert ref.storage_ref == f'kb_61/derived/{directory}/617373657431'
    assert target.read_bytes() == data
    assert store.put_derived('a', 'asset1', kind, data) == ref
    assert target.stat().st_ino == before.st_ino
    assert store.verify_asset('a', ref).kind == kind
    assert store.read_asset('a', ref) == data


def test_as_07_21_same_derived_id_cannot_change_hash_or_kind(store):
    ref = store.put_derived('a', 'stable', 'markdown', b'first')
    before = path_for(store, ref).stat()
    with pytest.raises(AssetConflict):
        store.put_derived('a', 'stable', 'markdown', b'second')
    with pytest.raises(AssetConflict):
        store.put_derived('a', 'stable', 'docling_json', b'first')
    assert store.read_asset('a', ref) == b'first'
    assert path_for(store, ref).stat().st_mtime_ns == before.st_mtime_ns
    upper = store.put_derived('a', 'Stable', 'markdown', b'another ID')
    assert upper.storage_ref != ref.storage_ref  # no Windows case aliasing


@pytest.mark.parametrize('derived', [False, True])
def test_as_09_read_always_rechecks_content_and_missing_file(store, derived):
    ref = store.put_derived('a', 'asset1', 'markdown', b'original') if derived else store.put_source('a', b'original')
    assert store.verify_asset('a', ref).actual_sha256 == ref.sha256
    target = path_for(store, ref)
    target.write_bytes(b'corrupt!')
    with pytest.raises(AssetIntegrityError):
        store.read_asset('a', ref)
    with pytest.raises(AssetIntegrityError):
        store.verify_asset('a', ref)
    saved = target.with_name(target.name + '.saved')
    assert saved.is_relative_to(PROJECT_ROOT / 'codex')
    target.rename(saved)
    with pytest.raises(AssetMissing):
        store.read_asset('a', ref)


@pytest.mark.parametrize('change', [
    {'sha256': 'invalid'}, {'sha256': '0' * 64}, {'asset_id': 'wrong'},
    {'storage_ref': '../AGENTS.md'}, {'storage_ref': '/Windows/win.ini'},
    {'storage_ref': 'C:/Windows/win.ini'}, {'storage_ref': 'kb_62/sources/sha256/00/' + '0' * 64},
    {'storage_ref': 'registry.sqlite3'}, {'storage_ref': 'kb_61/work/asset-store/not-committed.part'},
    {'storage_ref': 'kb_61/derived/_claims/617373657431.json'},
    {'storage_ref': 'kb_61\\sources\\sha256\\00\\blob'},
])
def test_as_10_12_invalid_ref_hash_or_storage_cannot_open_arbitrary_paths(store, change):
    ref = store.put_source('a', b'data')
    with pytest.raises((AssetPathError, AssetIntegrityError)):
        store.read_asset('a', ref.model_copy(update=change))


def test_as_11_cross_kb_ref_rejected(store):
    ref = store.put_source('a', b'data')
    with pytest.raises(KBScopeViolation):
        store.read_asset('b', ref)
    with pytest.raises(AssetPathError):
        store.read_asset('b', ref.model_copy(update={'kb_id': 'b'}))


def test_as_13_junction_parent_is_rejected_before_read_or_write(store, tmp_path):
    import _winapi
    outside = tmp_path / 'isolated-other-directory'
    outside.mkdir()
    sentinel = outside / 'sentinel'
    sentinel.write_bytes(b'unchanged')
    store.root.mkdir()
    junction = store.root / 'kb_61'
    _winapi.CreateJunction(str(outside), str(junction))
    assert junction.is_junction()
    with pytest.raises(AssetPathError):
        store.put_source('a', b'synthetic')
    with pytest.raises(AssetPathError):
        store.read_asset('a', expected_source(store))
    assert sentinel.read_bytes() == b'unchanged'


def test_as_13_final_symlink_is_rejected_when_creation_is_permitted(store, tmp_path):
    outside = tmp_path / 'isolated-original'
    outside.write_bytes(b'synthetic')
    ref = expected_source(store)
    target = path_for(store, ref)
    target.parent.mkdir(parents=True)
    try:
        target.symlink_to(outside)
    except OSError as error:
        if getattr(error, 'winerror', None) == 1314:
            pytest.skip('Windows does not grant symlink creation privilege; junction test still exercises reparse refusal')
        raise
    with pytest.raises(AssetPathError):
        store.read_asset('a', ref)
    with pytest.raises(AssetPathError):
        store.put_source('a', b'synthetic')
    assert outside.read_bytes() == b'synthetic'


def test_existing_target_hardlink_or_directory_is_rejected(store, tmp_path):
    ref = store.put_source('a', b'data')
    os.link(path_for(store, ref), tmp_path / 'alias')
    with pytest.raises(AssetPathError):
        store.read_asset('a', ref)
    with pytest.raises(AssetPathError):
        store.put_source('a', b'data')
    other = expected_source(store, data=b'directory')
    path_for(store, other).mkdir(parents=True)
    with pytest.raises(AssetPathError):
        store.put_source('a', b'directory')


@pytest.mark.parametrize('point', ['before_stage', 'mid_write', 'before_publish'])
def test_as_14_15_faulted_staging_never_becomes_committed_source(store, point):
    data = b'synthetic-' * 10000  # multiple chunks, so mid_write really is partial
    ref = expected_source(store, data=data)

    def crash(stage, path):
        if stage == point:
            raise RuntimeError('injected write interruption')

    with pytest.raises(RuntimeError, match='injected'):
        store.put_source('a', data, _fault=crash)
    assert not path_for(store, ref).exists()
    parts = list(store.root.rglob('*.part'))
    if point == 'before_stage':
        assert not parts
    elif point == 'mid_write':
        assert len(parts) == 1 and 0 < parts[0].stat().st_size < len(data)
    else:
        assert len(parts) == 1 and parts[0].read_bytes() == data
    with pytest.raises(AssetMissing):
        store.read_asset('a', ref)
    assert store.put_source('a', data) == ref


def test_failed_derived_claim_is_resumable_but_not_a_committed_asset(store):
    def crash(stage, path):
        if stage == 'after_claim':
            raise RuntimeError('claim persisted, payload not yet published')

    with pytest.raises(RuntimeError):
        store.put_derived('a', 'asset1', 'markdown', b'data', _fault=crash)
    ref = store._derived_ref('a', 'asset1', 'markdown', digest(b'data'))
    assert not path_for(store, ref).exists()
    assert store._claim_path(ref).is_file()
    with pytest.raises(AssetMissing):
        store.read_asset('a', ref)
    assert store.put_derived('a', 'asset1', 'markdown', b'data') == ref


@pytest.mark.parametrize('derived', [False, True])
def test_as_16_post_commit_response_loss_recovers_same_ref(store, derived):
    def lost(stage, path):
        if stage == 'after_publish':
            assert path.read_bytes() == b'data'
            raise ConnectionError('response lost')

    def put(fault=None):
        return store.put_derived('a', 'asset1', 'markdown', b'data', _fault=fault) if derived else store.put_source('a', b'data', _fault=fault)

    with pytest.raises(ConnectionError):
        put(lost)
    ref = put()
    assert AssetStore(store.root).read_asset('a', ref) == b'data'


def test_as_17_concurrent_source_threads_are_idempotent(store):
    barrier = Barrier(2, timeout=5)

    def put():
        def ready(stage, path):
            if stage == 'before_publish':
                barrier.wait()
        return AssetStore(store.root).put_source('a', b'concurrent data' * 5000, _fault=ready)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(put) for _ in range(2)]
        refs = [future.result(timeout=10) for future in futures]
    assert refs[0] == refs[1]
    assert store.read_asset('a', refs[0]) == b'concurrent data' * 5000
    assert len(list((store.root / 'kb_61' / 'sources').rglob(refs[0].sha256))) == 1


@pytest.mark.parametrize('other_kind', ['markdown', 'docling_json'])
def test_as_18_concurrent_derived_identity_has_only_one_winner(store, other_kind):
    barrier = Barrier(2, timeout=5)

    def put(kind, data):
        def ready(stage, path):
            if stage == 'before_publish':
                barrier.wait()
        try:
            return AssetStore(store.root).put_derived('a', 'shared', kind, data, _fault=ready)
        except AssetConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(put, 'markdown', b'left'), pool.submit(put, other_kind, b'right')]
        results = [future.result(timeout=10) for future in futures]
    winner = [ref for ref in results if ref is not None]
    assert len(winner) == 1
    assert store.read_asset('a', winner[0]) in (b'left', b'right')
    assert path_for(store, winner[0]).stat().st_size in (4, 5)


def _source_process(root, barrier, queue):
    try:
        store = AssetStore(Path(root))
        barrier.wait(timeout=10)
        ref = store.put_source('a', b'process data' * 5000)
        queue.put(('ok', ref.model_dump()))
    except Exception as error:
        queue.put(('error', type(error).__name__))


def test_as_17_independent_processes_publish_same_source(store):
    ctx = multiprocessing.get_context('spawn')
    barrier, queue = ctx.Barrier(2), ctx.Queue()
    processes = [ctx.Process(target=_source_process, args=(str(store.root), barrier, queue)) for _ in range(2)]
    try:
        for process in processes:
            process.start()
        results = [queue.get(timeout=20) for _ in processes]
        for process in processes:
            process.join(timeout=10)
            assert process.exitcode == 0
        assert [status for status, _ in results] == ['ok', 'ok']
        refs = [AssetRef.model_validate(value) for _, value in results]
        assert refs[0] == refs[1]
        assert store.read_asset('a', refs[0]) == b'process data' * 5000
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
        queue.close()


def test_as_19_independent_interpreter_reopens_source_and_derived(store):
    refs = [store.put_source('a', b'source'), store.put_derived('a', 'asset1', 'markdown', b'derived')]
    code = '''
from pathlib import Path
import json,sys
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import AssetRef
s=AssetStore(Path(sys.argv[1]))
refs=[AssetRef.model_validate(value) for value in json.loads(sys.argv[2])]
assert s.read_asset('a', refs[0]) == b'source'
assert s.read_asset('a', refs[1]) == b'derived'
print('reopened and verified')
'''
    result = subprocess.run([sys.executable, '-c', code, str(store.root), json.dumps([r.model_dump() for r in refs])],
                            cwd=PROJECT_ROOT, capture_output=True, text=True, timeout=10, check=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    assert result.stdout.strip() == 'reopened and verified'


@pytest.mark.parametrize('kb,asset,kind', [('', 'a', 'markdown'), ('../x', 'a', 'markdown'),
    ('a/b', 'a', 'markdown'), ('a', '../x', 'markdown'), ('a', 'x:y', 'markdown'),
    ('a', 'x', 'classification'), ('a', 'source-reserved', 'markdown'), ('a', 'x', '../markdown'),
    ('a', 'x' * 97, 'markdown')])
def test_as_20_invalid_identifiers_or_kind_rejected_before_writing(store, kb, asset, kind):
    with pytest.raises(AssetPathError):
        store.put_derived(kb, asset, kind, b'data')
    assert not store.root.exists()


def test_as_22_size_limits_and_empty_asset(store):
    small = AssetStore(store.root, max_asset_bytes=4)
    ref = small.put_source('a', b'abcd')
    assert small.read_asset('a', ref) == b'abcd'
    with pytest.raises(AssetSizeError):
        small.put_source('a', b'abcde')
    with pytest.raises(AssetSizeError):
        small.put_derived('a', 'large', 'markdown', b'abcde')
    with pytest.raises(TypeError):
        small.put_source('a', 'not bytes')
    path_for(store, ref).write_bytes(b'too large')
    with pytest.raises(AssetSizeError):
        small.read_asset('a', ref)
    empty = small.put_source('a', b'')
    assert empty.sha256 == digest(b'') and small.read_asset('a', empty) == b''


def test_registry_bridge_keeps_registration_distinct_from_real_hash_verification(store, tmp_path):
    ref = store.put_source('a', b'bridge source')
    registry = Registry(tmp_path / 'registry.sqlite3')
    registry.initialize()
    with registry.transaction() as repo:
        repo.create_knowledge_base(KnowledgeBase(kb_id='a', name='Synthetic', status='active', config_revision='1'))
        repo.register_asset(ref)
    with registry.transaction() as repo:
        recovered = repo.get_asset('a', ref.asset_id)
        assert repo.asset_registration_state('a', ref.asset_id) == 'registered'
    assert store.read_asset('a', recovered) == b'bridge source'
    path_for(store, ref).write_bytes(b'corrupted')
    with registry.transaction() as repo:
        assert repo.get_asset('a', ref.asset_id) == ref  # metadata still exists
    with pytest.raises(AssetIntegrityError):
        store.read_asset('a', recovered)


def test_open_handle_denies_file_writes_and_detects_check_open_replacement(store, monkeypatch):
    ref = store.put_source('a', b'original')
    target = path_for(store, ref)
    original_open = windows_io.open_read

    @contextmanager
    def protected(path):
        with original_open(path) as stream:
            if path == target:
                with pytest.raises(PermissionError):
                    target.write_bytes(b'forbidden')
            yield stream

    with monkeypatch.context() as patch:
        patch.setattr(windows_io, 'open_read', protected)
        assert store.read_asset('a', ref) == b'original'

    @contextmanager
    def replaced(path):
        if path == target:
            saved = target.with_name(target.name + '.saved')
            assert saved.is_relative_to(PROJECT_ROOT / 'codex')
            target.rename(saved)
            target.write_bytes(b'original')  # same hash, different file identity
        with original_open(path) as stream:
            yield stream

    monkeypatch.setattr(windows_io, 'open_read', replaced)
    with pytest.raises(AssetPathError):
        store.read_asset('a', ref)


def test_roots_do_not_allow_project_code_or_original_project(store):
    assert AssetStore().root == DEFAULT_ROOT  # no initialization, no file open
    for root in (PROJECT_ROOT / 'src', PROJECT_ROOT / 'docs', PROJECT_ROOT.parent / 'agentic-rag-test_1'):
        with pytest.raises(AssetPathError):
            AssetStore(root)


def test_sync_failure_never_publishes_staging(store, monkeypatch):
    def disk_failure(fd):
        raise OSError('injected flush failure')

    monkeypatch.setattr(os, 'fsync', disk_failure)
    ref = expected_source(store, data=b'data')
    with pytest.raises(OSError, match='injected'):
        store.put_source('a', b'data')
    assert not path_for(store, ref).exists()
    assert len(list(store.root.rglob('*.part'))) == 1


def test_interrupted_read_never_returns_partial_asset(store, monkeypatch):
    ref = store.put_source('a', b'data' * 20000)
    original_open = windows_io.open_read

    @contextmanager
    def interrupted(path):
        with original_open(path) as stream:
            class Interrupted:
                consumed = False

                def fileno(self):
                    return stream.fileno()

                def read(self, size):
                    if self.consumed:
                        raise OSError('injected read interruption')
                    self.consumed = True
                    return stream.read(size)

            yield Interrupted()

    monkeypatch.setattr(windows_io, 'open_read', interrupted)
    with pytest.raises(AssetStoreError, match='read safely'):
        store.read_asset('a', ref)

@pytest.mark.parametrize('derived', [False, True])
def test_single_checked_read_returns_bytes_and_kind_without_cache(store, monkeypatch, derived):
    data = b'synthetic checked bytes'
    ref = (store.put_derived('a', 'checked', 'publication_manifest', data)
           if derived else store.put_source('a', data))
    reads = []
    original = store._read_file
    def counted(path, **kwargs):
        reads.append(path)
        return original(path, **kwargs)
    monkeypatch.setattr(store, '_read_file', counted)
    assert store.read_asset_with_kind('a', ref) == (data, 'publication_manifest' if derived else 'source')
    assert len(reads) == (2 if derived else 1)
    path_for(store, ref).write_bytes(b'tampered')
    with pytest.raises(AssetIntegrityError):
        store.read_asset_with_kind('a', ref)
