"""Default ChangeSet Compact on fresh synthetic Registry and HTTP mock."""
import json
import pytest

from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.index_validation import ProductionIndexEvidence
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.pending import current_snapshot
from test_default_production_cli import default_cli
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf, prepared


def test_default_compact_subprocess_copies_active_snapshot(default_cli):
    parent,root,state_path,run=default_cli
    assert run('new','--kb','source')['status']=='created'
    a,b,c=parent/'a.md',parent/'b.md',parent/'c.md'
    a.write_bytes(b'# original');b.write_bytes(b'# removed');c.write_bytes(b'# retained')
    assert run('insert','--kb','source','--file',str(parent/'*.md'))['status']=='activated'
    a.write_bytes(b'# updated')
    assert run('update','--kb','source','--file',str(a))['status']=='activated'
    assert run('delete','--kb','source','--doc_name','b.md')['status']=='activated'
    assert run('list-docs', '--kb', 'source') == {
        'kb_id': 'source', 'count': 2, 'documents': ['a.md', 'c.md']}
    registry,store=_production_targets(str(root));pub=PublicationService(registry,store)
    before=current_snapshot(pub,'source');source_rows={r['source_locator']:r for r in before.documents}
    assert set(source_rows)=={'a.md','c.md'}
    preview=run('compact','--source-kb','source','--kb','target','--dry-run')
    assert preview['dry_run'] and len(preview['compact']['documents'])==2
    assert not (store.root/store._kb('target')).exists()
    result=run('compact','--source-kb','source','--kb','target')
    assert result['status']=='activated' and len(result['compact']['documents'])==2
    assert run('list-docs', '--kb', 'target') == {
        'kb_id': 'target', 'count': 2, 'documents': ['a.md', 'c.md']}
    assert current_snapshot(pub,'source').head==before.head
    target=current_snapshot(pub,'target');target_rows={r['source_locator']:r for r in target.documents}
    assert set(target_rows)==set(source_rows)
    for name in source_rows:
        assert target_rows[name]['document_id']!=source_rows[name]['document_id']
        assert target_rows[name]['source_sha256']==source_rows[name]['source_sha256']
    with registry.connection() as db:
        def identity(kb,publication):
            row=db.execute('SELECT v.evidence_json FROM publication_validations v WHERE v.kb_id=? AND v.publication_id=?',(kb,publication)).fetchone()
            return ProductionIndexEvidence.model_validate_json(row[0])
        source_ev=identity('source',before.head.active_publication_id)
        target_ev=identity('target',target.head.active_publication_id)
        assert source_ev.index_uuid!=target_ev.index_uuid and source_ev.physical_index_name!=target_ev.physical_index_name
        source_refs={r[0] for r in db.execute('SELECT storage_ref FROM assets WHERE kb_id=?',('source',))}
        target_refs={r[0] for r in db.execute('SELECT storage_ref FROM assets WHERE kb_id=?',('target',))}
        assert source_refs and target_refs and not source_refs.intersection(target_refs)
    assert run('query','--kb','source','--text','updated')['search']['total']==1
    assert run('query','--kb','target','--text','updated')['search']['total']==1
    assert run('query','--kb','target','--text','removed')['search']['total']==0
    assert run('compact','--source-kb','source','--kb','target',expected=2)
    assert current_snapshot(pub,'source').head==before.head


def test_compact_source_guard_checked_inside_head_transaction(wf,platform,tmp_path):
    from agentic_rag.indexing.pending_candidate import build_candidate_spec
    from test_r2a2_pending_c import batch,content,finish
    first=prepared(wf,tmp_path/'first.md',b'# first')
    wf.build(first);wf.publish(first)
    source=wf.pub.get_head('c')
    data=b'# copied'
    cs=batch(wf.prep,[content('copy.md',data)],kb='other')
    finish(wf.prep,cs,tmp_path/'copy.md',data,kb='other')
    target=wf.prepare('other',cs,build_candidate_spec(wf.prep,'other',cs))
    wf.build(target)
    second=prepared(wf,tmp_path/'second.md',b'# later')
    wf.build(second);wf.publish(second)
    with pytest.raises(RegistryConflict,match='source HEAD changed'):
        wf.publish(target,source_guard=source)
    assert wf.pub.get_head('other').active_publication_id is None


def test_default_compact_rejects_corrupt_source_and_target_build_failure(default_cli,monkeypatch):
    parent,root,state_path,run=default_cli
    assert run('new','--kb','source')['status']=='created'
    path=parent/'doc.md';path.write_bytes(b'# safe source')
    assert run('insert','--kb','source','--file',str(path))['status']=='activated'
    registry,store=_production_targets(str(root));pub=PublicationService(registry,store)
    before=pub.get_head('source')
    from agentic_rag import kb_lifecycle
    monkeypatch.setattr(kb_lifecycle,'_check_catalog_unbound',lambda kb_id: None)
    with pytest.raises(ValueError,match='Head is not empty'):
        kb_lifecycle.delete_empty_kb(registry,store,kb_id='source',confirm='source')
    assert pub.get_head('source')==before
    with registry.connection() as db:
        proof=ProductionIndexEvidence.model_validate_json(db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',('source',before.active_publication_id)).fetchone()[0])
    state=json.loads(state_path.read_text(encoding='utf-8'))
    docs=state['indices'][proof.physical_index_name]['docs'];key=next(iter(docs));original=docs[key]['text']
    docs[key]['text']='corrupt';state_path.write_text(json.dumps(state),encoding='utf-8')
    assert run('compact','--source-kb','source','--kb','badsource',expected=2)
    assert not (store.root/store._kb('badsource')).exists() and pub.get_head('source')==before
    state=json.loads(state_path.read_text(encoding='utf-8'));state['indices'][proof.physical_index_name]['docs'][key]['text']=original
    state['partial']=True;state_path.write_text(json.dumps(state),encoding='utf-8')
    result=run('compact','--source-kb','source','--kb','failedtarget',expected=1)
    assert result['status']=='failed' and result['stage']=='build'
    assert pub.get_head('source')==before and pub.get_head('failedtarget').active_publication_id is None
    assert run('query','--kb','source','--text','safe')['search']['total']==1


def test_default_compact_refuses_linked_source(default_cli):
    from agentic_rag.domain.contracts import DocumentRelation,VersionRef
    parent,root,_,run=default_cli
    assert run('new','--kb','source')['status']=='created'
    path=parent/'doc.md';path.write_bytes(b'# linked')
    assert run('insert','--kb','source','--file',str(path))['status']=='activated'
    registry,store=_production_targets(str(root));pub=PublicationService(registry,store)
    before=current_snapshot(pub,'source');doc=before.documents[0]
    with registry.transaction() as repo:
        repo.register_document_relation(DocumentRelation(relation_id='link-1',source=VersionRef(kb_id='source',document_id=doc['document_id'],version_id=doc['version_id']),target_locator='linked.html'))
    message=run('compact','--source-kb','source','--kb','target',expected=2)
    assert 'document relations' in message
    assert current_snapshot(pub,'source').head==before.head and not (store.root/store._kb('target')).exists()
