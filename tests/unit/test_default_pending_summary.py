"""Summary contracts for default production CLI; no Registry or HTTP access."""
import copy
import json
from types import SimpleNamespace

import pytest

from agentic_rag import kb_admin, production_default


@pytest.fixture(autouse=True)
def deny_network(monkeypatch):
    import socket
    def denied(*args, **kwargs):
        raise AssertionError('network is forbidden')
    monkeypatch.setattr(socket.socket, 'connect', denied)
    monkeypatch.setattr(socket, 'create_connection', denied)


def test_default_insert_preserves_result_and_summarizes_published_items(monkeypatch, capsys):
    original = {'change_set_id': 'synthetic', 'action': 'insert', 'status': 'activated',
                'items': [{'name': f'{n}.md', 'status': 'ready'} for n in range(16)],
                'publication_id': 'p-synthetic', 'stage': 'published',
                'result': {'status': 'activated', 'head': {'revision': 1}},
                'mode': 'default-production-pending'}
    monkeypatch.setattr(production_default, 'execute', lambda args: copy.deepcopy(original))
    assert kb_admin.main(['insert', '--kb', 'synthetic', '--file', 'x.md']) == 0
    result = json.loads(capsys.readouterr().out)
    summary = result.pop('summary')
    assert result == {key: value for key, value in original.items() if key != 'mode'}
    assert summary == {'operation': 'insert', 'outcome': 'success', 'achieved_stage': 'published',
                       'head_revision': 1, 'documents': {'total': 16, 'succeeded': 16, 'failed': 0}}


@pytest.mark.parametrize(('action', 'result', 'outcome', 'stage'), [
    ('update', {'status': 'activated', 'stage': 'published', 'items': [{'status': 'ready'}]}, 'success', 'published'),
    ('delete', {'status': 'activated', 'stage': 'published', 'items': [{'status': 'ready'}]}, 'success', 'published'),
    ('compact', {'status': 'activated', 'stage': 'published', 'items': [{'status': 'ready'}]}, 'success', 'published'),
    ('insert', {'status': 'failed', 'stage': 'build', 'items': [{'status': 'ready'}]}, 'failed', None),
    ('insert', {'status': 'failed', 'stage': 'preparation', 'items': [{'status': 'failed'}]}, 'failed', None),
    ('insert', {'status': 'conflict', 'stage': 'conflict', 'items': [{'status': 'ready'}]}, 'conflict', None),
    ('insert', {'status': 'activated', 'stage': 'build', 'items': [{'status': 'ready'}]}, 'unknown', None),
    ('insert', {'stage': 'published', 'items': [{'status': 'ready'}]}, 'unknown', None),
    ('drop', {'status': 'blocked'}, 'blocked', None),
    ('drop', {'status': 'partial'}, 'partial', None),
    ('drop', {'status': 'deleted'}, 'success', None),
    ('drop', {'status': 'preview', 'dry_run': True}, 'dry_run', None),
    ('compact', {'dry_run': True, 'compact': {'documents': [{'name': 'x'}]}}, 'dry_run', None),
])
def test_pending_summary_outcomes(action, result, outcome, stage):
    summary = kb_admin._pending_summary(action, result)
    assert summary['outcome'] == outcome and summary['achieved_stage'] == stage
    if outcome != 'success':
        assert 'documents' not in summary


def test_missing_or_malformed_items_are_not_invented():
    for items in (None, [], [{'status': 'ready'}, {'status': 'failed'}], [{'name': 'x'}]):
        result = {'status': 'activated', 'stage': 'published', 'items': items}
        assert 'documents' not in kb_admin._pending_summary('insert', result)
    assert 'head_revision' not in kb_admin._pending_summary('insert', {'result': {'head': {'revision': True}}})


