"""CLI to Pending/CAS to actual M3-A HTTP code, using only MockTransport."""
import json
from uuid import uuid4
import httpx
import pytest

from agentic_rag.assets import AssetStore
from agentic_rag.indexing.generation_documents import index_spec
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from tests.support.pending_http import MockPendingOpenSearchIO
from agentic_rag.ingestion.pending_c import PendingCPreparation
from tests.support.legacy_kb_admin import main
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.publication.service import PublicationService
from agentic_rag.query import QueryApplication
from agentic_rag.registry import Registry
from agentic_rag.registry.pending import PendingService, current_snapshot
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network


@pytest.fixture
def bridge(tmp_path_factory):
    tmp_path=tmp_path_factory.mktemp('x')
    state={'indices':{},'partial':False,'tamper':False,'wrong_uuid':False,'requests':[]}
    def handler(req):
        path, method=req.url.path,req.method
        state['requests'].append((method,path))
        if path=='/':
            return httpx.Response(200,json={'cluster_uuid':MockPendingOpenSearchIO.cluster_uuid,'version':{'distribution':'opensearch'}})
        if path=='/_bulk':
            lines=req.content.decode().splitlines(); items=[]
            for i in range(0,len(lines),2):
                ident=json.loads(lines[i])['create']; data=state['indices'][ident['_index']]
                data['docs'][ident['_id']]=json.loads(lines[i+1])
                items.append({'create':{'_index':ident['_index'],'_id':ident['_id'],'status':201}})
            return httpx.Response(200,json={'errors':state['partial'],'items':items})
        bits=path.strip('/').split('/'); name=bits[0]; suffix=bits[1] if len(bits)>1 else ''
        data=state['indices'].get(name)
        if not suffix and method=='PUT':
            if data is not None: return httpx.Response(400,json={'error':'exists'})
            state['indices'][name]={'uuid':uuid4().hex,'docs':{},'blocked':False,'descriptions':0}; return httpx.Response(200,json={'acknowledged':True})
        if data is None: return httpx.Response(404,json={})
        if not suffix:
            data['descriptions'] += 1
            observed_uuid='changed-uuid' if state['wrong_uuid'] and data['descriptions'] > 1 else data['uuid']
            settings={'uuid':observed_uuid,'number_of_shards':'1','number_of_replicas':'0','blocks':{'write':str(data['blocked']).lower()}}
            return httpx.Response(200,json={name:{'aliases':{},'settings':{'index':settings},'mappings':index_spec()['mappings']}})
        if suffix=='_refresh': return httpx.Response(200,json={'_shards':{'failed':0}})
        if suffix=='_settings':
            data['blocked']=True; return httpx.Response(200,json={'acknowledged':True})
        if suffix=='_search':
            docs=dict(data['docs'])
            if state['tamper'] and docs:
                first=next(iter(docs)); docs[first]={**docs[first],'text':'changed'}
            rows=[{'_index':name,'_id':k,'_source':v} for k,v in docs.items()]
            return httpx.Response(200,json={'timed_out':False,'_shards':{'failed':0},'hits':{'total':{'value':len(rows),'relation':'eq'},'hits':rows}})
        return httpx.Response(500,json={})
    root=tmp_path/'k';root.mkdir();registry=Registry(root/'registry.sqlite3');store=AssetStore(root);registry.initialize()
    io=MockPendingOpenSearchIO(httpx.MockTransport(handler))
    backend=OfflineGenerationVerifier(store,io)
    pub=PublicationService.for_offline_tests(registry,store,backend);io.bind(pub)
    workflow=PendingPublicationWorkflow(PendingCPreparation(PendingService(pub,ttl_us=3_600_000_000)))
    yield root,workflow,state
    io.close()


def call(workflow,capsys,*args):
    code=main(list(args),pending_workflow_factory=lambda root:workflow)
    return code,json.loads(capsys.readouterr().out)


