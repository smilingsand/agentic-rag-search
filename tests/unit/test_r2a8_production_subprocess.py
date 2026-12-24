"""Independent CLI processes against a persisted, socket-denying HTTP mock."""
import hashlib
import json
import os
import subprocess
import sys

import pytest

from agentic_rag.kb_storage import _isolated_targets
from agentic_rag.publication.index_validation import ProductionIndexEvidence
from agentic_rag.publication.service import PublicationService
from agentic_rag.query import QueryApplication
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network


SITECUSTOMIZE = r'''import json, os, socket
from pathlib import Path

def deny(*a, **k): raise AssertionError('network forbidden')
socket.socket.connect = deny
socket.create_connection = deny
import httpx
from agentic_rag.indexing.generation_documents import index_spec
state_path = Path(os.environ['R2A8_FAKE_STATE'])
def handler(req):
    state=json.loads(state_path.read_text(encoding='utf-8'))
    path,method=req.url.path,req.method
    def save(): state_path.write_text(json.dumps(state),encoding='utf-8')
    if path=='/':
        return httpx.Response(200,json={'cluster_uuid':'test-cluster','version':{'distribution':'opensearch'}})
    if path.startswith('/_resolve/index/'):
        prefix=path.split('/')[-1].rstrip('*')
        return httpx.Response(200,json={'indices':[{'name':n} for n in state['indices'] if n.startswith(prefix)],'aliases':[],'data_streams':[]})
    if path=='/_bulk':
        lines=req.content.decode().splitlines();items=[]
        for i in range(0,len(lines),2):
            ident=json.loads(lines[i])['create'];d=state['indices'][ident['_index']]
            if ident['_id'] in d['docs']: return httpx.Response(409,json={'error':'duplicate'})
            d['docs'][ident['_id']]=json.loads(lines[i+1]);items.append({'create':{'_index':ident['_index'],'_id':ident['_id'],'status':201}})
        save();return httpx.Response(200,json={'errors':state['partial'],'items':items})
    bits=path.strip('/').split('/');name=bits[0];suffix=bits[1] if len(bits)>1 else ''
    data=state['indices'].get(name)
    if not suffix and method=='PUT':
        if data is not None:return httpx.Response(400,json={'error':'exists'})
        state['counter']+=1;state['indices'][name]={'uuid':'fake-index-'+str(state['counter']),'docs':{},'blocked':False};save()
        return httpx.Response(200,json={'acknowledged':True})
    if data is None:return httpx.Response(404,json={})
    if not suffix:
        settings={'uuid':data['uuid'],'number_of_shards':'1','number_of_replicas':'0','blocks':{'write':str(data['blocked']).lower()}}
        return httpx.Response(200,json={name:{'aliases':{},'settings':{'index':settings},'mappings':index_spec()['mappings']}})
    if suffix=='_refresh':return httpx.Response(200,json={'_shards':{'failed':0}})
    if suffix=='_settings':
        data['blocked']=True;save();return httpx.Response(200,json={'acknowledged':True})
    if suffix=='_search':
        docs=data['docs'];rows=[{'_index':name,'_id':k,'_source':v} for k,v in docs.items()]
        query=json.loads(req.content).get('query',{})
        if 'match' in query or 'multi_match' in query:
            term=(query['multi_match']['query'] if 'multi_match' in query else query['match']['text']).lower();rows=[{**r,'_score':1.0} for r in rows if term in r['_source']['text'].lower()]
        return httpx.Response(200,json={'timed_out':False,'_shards':{'failed':0},'hits':{'total':{'value':len(rows),'relation':'eq'},'hits':rows}})
    return httpx.Response(500,json={'error':'unexpected route'})
original=httpx.Client
def mock_client(*args,**kwargs):
    if str(kwargs.get('base_url')) != 'http://127.0.0.1:19208': raise AssertionError('unexpected HTTP destination')
    if kwargs.get('transport') is not None: raise AssertionError('unexpected transport')
    kwargs['transport']=httpx.MockTransport(handler)
    return original(*args,**kwargs)
httpx.Client=mock_client
'''


