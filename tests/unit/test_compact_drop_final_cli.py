"""Final CLI boundaries using synthetic stores and mocked services only."""
import io
import json
from contextlib import contextmanager
from types import SimpleNamespace
import pytest

from agentic_rag import kb_admin, production_default
from test_default_production_cli import default_cli


class Input(io.StringIO):
    def isatty(self): return True


@pytest.mark.parametrize(('answer', 'accepted'), [('Y\n', True), ('y\n', True), ('N\n', False), ('\n', False), ('', False)])
def test_drop_confirmation_and_json(monkeypatch, capsys, answer, accepted):
    class DB:
        def execute(self, *_): return self
        def fetchone(self): return {'name': 'Sample知识库-C类'}
    class Registry:
        @contextmanager
        def connection(self): yield DB()
    monkeypatch.setattr(kb_admin, '_admin_targets', lambda *_: (Registry(), object(), 'production'))
    monkeypatch.setattr('agentic_rag.kb_lifecycle._binding', lambda *_a, **_k: None)
    calls=[]
    monkeypatch.setattr(production_default, 'execute', lambda args: calls.append(args.confirm) or {'status':'deleted','kb_id':args.kb})
    monkeypatch.setattr('sys.stdin', Input(answer))
    if accepted:
        assert kb_admin.main(['drop','--kb','synthetic']) == 0
        captured=capsys.readouterr()
        result=json.loads(captured.out)
        assert captured.err == ('Irreversibly destroy KB synthetic (Sample知识库-C类), including Registry history, assets and indexes?\n'
                                'Type Y to continue: ')
        assert calls==['synthetic'] and result['summary']['outcome']=='success' and 'Sample知识库-C类' in result['summary']['message']
    else:
        with pytest.raises(SystemExit) as exc:kb_admin.main(['drop','--kb','synthetic'])
        assert exc.value.code==2 and not calls


def test_non_tty_rejected_before_store(monkeypatch):
    monkeypatch.setattr('sys.stdin', io.StringIO('Y\n'))
    monkeypatch.setattr(kb_admin, '_admin_targets', lambda *_: pytest.fail('store opened'))
    with pytest.raises(SystemExit):kb_admin.main(['drop','--kb','synthetic'])


def test_force_and_preview_boundaries(monkeypatch, capsys):
    class DB:
        def execute(self, *_): return self
        def fetchone(self): return {'name': 'Synthetic'}
    class Registry:
        @contextmanager
        def connection(self): yield DB()
    monkeypatch.setattr(kb_admin, '_admin_targets', lambda *_: (Registry(), object(), 'production'))
    monkeypatch.setattr('agentic_rag.kb_lifecycle._binding', lambda *_a, **_k: None)
    monkeypatch.setattr('sys.stdin', io.StringIO(''))
    monkeypatch.setattr(production_default, 'execute', lambda args: {'status':'preview' if args.dry_run else 'partial',
        'dry_run':args.dry_run,'kb_id':args.kb})
    assert kb_admin.main(['drop','--kb','x','--force'])==1
    result=json.loads(capsys.readouterr().out)
    assert result['summary']['outcome']=='partial' and 'retry' in result['summary']['message']
    assert kb_admin.main(['drop','--kb','x','--dry-run'])==0
    assert json.loads(capsys.readouterr().out)['summary']['outcome']=='dry_run'
    with pytest.raises(SystemExit):kb_admin.main(['drop','--kb','x','--force','--dry-run'])


def test_drop_name_resolution_and_id_precedence(monkeypatch, capsys):
    class DB:
        def execute(self, *_): return self
        def fetchone(self): return {'name': 'Display'}
    class Registry:
        @contextmanager
        def connection(self): yield DB()
    monkeypatch.setattr(kb_admin, '_admin_targets', lambda *_: (Registry(), object(), 'production'))
    monkeypatch.setattr('agentic_rag.kb_lifecycle._binding', lambda *_a, **_k: None)
    names=[]
    monkeypatch.setattr('agentic_rag.kb_lifecycle.resolve_kb_name', lambda _r,_s,name,**_k: names.append(name) or 'resolved')
    monkeypatch.setattr(production_default, 'execute', lambda args: {'status':'deleted','kb_id':args.kb})
    assert kb_admin.main(['drop','--kb_name','Display','--force'])==0
    assert json.loads(capsys.readouterr().out)['kb_id']=='resolved' and names==['Display']
    assert kb_admin.main(['drop','--kb','preferred','--kb_name','ignored','--force'])==0
    assert json.loads(capsys.readouterr().out)['kb_id']=='preferred' and names==['Display']


@pytest.mark.parametrize('status', ['blocked','partial','failed'])
def test_partial_and_blocked_summary_never_success(status):
    result={'status':status,'kb_id':'x','kb_name':'Name'}
    summary=kb_admin._pending_summary('drop',result)
    assert summary['outcome']==status and status in summary['message'] and summary['achieved_stage'] is None


def test_compact_failed_summary_does_not_claim_publication():
    result={'status':'failed','stage':'preparation','compact':{'source_kb':'s','source_name':'Source',
            'target_kb':'t','target_name':'Target','documents':[{'name':'a.md'}]}}
    summary=kb_admin._pending_summary('compact',result)
    assert summary['outcome']=='failed' and summary['achieved_stage'] is None
    assert 'Source' in summary['message'] and 'Target' in summary['message']


def test_compact_default_target_name_and_source_precedence(default_cli):
    parent,root,state,run=default_cli
    run('new','--kb','src','--kb_name','Source name')
    path=parent/'doc.md';path.write_bytes(b'# synthetic')
    assert run('insert','--kb','src','--file',str(path))['status']=='activated'
    before={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
    preview=run('compact','--source_kb_name','Source name','--kb','dst','--kb_name','Target name','--dry-run')
    assert preview['compact']['source_kb']=='src' and preview['compact']['target_name']=='Target name'
    assert preview['summary']['outcome']=='dry_run' and 'Source name' in preview['summary']['message']
    assert before=={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
    result=run('compact','--source-kb','src','--source_kb_name','ignored','--kb','dst','--kb_name','Target name')
    assert result['status']=='activated' and result['summary']['outcome']=='success'
    rows=run('list')['knowledge_bases'];assert next(r for r in rows if r['kb_id']=='dst')['name']=='Target name'
    assert run('query','--kb','src','--text','synthetic')['search']['total']==1
    assert run('query','--kb','dst','--text','synthetic')['search']['total']==1