def test_cli_pending_mock_http_publication_and_read(bridge,tmp_path,capsys):
    root,w,state=bridge
    code,result=call(w,capsys,'new','--kb','demo','--storage-root',str(root))
    assert code==0 and result['status']=='created' and result['declared_type'] is None
    a,b=tmp_path/'a.md',tmp_path/'b.md';a.write_text('# First\nalpha text\n',encoding='utf-8');b.write_text('# Second\nbeta text\n',encoding='utf-8')
    code,result=call(w,capsys,'insert','--kb','demo','--file',str(tmp_path/'*.md'))
    assert code==0 and result['status']=='activated', result
    assert w.pub.get_head('demo').revision==1
    assert any(p=='/_bulk' for _,p in state['requests'])
    sessions=SessionService.for_offline_tests(w.pub.registry,w.pub.store,w.backend)
    app=QueryApplication.open(sessions,kb_id='demo',ttl_seconds=600)
    try:
        rows=current_snapshot(w.pub,'demo').documents
        doc=next(x['document_id'] for x in rows if x['source_locator']=='a.md')
        read=app.read_tool.read(doc)
        assert 'alpha text' in read.text and read.evidence.document_reference.source_path=='a.md'
        assert app.find_tool.find(doc, 'alpha').matches
    finally: app.close()
    a.write_text('# First\nupdated text\n',encoding='utf-8')
    code,result=call(w,capsys,'update','--kb','demo','--file',str(a))
    assert code==0 and result['status']=='activated' and w.pub.get_head('demo').revision==2
    sessions=SessionService.for_offline_tests(w.pub.registry,w.pub.store,w.backend)
    app=QueryApplication.open(sessions,kb_id='demo',ttl_seconds=600)
    try: assert 'updated text' in app.read_tool.read(doc).text
    finally: app.close()
    code,result=call(w,capsys,'delete','--kb','demo','--doc_name','a.md')
    assert code==0 and result['status']=='activated', result
    assert [x['source_locator'] for x in current_snapshot(w.pub,'demo').documents]==['b.md']


def test_mock_http_partial_bulk_and_tamper_preserve_head(bridge,tmp_path,capsys):
    root,w,state=bridge
    assert call(w,capsys,'new','--kb','demo','--storage-root',str(root))[0]==0
    a=tmp_path/'a.md';a.write_bytes(b'# original')
    assert call(w,capsys,'insert','--kb','demo','--file',str(a))[0]==0
    old=w.pub.get_head('demo')
    state['partial']=True;b=tmp_path/'b.md';b.write_bytes(b'# candidate')
    code,result=call(w,capsys,'insert','--kb','demo','--file',str(b))
    assert code==1 and result['stage']=='build' and w.pub.get_head('demo')==old
    state['partial']=False;state['tamper']=True
    c=tmp_path/'c.md';c.write_bytes(b'# changed candidate')
    code,result=call(w,capsys,'insert','--kb','demo','--file',str(c))
    assert code==1 and result['stage']=='build' and 'Visible index does not match' in result['error']
    assert w.pub.get_head('demo')==old
    state['tamper']=False;state['wrong_uuid']=True
    d=tmp_path/'d.md';d.write_bytes(b'# uuid candidate')
    code,result=call(w,capsys,'insert','--kb','demo','--file',str(d))
    assert code==1 and result['stage']=='build' and 'UUID changed' in result['error']
    assert w.pub.get_head('demo')==old
    state['wrong_uuid']=False
    sessions=SessionService.for_offline_tests(w.pub.registry,w.pub.store,w.backend)
    app=QueryApplication.open(sessions,kb_id='demo',ttl_seconds=600)
    try:
        doc=current_snapshot(w.pub,'demo').documents[0]['document_id']
        assert 'original' in app.read_tool.read(doc).text
    finally: app.close()


def test_bridge_refuses_non_mock_transport():
    with httpx.HTTPTransport() as transport:
        with pytest.raises(ValueError,match='MockTransport'):
            MockPendingOpenSearchIO(transport)