@pytest.fixture
def process_cli(tmp_path_factory):
    parent=tmp_path_factory.mktemp('q');root=parent/'k';state=parent/'http.json'
    state.write_text(json.dumps({'indices':{},'counter':0,'partial':False}),encoding='utf-8')
    (parent/'sitecustomize.py').write_text(SITECUSTOMIZE,encoding='utf-8')
    env={k:v for k,v in os.environ.items() if not k.startswith(('RAG_','ARP_','OPENSEARCH_','POSTGRES_','OPENAI_','LLM_','TEST_LLM_'))}
    env.update(PYTHONPATH=str(parent),PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',R2A8_FAKE_STATE=str(state))
    def run(*args,expected=0):
        p=subprocess.run([sys.executable,'-B',str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'),*args,'--storage-root',str(root)],capture_output=True,text=True,env=env,timeout=120)
        assert p.returncode==expected,(p.stdout,p.stderr)
        return json.loads(p.stdout) if p.stdout else p.stderr
    return parent,root,state,run


def test_production_independent_cli_full_lifecycle(process_cli):
    parent,root,state_path,run=process_cli
    cluster='test-cluster';url='http://127.0.0.1:19208'
    init=run('init','--kb','demo','--production-prepare-only','--enable-production-bootstrap','--cluster-uuid',cluster)
    ns=init['namespace']
    assert run('new','--kb','demo','--production-prepare-only','--cluster-uuid',cluster,'--namespace',ns)['status']=='created'
    a,b=parent/'a.md',parent/'b.md'
    a.write_bytes(b'# Alpha\nold alpha\n');b.write_bytes(b'# Beta\nkeep beta\n')
    common=('--production-pending','--cluster-uuid',cluster,'--namespace',ns,'--opensearch-url',url)
    write=common+('--enable-production-indexing',)
    first=run('insert','--kb','demo','--file',str(parent/'*.md'),*write)
    assert first['status']=='activated'
    q=run('query','--kb','demo','--text','alpha',*common)
    assert q['search']['total']==1 and q['search']['results'][0]['document_reference']['source_sha256']==hashlib.sha256(a.read_bytes()).hexdigest()
    registry,store=_isolated_targets(str(root));pub=PublicationService(registry,store)
    oldhead=pub.get_head('demo');doc=next(x['document_id'] for x in current_snapshot(pub,'demo').documents if x['source_locator']=='a.md')
    with registry.connection() as db:
        evidence=ProductionIndexEvidence.model_validate_json(db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',('demo',oldhead.active_publication_id)).fetchone()[0])
    sessions=SessionService.for_verified_publication(registry,store,kb_id='demo',publication_id=evidence.publication_id,generation_id=evidence.generation_id,namespace=ns,url=url,cluster_uuid=cluster,index_uuid=evidence.index_uuid,manifest_sha256=evidence.manifest_sha256)
    old=QueryApplication.open(sessions,kb_id='demo',ttl_seconds=600)
    try:
        a.write_bytes(b'# Alpha\nnew alpha\n')
        result=run('update','--kb','demo','--file',str(a),*write)
        assert result['status']=='activated' and pub.get_head('demo').revision==2
        assert run('query','--kb','demo','--text','old alpha',*common)['search']['total']==0
        q=run('query','--kb','demo','--text','new alpha',*common)
        assert q['search']['total']==1 and q['search']['results'][0]['document_reference']['source_sha256']==hashlib.sha256(a.read_bytes()).hexdigest()
        assert 'old alpha' in old.read_tool.read(doc).text
        assert run('delete','--kb','demo','--doc_name','a.md',*write)['status']=='activated'
        assert run('query','--kb','demo','--text','alpha',*common)['search']['total']==0
        assert run('query','--kb','demo','--text','beta',*common)['search']['total']==1
        fake_indices=json.loads(state_path.read_text(encoding='utf-8'))['indices']
        with registry.connection() as db:
            rows=db.execute('SELECT v.environment,v.evidence_json,g.physical_index_name FROM publication_validations v JOIN index_generations g ON (g.kb_id,g.generation_id)=(v.kb_id,v.generation_id) WHERE v.kb_id=?',('demo',)).fetchall()
            assert len(rows)==3
            for row in rows:
                ev=ProductionIndexEvidence.model_validate_json(row['evidence_json'])
                assert row['environment']=='production' and ev.cluster_uuid==cluster
                assert ev.index_uuid==fake_indices[row['physical_index_name']]['uuid']
        before=pub.get_head('demo')
        assert run('update','--kb','demo','--file',str(parent/'missing.md'),*write,expected=2)
        assert pub.get_head('demo')==before
        data=json.loads(state_path.read_text(encoding='utf-8'));data['partial']=True;state_path.write_text(json.dumps(data),encoding='utf-8')
        b.write_bytes(b'# Beta\nchanged beta\n')
        failed=run('update','--kb','demo','--file',str(b),*write,expected=1)
        assert failed['status']=='failed' and failed['stage']=='build' and pub.get_head('demo')==before
        assert run('query','--kb','demo','--text','keep beta',*common)['search']['total']==1
        assert 'old alpha' in old.read_tool.read(doc).text
        with registry.connection() as db:
            assert db.execute('PRAGMA user_version').fetchone()[0]==6
            assert not db.execute('PRAGMA foreign_key_check').fetchall()
    finally:old.close()
