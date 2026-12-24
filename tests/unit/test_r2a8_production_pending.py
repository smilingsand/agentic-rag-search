"""Production-mode Pending publication using network-disabled MockTransport."""
import json
from uuid import uuid4
import httpx
import pytest

from agentic_rag.indexing.generation_documents import index_spec
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.query import QueryApplication
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production


@pytest.fixture
def http_state():
    state={'indices':{},'partial':False,'tamper':False,'wrong_cluster':False,'wrong_uuid':False,'mapping':False,'requests':[]}
    def handle(req):
        path,method=req.url.path,req.method
        state['requests'].append((method,path))
        if path=='/':
            return httpx.Response(200,json={'cluster_uuid':'wrong' if state['wrong_cluster'] else 'synthetic-cluster','version':{'distribution':'opensearch'}})
        if path.startswith('/_resolve/index/'):
            prefix=path.split('/')[-1].rstrip('*')
            return httpx.Response(200,json={'indices':[{'name':n} for n in state['indices'] if n.startswith(prefix)],'aliases':[],'data_streams':[]})
        if path=='/_bulk':
            lines=req.content.decode().splitlines();items=[]
            for i in range(0,len(lines),2):
                ident=json.loads(lines[i])['create'];data=state['indices'][ident['_index']]
                data['docs'][ident['_id']]=json.loads(lines[i+1]);items.append({'create':{'_index':ident['_index'],'_id':ident['_id'],'status':201}})
            return httpx.Response(200,json={'errors':state['partial'],'items':items})
        bits=path.strip('/').split('/');name=bits[0];suffix=bits[1] if len(bits)>1 else ''
        data=state['indices'].get(name)
        if not suffix and method=='PUT':
            if data is not None:return httpx.Response(400,json={'error':'exists'})
            state['indices'][name]={'uuid':uuid4().hex,'docs':{},'blocked':False,'descriptions':0,'mappings':json.loads(req.content)['mappings']};return httpx.Response(200,json={'acknowledged':True})
        if data is None:return httpx.Response(404,json={})
        if not suffix:
            data['descriptions']+=1
            uuid='changed' if state['wrong_uuid'] and data['descriptions']>1 else data['uuid']
            settings={'uuid':uuid,'number_of_shards':'1','number_of_replicas':'0','blocks':{'write':str(data['blocked']).lower()}}
            mapping={'dynamic':'true','properties':{}} if state['mapping'] else data.get('mappings',index_spec()['mappings'])
            return httpx.Response(200,json={name:{'aliases':{},'settings':{'index':settings},'mappings':mapping}})
        if suffix=='_refresh':return httpx.Response(200,json={'_shards':{'failed':0}})
        if suffix=='_settings':data['blocked']=True;return httpx.Response(200,json={'acknowledged':True})
        if suffix=='_search':
            docs=dict(data['docs'])
            if state['tamper'] and docs:
                k=next(iter(docs));docs[k]={**docs[k],'text':'corrupted'}
            rows=[{'_index':name,'_id':k,'_source':v} for k,v in docs.items()]
            body=json.loads(req.content);query=body.get('query',{})
            if 'match' in query or 'multi_match' in query:
                term=(query['multi_match']['query'] if 'multi_match' in query else query['match']['text']).lower()
                rows=[{**row,'_score':1.0} for row in rows if term in row['_source']['text'].lower()]
            total=len(rows);order=[k for k in body.get('sort',[]) if k!='_doc']
            if order:
                key=lambda row:[row['_source'][k] for k in order]
                rows=sorted((r for r in rows if 'search_after' not in body or key(r)>body['search_after']),key=key)
            rows=rows[:body.get('size',10)]
            return httpx.Response(200,json={'timed_out':False,'_shards':{'failed':0},'hits':{'total':{'value':total,'relation':'eq'},'hits':rows}})
        return httpx.Response(500,json={})
    return state,httpx.MockTransport(handle)


def prepare(w, directory, name, content):
    path=directory/name;path.write_bytes(content)
    p=w.prep;head=p.pub.get_head('demo')
    cs=p.pending.register('demo',expected_head=head,changes=[dict(action='insert',name=name,source_sha256=digest(content),processing_profile='markdown')])
    p.enable('demo',cs);ticket=p.work_item('demo',cs,name);p.parse_item(p.capture_source(ticket,path))
    return w.prepare('demo',cs,build_candidate_spec(p,'demo',cs))