@pytest.mark.parametrize(('args', 'returned', 'outcome', 'code'), [
    (['insert', '--kb', 'x', '--file', 'x.md'], {'status': 'failed', 'stage': 'build'}, 'failed', 1),
    (['drop', '--kb', 'x', '--force'], {'status': 'blocked'}, 'blocked', 1),
    (['drop', '--kb', 'x', '--force'], {'status': 'partial'}, 'partial', 1),
    (['drop', '--kb', 'x', '--dry-run'], {'status': 'preview', 'dry_run': True}, 'dry_run', 0),
    (['compact', '--kb', 'y', '--source-kb', 'x', '--dry-run'], {'dry_run': True}, 'dry_run', 0),
])
def test_default_cli_non_success_and_preview(monkeypatch, capsys, args, returned, outcome, code):
    from contextlib import contextmanager
    class DB:
        def execute(self, *_): return self
        def fetchone(self): return {'name': 'Synthetic'}
    class Registry:
        @contextmanager
        def connection(self): yield DB()
    monkeypatch.setattr(kb_admin, '_admin_targets', lambda *_: (Registry(), object(), 'production'))
    monkeypatch.setattr('agentic_rag.kb_lifecycle._binding', lambda *_a, **_k: None)
    monkeypatch.setattr(production_default, 'execute', lambda _: {**returned, 'mode': 'default-production-pending'})
    assert kb_admin.main(args) == code
    result = json.loads(capsys.readouterr().out)
    summary = result.pop('summary')
    if args[0] == 'drop': returned = {**returned, 'kb_name': 'Synthetic'}
    assert result == returned and summary['outcome'] == outcome
    assert summary['achieved_stage'] is None and 'documents' not in summary


@pytest.mark.parametrize(('args', 'returned'), [
    (['query', '--kb', 'x', '--text', 'term'],
     {'mode': 'isolated-production-pending', 'publication_id': 'p', 'generation_id': 'g', 'search': {'total': 0}}),
    (['delete', '--kb', 'x', '--doc-name', 'x.md', '--dry-run'],
     {'mode': 'default-production-pending', 'action': 'delete', 'dry_run': True,
      'documents': ['x.md'], 'count': 1, 'publication_id': 'p', 'head_revision': 2}),
    (['compact', '--source-kb', 'x', '--kb', 'y', '--dry-run'],
     {'mode': 'default-production-pending', 'dry_run': True,
      'compact': {'mode': 'production', 'documents': [{'name': 'x.md'}]}}),
    (['compact', '--source-kb', 'x', '--kb', 'y', '--dry-run'],
     {'mode': 'default-production-pending', 'dry_run': True,
      'compact': {'mode': 'production', 'documents': [{'name': 'pages/x.md', 'root_scoped': True}],
                  'source_root_id': 'root', 'relation_count': 0, 'execution_supported': True}}),
    (['compact', '--source-kb', 'x', '--kb', 'y'],
     {'mode': 'default-production-pending', 'status': 'activated', 'stage': 'published',
      'compact': {'mode': 'production', 'documents': [{'name': 'x.md'}]}}),
], ids=['query-backend-label', 'delete-preview', 'compact-c-preview', 'compact-b-preview', 'compact-execution'])
def test_public_projection_omits_execution_mode_without_changing_internal_result(monkeypatch, capsys, args, returned):
    original = copy.deepcopy(returned)
    monkeypatch.setattr(production_default, 'execute', lambda _: returned)

    assert kb_admin.main(args) == 0
    public = json.loads(capsys.readouterr().out)
    expected = copy.deepcopy(original)
    expected.pop('mode')
    if 'compact' in expected:
        expected['compact'].pop('mode')
    if args[0] in ('delete', 'compact'):
        assert public.pop('summary') == kb_admin._pending_summary(args[0], original)
    assert public == expected
    assert returned == original

    assert kb_admin._legacy_main(args) == 0
    private = json.loads(capsys.readouterr().out)
    private.pop('summary', None)
    assert private == original


def test_legacy_summary_is_unchanged():
    result = {'stage': 'parsed', 'documents': [{'status': 'ok'}, {'status': 'failed'}]}
    assert kb_admin._workflow_summary('insert', SimpleNamespace(stages=('intake', 'parse')), result) == {
        'operation': 'insert', 'requested_stages': ['intake', 'parse'], 'outcome': 'failed',
        'achieved_stage': None, 'documents': {'total': 2, 'succeeded': 1, 'failed': 1}}
