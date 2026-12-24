"""No-flag administrator CLI in separate processes, with mock-only HTTP."""
import json
import os
import subprocess
import sys

import pytest

from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.service import PublicationService
from agentic_rag.publication.index_validation import ProductionIndexEvidence
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from agentic_rag.query import QueryApplication
from test_m2_a_publication import forbid_network
from test_r2a8_production_subprocess import SITECUSTOMIZE


@pytest.fixture
def default_cli(tmp_path_factory):
    parent=tmp_path_factory.mktemp('z');root=parent/'k';state=parent/'http.json'
    state.write_text(json.dumps({'indices':{},'counter':0,'partial':False,'wrong_cluster':False,'wrong_index_uuid':False}),encoding='utf-8')
    script=SITECUSTOMIZE.replace("'cluster_uuid':'test-cluster'", "'cluster_uuid':('wrong' if state['wrong_cluster'] else 'test-cluster')")
    script=script.replace("    if not suffix:\n        settings={", "    if not suffix:\n        data['observed']=data.get('observed',0)+1;save()\n        settings={")
    script=script.replace("'uuid':data['uuid']", "'uuid':('wrong-index' if state['wrong_index_uuid'] and data['observed']>1 else data['uuid'])")
    script += "\nimport agentic_rag.storage_paths as storage_paths\nstorage_paths.DEFAULT_ROOT=Path(os.environ['R2A8_DEFAULT_ROOT'])\nimport agentic_rag.production_default as default_admin\ndefault_admin._runtime=lambda: {'root':Path(os.environ['R2A8_DEFAULT_ROOT']), 'cluster_uuid':'test-cluster', 'url':'http://127.0.0.1:19208'}\n"
    (parent/'sitecustomize.py').write_text(script,encoding='utf-8')
    env={k:v for k,v in os.environ.items() if not k.startswith(('RAG_','ARP_','OPENSEARCH_','POSTGRES_','OPENAI_','LLM_','TEST_LLM_'))}
    env.update(PYTHONPATH=str(parent),PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',R2A8_FAKE_STATE=str(state),R2A8_DEFAULT_ROOT=str(root))
    def run(*args,expected=0):
        p=subprocess.run([sys.executable,'-B','-m','agentic_rag.kb_admin',*args],capture_output=True,text=True,env=env,timeout=120)
        assert p.returncode==expected,(p.stdout,p.stderr)
        if not p.stdout:
            return p.stderr
        result = json.loads(p.stdout)
        assert 'mode' not in result, result
        if args[0] == 'compact' and 'compact' in result:
            assert 'mode' not in result['compact'], result
        return result
    return parent,root,state,run


def test_default_cli_full_lifecycle_and_kb_isolation(default_cli):
    parent,root,state_path,run=default_cli
    assert run('new','--kb','alpha')['status']=='created'
    assert run('new','--kb','beta')['status']=='created'
    assert 'already exists' in run('new','--kb','alpha',expected=2)
    a,b,other=parent/'a.md',parent/'b.md',parent/'other.md'
    a.write_bytes(b'# old alpha');b.write_bytes(b'# retained beta');other.write_bytes(b'# separate secret')
    assert run('insert','--kb','alpha','--file',str(a),str(b))['status']=='activated'
    assert run('insert','--kb','beta','--file',str(other))['status']=='activated'
    assert run('query','--kb','alpha','--text','alpha')['search']['total']==1
    assert run('query','--kb','alpha','--text','separate')['search']['total']==0
    assert run('query','--kb','beta','--text','alpha')['search']['total']==0
    registry,store=_production_targets(str(root));pub=PublicationService(registry,store)
    original=pub.get_head('alpha');doc=next(x['document_id'] for x in current_snapshot(pub,'alpha').documents if x['source_locator']=='a.md')
    with registry.connection() as db:
        proof=ProductionIndexEvidence.model_validate_json(db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',('alpha',original.active_publication_id)).fetchone()[0])
    sessions=SessionService.for_verified_publication(registry,store,kb_id='alpha',publication_id=proof.publication_id,
        generation_id=proof.generation_id,namespace=proof.namespace,url='http://127.0.0.1:19208',
        cluster_uuid=proof.cluster_uuid,index_uuid=proof.index_uuid,manifest_sha256=proof.manifest_sha256)
    old=QueryApplication.open(sessions,kb_id='alpha',ttl_seconds=600)
    assert 'old alpha' in old.read_tool.read(doc).text and old.find_tool.find(doc,'alpha').matches
    a.write_bytes(b'# new alpha')
    assert run('update','--kb','alpha','--file',str(a))['status']=='activated'
    assert run('query','--kb','alpha','--text','old alpha')['search']['total']==0
    assert run('query','--kb','alpha','--text','new alpha')['search']['total']==1
    assert 'old alpha' in old.read_tool.read(doc).text
    old.close()
    assert run('delete','--kb','alpha','--doc_name','a.md')['status']=='activated'
    assert run('query','--kb','alpha','--text','alpha')['search']['total']==0
    assert run('query','--kb','alpha','--text','retained')['search']['total']==1
    listed=run('list')['knowledge_bases'];assert {r['kb_id']:r['documents'] for r in listed}=={'alpha':1,'beta':1}
    assert run('status','--kb','alpha')['knowledge_bases'][0]['head_revision']==3
    registry,store=_production_targets(str(root));pub=PublicationService(registry,store);before=pub.get_head('alpha')
    assert run('update','--kb','alpha','--file',str(parent/'absent.md'),expected=2)
    assert pub.get_head('alpha')==before
    state=json.loads(state_path.read_text(encoding='utf-8'));state['partial']=True;state_path.write_text(json.dumps(state),encoding='utf-8')
    b.write_bytes(b'# modified beta')
    failed=run('update','--kb','alpha','--file',str(b),expected=1)
    assert failed['status']=='failed' and failed['stage']=='build' and pub.get_head('alpha')==before
    assert run('query','--kb','alpha','--text','retained')['search']['total']==1
    state=json.loads(state_path.read_text(encoding='utf-8'));state['partial']=False;state['wrong_cluster']=True;state_path.write_text(json.dumps(state),encoding='utf-8')
    c=parent/'c.md';c.write_bytes(b'# new document')
    failed=run('insert','--kb','alpha','--file',str(c),expected=1)
    assert failed['status']=='failed' and pub.get_head('alpha')==before
    assert run('query','--kb','beta','--text','separate',expected=2)
    state=json.loads(state_path.read_text(encoding='utf-8'));state['wrong_cluster']=False;state['wrong_index_uuid']=True;state_path.write_text(json.dumps(state),encoding='utf-8')
    d=parent/'d.md';d.write_bytes(b'# UUID candidate')
    failed=run('insert','--kb','alpha','--file',str(d),expected=1)
    assert failed['status']=='failed' and pub.get_head('alpha')==before


def test_list_docs_empty_missing_and_ambiguous_without_writes(default_cli):
    parent, root, state_path, run = default_cli
    assert run('list')['knowledge_bases'] == []
    assert 'does not exist' in run('list-docs', '--kb', 'empty', expected=2)
    assert not root.exists()
    name = 'Space & Name'
    assert run('new', '--kb', 'empty', '--kb_name', name)['status'] == 'created'
    status = run('status', '--kb-name', name)['knowledge_bases'][0]
    assert status['status'] == 'active' and status['active_publication_id'] is None
    assert status['head_revision'] == 0
    assert run('list')['knowledge_bases'] == [status]
    renamed = run('rename', '--kb', 'empty', '--kb-name', 'Renamed & Space')
    assert renamed == {'status': 'renamed', 'kb_id': 'empty', 'name': 'Renamed & Space', 'previous_name': name}
    name = renamed['name']
    # A request to the HTTP mock now fails, even if it would only read.
    state_path.rename(parent / 'disabled-http.json')
    registry = root / 'registry.sqlite3'
    original = registry.read_bytes(), registry.stat().st_mtime_ns, sorted(root.iterdir())
    assert run('list-docs', '--kb_name', name) == {
        'kb_id': 'empty', 'count': 0, 'documents': []}
    assert 'KB not found' in run('list-docs', '--kb', 'missing', expected=2)
    assert 'KB name not found' in run('list-docs', '--kb_name', 'Missing', expected=2)
    assert 'requires --kb or --kb_name' in run('list-docs', expected=2)
    assert (registry.read_bytes(), registry.stat().st_mtime_ns, sorted(root.iterdir())) == original
    assert run('new', '--kb', 'duplicate', '--kb_name', name)['status'] == 'created'
    assert 'ambiguous' in run('list-docs', '--kb_name', name, expected=2)


def test_unknown_default_store_refused_without_mutation(default_cli):
    _,root,_,run=default_cli
    root.mkdir();sentinel=root/'untouched.txt';sentinel.write_bytes(b'preserve')
    assert 'not a recognized' in run('new','--kb','demo',expected=2)
    assert sentinel.read_bytes()==b'preserve' and sorted(p.name for p in root.iterdir())==['untouched.txt']


def test_default_configuration_requires_trusted_cluster_uuid(monkeypatch):
    from types import SimpleNamespace
    from agentic_rag import production_default
    monkeypatch.setattr(production_default,'load_settings',lambda: SimpleNamespace(opensearch_expected_cluster_uuid='',opensearch_url='http://127.0.0.1:9200'))
    with pytest.raises(ValueError,match='OPENSEARCH_EXPECTED_CLUSTER_UUID'):
        production_default._runtime()


def test_empty_default_directory_can_bootstrap(default_cli):
    _,root,_,run=default_cli
    root.mkdir()
    assert run('new','--kb','demo')['status']=='created'
    assert (root/'registry.sqlite3').is_file() and (root/'.r2a8-isolated').is_file()


def _open_active(root, kb_id):
    registry, store = _production_targets(str(root))
    pub = PublicationService(registry, store)
    head = pub.get_head(kb_id)
    with registry.connection() as db:
        proof = ProductionIndexEvidence.model_validate_json(db.execute(
            'SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
            (kb_id, head.active_publication_id)).fetchone()[0])
    sessions = SessionService.for_verified_publication(registry, store, kb_id=kb_id,
        publication_id=proof.publication_id, generation_id=proof.generation_id, namespace=proof.namespace,
        url='http://127.0.0.1:19208', cluster_uuid=proof.cluster_uuid, index_uuid=proof.index_uuid,
        manifest_sha256=proof.manifest_sha256)
    return QueryApplication.open(sessions, kb_id=kb_id, ttl_seconds=600)


def _document_ids(app):
    return {d.document_reference.source_path: d.document_reference.document_id
            for d in app.repository.list_documents()}


def test_last_document_cannot_be_deleted_and_kb_stays_usable(default_cli):
    parent, root, _, run = default_cli
    run('new', '--kb', 'alpha')
    path = parent/'only.md'
    path.write_bytes(b'# single document')
    assert run('insert', '--kb', 'alpha', '--file', str(path))['status'] == 'activated'
    pub = PublicationService(*_production_targets(str(root)))
    before = pub.get_head('alpha')
    assert 'last effective document' in run('delete', '--kb', 'alpha', '--doc_name', 'only.md', expected=2)
    assert pub.get_head('alpha') == before
    assert run('query', '--kb', 'alpha', '--text', 'single')['search']['total'] == 1
    # The refused delete must not keep holding the file name.
    path.write_bytes(b'# revised document')
    assert run('update', '--kb', 'alpha', '--file', str(path))['status'] == 'activated'


def test_reinserted_name_is_a_new_document_and_old_session_keeps_old_content(default_cli):
    from agentic_rag.repository.errors import RepositoryError
    parent, root, _, run = default_cli
    run('new', '--kb', 'alpha')
    a, b = parent/'a.md', parent/'b.md'
    a.write_bytes(b'# first life')
    b.write_bytes(b'# neighbour')
    assert run('insert', '--kb', 'alpha', '--file', str(a), str(b))['status'] == 'activated'
    apps = [_open_active(root, 'alpha')]
    try:
        old = apps[0]
        first = _document_ids(old)['a.md']
        old_ref = old.repository.get_document(first).document_reference
        assert run('delete', '--kb', 'alpha', '--doc_name', 'a.md')['status'] == 'activated'
        apps.append(_open_active(root, 'alpha'))
        assert set(_document_ids(apps[1])) == {'b.md'}
        with pytest.raises(RepositoryError):
            apps[1].repository.get_markdown(first)
        a.write_bytes(b'# second life')
        assert run('insert', '--kb', 'alpha', '--file', str(a))['status'] == 'activated'
        apps.append(_open_active(root, 'alpha'))
        second = _document_ids(apps[2])['a.md']
        assert second != first
        assert 'second life' in apps[2].read_tool.read(second).text
        with pytest.raises(RepositoryError):
            apps[2].validate_reference(old_ref)
        # Each earlier session keeps exactly the publication it was opened on.
        assert 'first life' in old.read_tool.read(first).text
        assert old.repository.get_document(first).document_reference == old_ref
        assert set(_document_ids(apps[1])) == {'b.md'}
        with pytest.raises(RepositoryError):
            old.repository.get_markdown(second)
    finally:
        for app in apps:
            app.close()