def test_production_ready_cas_and_session_read(production,http_state):
    parent,marker,pub,prep=production;state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    w=PendingPublicationWorkflow(prep)
    try:
        pin=prepare(w,parent,'alpha.md',b'# alpha content')
        w.build(pin)
        with pub.registry.connection() as db:
            row=db.execute('SELECT environment,evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',('demo',pin.target.publication_id)).fetchone()
            evidence=json.loads(row['evidence_json']);assert row['environment']=='production' and evidence['cluster_uuid']==marker['cluster_uuid']
            assert evidence['index_uuid']==state['indices'][pin.target.physical_index_name]['uuid']
        assert pub.get_head('demo').active_publication_id is None
        receipt=w.publish(pin);assert receipt.status=='activated' and receipt.head.revision==1
        sessions=SessionService.for_verified_publication(pub.registry,pub.store,kb_id='demo',publication_id=pin.target.publication_id,
            generation_id=pin.target.generation_id,namespace=marker['namespace'],url='http://127.0.0.1:9200',cluster_uuid=marker['cluster_uuid'],
            index_uuid=evidence['index_uuid'],manifest_sha256=pin.target.manifest_sha256)
        app=QueryApplication.open(sessions,kb_id='demo',ttl_seconds=600)
        try:
            doc=current_snapshot(pub,'demo').documents[0]['document_id']
            read=app.read_tool.read(doc)
            assert 'alpha content' in read.text and read.start_line==1
            assert read.evidence.document_reference.source_path=='alpha.md'
            assert read.evidence.document_reference.source_sha256==digest(b'# alpha content')
            assert app.find_tool.find(doc,'alpha').matches
        finally:app.close()
    finally:backend.close()


@pytest.mark.parametrize('failure', ['partial','tamper','wrong_cluster','wrong_uuid','mapping'])
def test_production_failed_index_cannot_advance_head(production,http_state,failure):
    parent,marker,pub,prep=production;state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    w=PendingPublicationWorkflow(prep)
    try:
        pin=prepare(w,parent,'alpha.md',b'# alpha content');state[failure]=True
        with pytest.raises((ValueError,RuntimeError)):
            w.build(pin)
        assert pub.get_head('demo').active_publication_id is None and pub.get_head('demo').revision==0
        with pub.registry.connection() as db:
            assert db.execute('SELECT count(*) FROM publication_validations').fetchone()[0]==0
    finally:backend.close()


def test_production_pending_cli_uses_production_evidence(production,http_state,monkeypatch,capsys):
    from tests.support.legacy_kb_admin import main
    parent,marker,pub,prep=production;state,transport=http_state
    original=httpx.Client
    def mocked_client(*args,**kwargs):
        assert kwargs.get('transport') is None
        kwargs['transport']=transport
        return original(*args,**kwargs)
    monkeypatch.setattr(httpx,'Client',mocked_client)
    path=parent/'cli.md';path.write_bytes(b'# CLI production candidate')
    code=main(['insert','--kb','demo','--file',str(path),'--storage-root',str(prep.store.root),
        '--production-pending','--enable-production-indexing','--namespace',marker['namespace'],
        '--cluster-uuid',marker['cluster_uuid'],'--opensearch-url','http://127.0.0.1:9200'])
    result=json.loads(capsys.readouterr().out)
    assert code==0 and result['status']=='activated' and result['mode']=='isolated-production-pending',result
    assert pub.get_head('demo').revision==1
    code=main(['query','--kb','demo','--text','production','--storage-root',str(prep.store.root),
        '--production-pending','--namespace',marker['namespace'],'--cluster-uuid',marker['cluster_uuid'],
        '--opensearch-url','http://127.0.0.1:9200'])
    query=json.loads(capsys.readouterr().out)
    assert code==0 and query['search']['total']==1 and query['search']['results'][0]['document_reference']['source_path']=='cli.md'
    with pub.registry.connection() as db:
        row=db.execute('SELECT environment,evidence_json FROM publication_validations').fetchone()
        assert row['environment']=='production' and json.loads(row['evidence_json'])['backend_id']=='opensearch-verified'


