import json

import pytest

from agentic_rag import kb_admin


@pytest.mark.parametrize('args,result,outcome,stage,counts,code', [
    (['--file', 'x', '--until', 'parse'], {'stage': 'parsed', 'workflow_id': 'wr-x', 'documents': [{'status': 'ok'}]}, 'success', 'parsed', (1, 1, 0), 0),
    (['--file', 'x', '--until', 'parse'], {'status': 'failed', 'stage': 'intake/parse', 'documents': [{'status': 'ok'}, {'status': 'failed'}]}, 'failed', None, (2, 1, 1), 1),
    (['--from', 'index', '--until', 'index', '--workflow', 'wr-x'], {'stage': 'ready', 'workflow_id': 'wr-x'}, 'success', 'ready', None, 0),
    (['--from', 'publish', '--until', 'publish', '--workflow', 'wr-x'], {'stage': 'published', 'workflow_id': 'wr-x', 'result': {}}, 'success', 'published', None, 0),
    (['--file', 'x'], {'stage': 'published', 'workflow_id': 'wr-x', 'documents': [{'status': 'ok'}], 'result': {}}, 'success', 'published', (1, 1, 0), 0),
    (['--file', 'x', '--until', 'parse', '--dry-run'], {'dry_run': True, 'plan': ['intake', 'parse'], 'files': ['x']}, 'dry_run', None, None, 0),
    (['--from', 'index', '--until', 'index', '--workflow', 'wr-x', '--dry-run'], {'dry_run': True, 'stage': 'ready'}, 'dry_run', None, None, 0),
])
def test_cli_summary_preserves_output(monkeypatch, capsys, args, result, outcome, stage, counts, code):
    original = dict(result)
    def first(*_args, **kwargs):
        if not result.get('dry_run') and result.get('workflow_id'):
            kwargs['announce'](result['workflow_id'])
        return dict(result)
    monkeypatch.setattr(kb_admin, 'execute_production_first', first)
    monkeypatch.setattr(kb_admin, 'execute_production_resume', lambda *_a, **_kw: dict(result))
    assert kb_admin._legacy_main(['insert', '--kb', 'c', *args]) == code
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    summary = output.pop('summary')
    assert output == original
    assert summary['operation'] == 'insert'
    assert summary['outcome'] == outcome
    assert summary['achieved_stage'] == stage
    assert summary['requested_stages'][-1] == (args[args.index('--until') + 1] if '--until' in args else 'publish')
    if counts is None:
        assert 'documents' not in summary
    else:
        assert summary['documents'] == dict(zip(('total', 'succeeded', 'failed'), counts))
    if '--from' not in args and result.get('workflow_id'):
        assert json.loads(captured.err)['workflow_id'] == result['workflow_id']
    else:
        assert captured.err == ''


@pytest.mark.parametrize('stage', ['index', 'publish'])
def test_cli_exception_still_exits_two_without_json(monkeypatch, capsys, stage):
    def fail(*_args, **_kwargs):
        raise ValueError('synthetic failure')
    monkeypatch.setattr(kb_admin, 'execute_production_resume', fail)
    with pytest.raises(SystemExit) as exc:
        kb_admin._legacy_main(['insert', '--kb', 'c', '--from', stage, '--until', stage, '--workflow', 'wr-x'])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'kb_admin: ValueError: synthetic failure' in captured.err
