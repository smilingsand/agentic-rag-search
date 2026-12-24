"""Fast offline profiler safety checks."""
import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import httpx
import pytest

spec = importlib.util.spec_from_file_location('profile_query_search', Path(__file__).resolve().parents[2] / 'scripts/profile_query_search.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def test_wall_timeout_cleans_owned_directory(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(probe, 'ROOT', tmp_path)
    calls = []
    def timeout(command, **kwargs):
        calls.append((command, kwargs))
        root = Path(json.loads(kwargs['input'])['_root'])
        (root / 'synthetic.sqlite3').write_bytes(b'synthetic')
        raise subprocess.TimeoutExpired(command, kwargs['timeout'])
    monkeypatch.setattr(probe.subprocess, 'run', timeout)
    assert probe.main(['--timeout-seconds', '1']) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['error_type'] == 'PROFILE_WALL_TIME_LIMIT'
    assert report['temporary_data_removed']
    assert report['search_measurement_available'] is False
    assert calls[0][1]['timeout'] == 1
    assert calls[0][0][-1] == '--_worker'
    assert list((tmp_path / 'codex').iterdir()) == []


def test_success_child_report_and_cleanup(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(probe, 'ROOT', tmp_path)
    monkeypatch.setattr(probe.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a[0], 0, json.dumps({'status': 'success', 'temporary_session_closed': True}), ''))
    assert probe.main([]) == 0
    assert json.loads(capsys.readouterr().out)['temporary_data_removed']


@pytest.mark.parametrize('option', ['--config', '--kb'])
def test_real_modes_rejected_before_child(option, monkeypatch):
    monkeypatch.setattr(probe.subprocess, 'run', lambda *a, **k: pytest.fail('child started'))
    with pytest.raises(SystemExit) as exc:
        probe.main([option, 'c-stage'])
    assert exc.value.code == 2


def test_mock_backend_is_stateful_and_honors_size():
    backend = probe.MockIndex('arp-dev-synthetic', probe.Deadline(10))
    backend.documents = {'a': {'text': 'agent agent'}, 'b': {'text': 'agent'}}
    with httpx.Client(transport=httpx.MockTransport(backend)) as client:
        result = client.post('http://127.0.0.1:9210/arp-dev-synthetic/_search', json={'query': {'multi_match': {'query': 'agent'}}, 'size': 1}).json()
        assert result['hits']['total']['value'] == 2
        assert [row['_id'] for row in result['hits']['hits']] == ['a']
        with pytest.raises(AssertionError):
            client.get('http://127.0.0.1:9210/unknown')
    assert backend.search_calls == 1


def test_dependency_guard_blocks_network_llm_and_preserves_client(tmp_path):
    original = httpx.Client
    with probe.isolated_dependencies(tmp_path, probe.MockIndex('arp-dev-synthetic', probe.Deadline(10))) as (observer, context):
        assert httpx.Client is original
        assert observer._trace.run_id == context.run_id
        with pytest.raises(RuntimeError, match='FORBIDDEN'):
            socket.create_connection(('127.0.0.1', 9210))
        from agentic_rag.llm import providers
        with pytest.raises(RuntimeError, match='FORBIDDEN'):
            providers.DeepSeekAdapter()
    assert httpx.Client is original


def test_cleanup_rejects_unowned_and_nonempty_worker_root(tmp_path, monkeypatch):
    protected = tmp_path / 'real-data'
    protected.mkdir()
    with pytest.raises(RuntimeError, match='UNSAFE_TEMP_CLEANUP'):
        probe.safe_remove(protected, tmp_path)
    monkeypatch.setattr(probe, 'ROOT', tmp_path)
    root = tmp_path / 'codex' / 'qp_test'
    root.mkdir(parents=True)
    (root / 'keep').write_bytes(b'keep')
    with pytest.raises(ValueError, match='fresh isolated'):
        probe.profile(_root=root)
    assert (root / 'keep').read_bytes() == b'keep'


def test_deadline_is_bounded():
    with pytest.raises(TimeoutError, match='PROFILE_TIME_LIMIT'):
        probe.Deadline(-1).check()