def test_production_rejects_unowned_index_before_create(production,http_state):
    parent,marker,pub,prep=production;state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    w=PendingPublicationWorkflow(prep)
    try:
        pin=prepare(w,parent,'unowned.md',b'# synthetic')
        prefix=pin.target.physical_index_name.rsplit('-g',1)[0]+'-g'
        state['indices'][prefix+'999999']={'uuid':'foreign','docs':{},'blocked':True,'descriptions':0}
        with pytest.raises(RuntimeError,match='unowned'):
            w.build(pin)
        assert not any(method=='PUT' for method,_ in state['requests'])
        assert pub.get_head('demo').active_publication_id is None
    finally:backend.close()


def test_production_failure_preserves_existing_active(production,http_state):
    parent,marker,pub,prep=production;state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    w=PendingPublicationWorkflow(prep)
    try:
        first=prepare(w,parent,'base.md',b'# retained content');w.build(first);w.publish(first)
        before=pub.get_head('demo');second=prepare(w,parent,'later.md',b'# candidate content')
        state['partial']=True
        with pytest.raises(RuntimeError):w.build(second)
        assert pub.get_head('demo')==before and before.active_publication_id==first.target.publication_id
        state['partial']=False
        with pub.registry.connection() as db:
            evidence=json.loads(db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',('demo',first.target.publication_id)).fetchone()[0])
        sessions=SessionService.for_verified_publication(pub.registry,pub.store,kb_id='demo',publication_id=first.target.publication_id,
            generation_id=first.target.generation_id,namespace=marker['namespace'],url='http://127.0.0.1:9200',cluster_uuid=marker['cluster_uuid'],
            index_uuid=evidence['index_uuid'],manifest_sha256=first.target.manifest_sha256)
        app=QueryApplication.open(sessions,kb_id='demo',ttl_seconds=600)
        try:
            doc=current_snapshot(pub,'demo').documents[0]['document_id']
            assert 'retained content' in app.read_tool.read(doc).text
        finally:app.close()
    finally:backend.close()


def test_production_ready_reaudits_before_cas(production,http_state):
    parent,marker,pub,prep=production;state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    w=PendingPublicationWorkflow(prep)
    try:
        pin=prepare(w,parent,'ready.md',b'# pending verification');w.build(pin)
        state['tamper']=True
        with pytest.raises(RuntimeError):w.publish(pin)
        assert pub.get_head('demo').revision==0
        state['tamper']=False;state['wrong_uuid']=True
        with pytest.raises(RuntimeError):w.publish(pin)
        assert pub.get_head('demo').revision==0
        state['wrong_uuid']=False
        assert w.publish(pin).status=='activated'
    finally:backend.close()


def test_production_ready_survives_reopen(production,http_state):
    from agentic_rag.production_pending_preparation import open_preparation
    parent,marker,pub,prep=production;state,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    w=PendingPublicationWorkflow(prep)
    pin=prepare(w,parent,'restart.md',b'# restart publication')
    w.build(pin);backend.close()
    prep2=open_preparation(str(prep.store.root),namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'])
    backend2=ProductionPendingBackend(prep2,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        assert PendingPublicationWorkflow(prep2).publish(pin).status=='activated'
        assert prep2.pub.get_head('demo').active_publication_id==pin.target.publication_id
    finally:backend2.close()


def test_production_requires_scoped_loopback_and_authorization(production,http_state):
    from agentic_rag.registry.migrations import RegistrySchemaError
    _,marker,pub,prep=production;state,transport=http_state
    base=dict(preparation=prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    for options in ({'enabled':False},{'url':'http://example.com:9200'},{'cluster_uuid':'wrong'}):
        with pytest.raises((ValueError,RuntimeError,RegistrySchemaError)):
            ProductionPendingBackend(**(base|options))
    assert state['requests']==[] and pub.get_head('demo').revision==0


def test_production_cli_requires_explicit_indexing_flag(production,http_state,capsys):
    from tests.support.legacy_kb_admin import main
    parent,marker,pub,prep=production;state,_=http_state
    path=parent/'denied.md';path.write_bytes(b'# no permission')
    with pytest.raises(SystemExit) as exc:
        main(['insert','--kb','demo','--file',str(path),'--storage-root',str(prep.store.root),
            '--production-pending','--namespace',marker['namespace'],'--cluster-uuid',marker['cluster_uuid'],
            '--opensearch-url','http://127.0.0.1:9200'])
    assert exc.value.code==2 and pub.get_head('demo').revision==0 and state['requests']==[]
