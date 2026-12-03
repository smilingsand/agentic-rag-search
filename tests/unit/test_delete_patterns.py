"""Delete selection is a single ACTIVE-snapshot operation."""
import copy
from types import SimpleNamespace
import pytest

from agentic_rag import pending_cli_workflow as pending
from test_default_production_cli import default_cli
from test_r2a6_subprocess_cli import offline_cli


def test_pattern_planner_deduplicates_and_rejects_unmatched(monkeypatch):
    docs = [{'source_locator': n, 'source_base': None, 'document_id': n} for n in ('a.md','b.md','keep.md')]
    snapshot = SimpleNamespace(documents=docs, head=SimpleNamespace(active_publication_id='p', revision=7))
    monkeypatch.setattr(pending, 'current_snapshot', lambda *_: snapshot)
    result, names = pending.plan_delete(None, 'kb', ['b.md', '[ab].md', 'a.md'])
    assert names == ['a.md', 'b.md'] and result is snapshot
    assert pending.delete_preview(result, names)['head_revision'] == 7
    for patterns in (['missing*'], ['a.md','missing'], ['*.md'], ['x/a.md']):
        with pytest.raises(ValueError):pending.plan_delete(None, 'kb', patterns)
    duplicate = copy.deepcopy(docs); duplicate.append(dict(docs[0], document_id='different'))
    snapshot.documents = duplicate
    with pytest.raises(ValueError, match='Ambiguous'):pending.plan_delete(None, 'kb', ['a.md'])
    snapshot.documents = docs + [dict(docs[0], source_locator='A.md', document_id='different')]
    with pytest.raises(ValueError, match='Ambiguous'):pending.plan_delete(None, 'kb', ['a.md'])


def test_default_cli_batch_delete_and_readonly_preview(default_cli):
    from agentic_rag.kb_storage import _production_targets
    from agentic_rag.publication.service import PublicationService
    parent, root, state, run = default_cli
    run('new','--kb','demo')
    for n in ('a.md','b.md','keep.md','reserve.md'):(parent/n).write_bytes(('# '+n).encode())
    assert run('insert','--kb','demo','--file',str(parent/'*.md'))['status'] == 'activated'
    registry,store = _production_targets(str(root));pub = PublicationService(registry,store)
    head=pub.get_head('demo')
    before={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
    indices=state.read_bytes()
    preview=run('delete','--kb','demo','--doc_name','b.md','[ab].md','--dry-run')
    assert preview['documents']==['a.md','b.md'] and preview['count']==2 and preview['head_revision']==head.revision
    assert before=={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()} and state.read_bytes()==indices
    assert run('delete','--kb','demo','--doc_name','a.md','missing*',expected=2)
    assert run('delete','--kb','demo','--doc_name','*.md',expected=2)
    assert pub.get_head('demo')==head
    result=run('delete','--kb','demo','--doc_name','b.md','[ab].md')
    assert result['status']=='activated' and result['documents']==preview['documents'] and result['count']==2
    assert len(result['items'])==2 and pub.get_head('demo').revision==head.revision+1
    assert run('query','--kb','demo','--text','keep')['search']['total']==1
    assert run('query','--kb','demo','--text','a.md')['search']['total']==0
    import json
    before_failure = pub.get_head('demo')
    fake = json.loads(state.read_text(encoding='utf-8'));fake['partial']=True
    state.write_text(json.dumps(fake), encoding='utf-8')
    failed = run('delete','--kb','demo','--doc_name','reserve.md',expected=1)
    assert failed['status']=='failed' and pub.get_head('demo')==before_failure
    assert run('query','--kb','demo','--text','reserve')['search']['total']==1


def test_offline_batch_preview_and_delete(offline_cli):
    parent,root,run=offline_cli
    run('init','--kb','demo');run('new','--kb','demo')
    for n in ('a.md','b.md','keep.md'):(parent/n).write_bytes(('# '+n).encode())
    assert run('insert','--kb','demo','--file',str(parent/'*.md'))['status']=='activated'
    before={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
    preview=run('delete','--kb','demo','--doc_name','[ab].md','a.md','--dry-run')
    assert preview['documents']==['a.md','b.md'] and preview['count']==2
    assert before=={str(p.relative_to(root)):p.read_bytes() for p in root.rglob('*') if p.is_file()}
    result=run('delete','--kb','demo','--doc_name','[ab].md','a.md')
    assert result['status']=='activated' and result['documents']==preview['documents']
    assert len(run('query','--kb','demo','--text','keep')['results'])==1
