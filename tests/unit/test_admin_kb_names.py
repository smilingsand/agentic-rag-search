"""Display-name administration against new synthetic stores only."""
import hashlib
from pathlib import Path

import pytest

from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.service import PublicationService
from test_default_production_cli import default_cli
from test_r2a6_subprocess_cli import offline_cli
from test_r2a8_production_registry import production


def test_default_admin_name_lifecycle_and_identity(default_cli, monkeypatch):
    parent, root, state, run = default_cli
    assert run('new', '--kb', 'one', '--kb_name', '资料库一')['status'] == 'created'
    assert run('new', '--kb', 'two')['status'] == 'created'
    a, b = parent/'a.md', parent/'b.md'
    a.write_bytes(b'# First source'); b.write_bytes(b'# Second source')
    assert run('insert', '--kb_name', '资料库一', '--file', str(a), str(b))['status'] == 'activated'
    registry, store = _production_targets(str(root)); pub = PublicationService(registry, store)
    head = pub.get_head('one')
    assets = store.root/store._kb('one')
    def snapshot():
        return {str(p.relative_to(assets)): hashlib.sha256(p.read_bytes()).hexdigest() for p in assets.rglob('*') if p.is_file()}
    before = snapshot(); index_before = state.read_bytes()
    assert run('rename', '--kb', 'one', '--kb_name', '新名称')['kb_id'] == 'one'
    assert pub.get_head('one') == head and snapshot() == before and state.read_bytes() == index_before
    from agentic_rag.kb_catalog import _default_published_catalog
    from agentic_rag.web.service import WebQueryService
    monkeypatch.setattr('agentic_rag.production_default._runtime', lambda: {'root': root, 'cluster_uuid': 'test-cluster', 'url': 'http://127.0.0.1:19208'})
    discovered = _default_published_catalog()
    assert WebQueryService(discovered).knowledge_bases() == [{'kb_id': 'one', 'name': '新名称'}]
    assert run('status', '--kb_name', '新名称')['knowledge_bases'][0]['kb_id'] == 'one'
    assert next(row for row in run('list')['knowledge_bases'] if row['kb_id'] == 'one')['name'] == '新名称'
    assert run('query', '--kb_name', '新名称', '--text', 'First')['search']['total'] == 1
    assert run('status', '--kb', 'one', '--kb_name', '')['knowledge_bases'][0]['name'] == '新名称'
    assert run('status', '--kb', 'one', '--kb_name', 'x'*300)['knowledge_bases'][0]['kb_id'] == 'one'
    assert run('delete', '--kb_name', '新名称', '--doc_name', 'b.md')['status'] == 'activated'
    assert run('drop', '--kb_name', '新名称', '--confirm', '新名称', '--dry-run', expected=2)
    preview = run('drop', '--kb_name', '新名称', '--dry-run')
    assert preview['status'] == 'preview' and pub.get_head('one').revision == 2
    assert run('rename', '--kb', 'two', '--kb_name', '新名称')['kb_id'] == 'two'
    assert 'ambiguous' in run('status', '--kb_name', '新名称', expected=2)
    assert 'not found' in run('status', '--kb_name', '新名', expected=2)
    assert run('status', '--kb', 'one', '--kb_name', 'not found')['knowledge_bases'][0]['kb_id'] == 'one'
    assert run('new', '--kb_name', 'only-name', expected=2)
    assert run('compact', '--source-kb', 'one', '--kb_name', 'target-name', expected=2)


def test_offline_name_and_id_priority(offline_cli):
    _, _, run = offline_cli
    run('init', '--kb', 'seed')
    assert run('new', '--kb', 'one', '--kb_name', '日本語')['status'] == 'created'
    assert run('new', '--kb', 'two')['status'] == 'created'
    assert run('rename', '--kb', 'one', '--kb_name', 'Exact')['kb_id'] == 'one'
    assert run('status', '--kb', 'one', '--kb_name', '')['knowledge_bases'][0]['name'] == 'Exact'
    assert 'not found' in run('status', '--kb_name', 'exact', expected=2)
    assert run('rename', '--kb', 'one', '--kb_name', ' ', expected=2)
    assert run('rename', '--kb', 'one', '--kb_name', 'x'*257, expected=2)
    assert 'requires --kb ID' in run('rename', '--kb_name', 'Exact', expected=2)
    assert 'requires --kb ID' in run('rename', '--kb', 'one', expected=2)
    assert 'use --kb_name' in run('rename', '--kb', 'one', '--name', 'old syntax', expected=2)
    assert 'use --kb_name' in run('rename', '--kb', 'one', '--name', 'old', '--kb_name', 'new', expected=2)
    assert run('status', '--kb', 'one')['knowledge_bases'][0]['name'] == 'Exact'


def test_rename_rejects_missing_identity_trigger(production):
    from agentic_rag.kb_lifecycle import rename_kb
    _, _, pub, _ = production
    with pub.registry.connection() as db:
        db.execute('DROP TRIGGER immutable_kb_identity')
    with pytest.raises(ValueError, match='schema or update trigger'):
        rename_kb(pub.registry, pub.store, kb_id='demo', name='new')
    with pub.registry.connection() as db:
        assert db.execute('SELECT name FROM knowledge_bases WHERE kb_id=?', ('demo',)).fetchone()[0] == 'demo'


@pytest.mark.parametrize('command', ['ask', 'query'])
def test_query_and_ask_id_wins_without_name_lookup(monkeypatch, command):
    from agentic_rag.__main__ import main
    import agentic_rag.research_cli as research
    import agentic_rag.query_cli as query
    seen = []
    monkeypatch.setattr(research if command == 'ask' else query, 'run', lambda *a, **kw: seen.append(kw) or 0)
    extra = ['--question', 'test', '--answer-mode', 'structured', '--output', 'json'] if command == 'ask' else []
    assert main([command, '--kb', 'one', '--kb_name', '', *extra]) == 0
    assert seen[0]['kb_id'] == 'one' and 'kb_name' not in seen[0]
    assert main([command, '--kb_name', 'Exact name', *extra]) == 0
    assert seen[1]['kb_name'] == 'Exact name' and 'kb_id' not in seen[1]
    with pytest.raises(SystemExit):
        main([command, '--kb_name', 'x', '--config', 'x', *extra])
