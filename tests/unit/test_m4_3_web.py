"""M4.3 HTTP transport/security tests. No legacy fixed output directories."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
from threading import Event
from types import SimpleNamespace as NS

from fastapi.testclient import TestClient
import pytest
from agentic_rag.web.app import create_app
from agentic_rag.web.service import WebQueryService


class FakeApplication:
    def __init__(self,kb):
        self.kb=kb
        self.state='active'
        self.calls=[]
        self.closed=0
        self.failure=None
        self.block=None
        self.ref=NS(document_id='d',title=r'C:\PRIVATE_DISK\guide.md',source_path=r'C:\PRIVATE_DISK\guide.md',
                    source_type='md',published=NS(unit=NS(unit_id='whole')))
    def status(self):return NS(kb_id=self.kb,state=self.state,expires_at=9999999999999999)
    def close(self):
        self.closed+=1
        if self.failure=='close':raise ValueError('PRIVATE_SECRET')
        self.state='closed'
    def execute(self,args):
        self.calls.append(args)
        if self.block:
            self.block[0].set()
            assert self.block[1].wait(15)
        if self.failure=='query':raise ValueError('PRIVATE_SECRET')
        if args['action']=='search':
            hits=[] if args['query']=='zero' else [NS(document_reference=self.ref,rank=1,score=2.5)]
            return NS(total=len(hits),results=hits)
        if args['action']=='read':
            more=args.get('start_line',1)>1
            return NS(text='second\n' if more else '<img onerror=alert(1)>\n',start_line=2 if more else 1,
                      end_line=2 if more else 1,total_lines=2,has_more=not more,
                      continuation=None if more else NS(model_dump=lambda:dict(document_id='d',start_line=2)))
        if args['action']=='find':
            more='cursor' in args
            cursor=NS(query=args['query'],case_sensitive=args['case_sensitive'],match_offset=1)
            hit=NS(model_dump=lambda:dict(start_line=1,end_line=1,start_column=1,end_column=3,
                matched_text='<b>',context_start_line=1,context_end_line=2,context_text='<script>attack</script>'))
            hits=[] if args['query']=='zero' else [hit]
            return NS(matches=hits,has_more=bool(hits) and not more,next_cursor=None if more or not hits else cursor,total_lines=2)
        raise AssertionError(args)


@pytest.fixture
def web():
    apps=[]
    def factory(kb):
        app=FakeApplication(kb);apps.append(app);return app
    service=WebQueryService({k:dict(name='Synthetic '+k,query_config='not-opened') for k in ('c-stage','b')},application_factory=factory)
    with TestClient(create_app(service),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        yield NS(client=client,service=service,apps=apps)


def select(web,kb='c-stage'):
    response=web.client.post('/api/query/select',json=dict(kb_id=kb))
    assert response.status_code==200,response.text
    return response.json()['data']['view_id']


def search(web,view,query='needle'):
    response=web.client.post('/api/query/search',json=dict(view_id=view,query=query))
    assert response.status_code==200,response.text
    return response.json()['data']


def test_default_import_static_catalog_and_legacy_are_inert(web, tmp_path):
    assert web.client.get('/').status_code==200
    assert web.client.get('/api/knowledge-bases').json()['knowledge_bases'][0]['kb_id']=='c-stage'
    assert not web.apps
    for url in ('/','/assets/app.js','/assets/app.css','/api/health'):
        response=web.client.get(url)
        assert response.headers['cache-control']=='no-store'
        assert "frame-ancestors 'none'" in response.headers['content-security-policy']
    assert web.client.post('/api/chat',json={'question':'never paid'}).status_code==410
    assert not web.apps
    code="""import sys
from pathlib import Path
import agentic_rag.config as config
import agentic_rag.kb_catalog as catalog
import agentic_rag.storage_paths as storage

root = Path(sys.argv[1])
config.configuration_root = lambda: root
catalog.PROJECT_ROOT = storage.PROJECT_ROOT = root
storage.DEFAULT_ROOT = root / 'kb'

violations = []

def reject(reason):
    violations.append(reason)
    raise AssertionError(reason)

def reject_runtime_io(event, args):
    if event in {'sqlite3.connect', 'socket.connect', 'socket.getaddrinfo'}:
        reject(event)
    if event == 'open' and isinstance(args[0], str):
        path = Path(args[0])
        if (path.name in {'taxonomy.yaml', 'llm.config.toml', 'agent.yaml', 'not-opened'}
                or (path.name == '.env' and path != root / '.env')):
            reject(f'unexpected configuration read: {path.name}')

sys.addaudithook(reject_runtime_io)
import agentic_rag.web.app
from agentic_rag.web.service import WebQueryService
assert WebQueryService.from_config().knowledge_bases() == [{'kb_id': 'c-stage', 'name': 'Synthetic c-stage'}]
assert 'agentic_rag.interactive' not in sys.modules
assert 'agentic_rag.classification.taxonomy' not in sys.modules
assert 'agentic_rag.llm.providers' not in sys.modules
assert not (root / 'kb').exists()
assert not violations, violations
"""
    import os
    catalog=tmp_path/'catalog.json'
    catalog.write_text(json.dumps({'knowledge_bases': [dict(kb_id='c-stage', name='Synthetic c-stage',
                                                           query_config='not-opened')]}), encoding='utf-8')
    env=dict(os.environ, RAG_KB_CATALOG=str(catalog), OPENSEARCH_EXPECTED_CLUSTER_UUID='synthetic-cluster',
             OPENSEARCH_URL='http://127.0.0.1:9210')
    result=subprocess.run([sys.executable,'-B','-c',code,str(tmp_path)],capture_output=True,text=True,env=env,timeout=30)
    assert result.returncode==0,result.stderr


def test_http_search_read_find_cursor_and_private_projection(web):
    view=select(web)
    cookie=web.client.cookies.get('arp_browser')
    assert cookie and 'HttpOnly' in web.client.post('/api/query/status',json={'view_id':view}).headers['set-cookie']
    hit=search(web,view)['results'][0]
    assert hit['rank']==1 and hit['score']==2.5 and hit['source']=='guide.md' and hit['unit_id']=='whole'
    assert 'PRIVATE' not in json.dumps(hit)
    body=dict(view_id=view,candidate=hit['candidate'])
    response=web.client.post('/api/query/read',json=body)
    assert response.json()['data']['lines']==[dict(number=1,text='<img onerror=alert(1)>')]
    assert response.json()['data']['has_more']
    response=web.client.post('/api/query/read',json={**body,'more':True})
    assert response.json()['data']['start_line']==2 and not response.json()['data']['has_more']
    response=web.client.post('/api/query/find',json={**body,'query':'needle'})
    assert response.json()['data']['returned_matches']==1 and response.json()['data']['has_more']
    response=web.client.post('/api/query/find',json={**body,'query':'needle','more':True})
    assert response.json()['data']['match_offset']==1 and not response.json()['data']['has_more']
    public=json.dumps(response.json())
    for secret in ('PRIVATE','storage_ref','source_path','publication_id','generation_id','lease_id','token','session_id'):
        assert secret not in public
    assert web.apps[0].calls[1]['expected_reference'] is web.apps[0].ref


@pytest.mark.parametrize('field',['path','physical_index_name','publication_id','index_uuid','token','session_id','expected_reference','cursor'])
def test_browser_cannot_submit_trusted_configuration(web,field):
    view=select(web)
    response=web.client.post('/api/query/search',json=dict(view_id=view,query='needle',**{field:'PRIVATE_SECRET'}))
    assert response.status_code==422 and 'PRIVATE' not in response.text
    assert not web.apps[0].calls


def test_switch_isolated_browser_owner_stale_view_and_shutdown(web):
    first=select(web)
    candidate=search(web,first)['results'][0]['candidate']
    second=select(web,'b')
    assert web.apps[0].state=='closed'
    assert web.client.post('/api/query/read',json=dict(view_id=first,candidate=candidate)).status_code==409
    assert web.client.post('/api/query/read',json=dict(view_id=second,candidate=candidate)).status_code==409
    with TestClient(create_app(web.service),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as other:
        assert other.post('/api/query/read',json=dict(view_id=second,candidate=candidate)).status_code==409
    assert web.apps[1].state=='closed'  # same service lifespan shutdown closes its owned apps


def test_zero_results_expiry_and_safe_failure(web):
    view=select(web)
    assert search(web,view,'zero')['results']==[]
    hit=search(web,view)['results'][0]
    response=web.client.post('/api/query/find',json=dict(view_id=view,candidate=hit['candidate'],query='zero'))
    assert response.json()['data']['returned_matches']==0
    web.apps[0].state='expired'
    response=web.client.post('/api/query/search',json=dict(view_id=view,query='needle'))
    assert response.status_code==410 and response.json()['failure_code']=='SESSION_EXPIRED'
    view=select(web)
    web.apps[-1].failure='query'
    response=web.client.post('/api/query/search',json=dict(view_id=view,query='needle'))
    assert response.status_code==503 and 'PRIVATE' not in response.text
    assert web.apps[-1].state=='closed'


def test_close_failure_prevents_new_kb_admission(web):
    view=select(web)
    web.apps[0].failure='close'
    response=web.client.post('/api/query/select',json={'kb_id':'b'})
    assert response.status_code==503 and response.json()['failure_code']=='SESSION_CLOSE_FAILED'
    assert len(web.apps)==1
    assert web.client.post('/api/query/search',json=dict(view_id=view,query='needle')).status_code==409
    web.apps[0].failure=None
    select(web,'b')
    assert len(web.apps)==2


def test_busy_health_origin_json_and_body_limits(web):
    view=select(web)
    entered,release=Event(),Event()
    web.apps[0].block=(entered,release)
    with ThreadPoolExecutor() as pool:
        pending=pool.submit(web.client.post,'/api/query/search',json=dict(view_id=view,query='needle'))
        try:
            assert entered.wait(5)
            assert web.client.get('/api/health').json()['busy']
            assert web.client.post('/api/query/select',json={'kb_id':'b'}).status_code==409
        finally:release.set()
        assert pending.result().status_code==200
    for headers in ({'Origin':'http://evil.invalid'},{'Host':'evil.invalid'},{'Sec-Fetch-Site':'cross-site'}):
        response=web.client.post('/api/query/close',json={'view_id':view},headers=headers)
        assert response.status_code==403 and 'content-security-policy' in response.headers
    assert web.client.post('/api/query/select',content='not-json').status_code==415
    assert web.client.post('/api/query/select',content='x'*17000,headers={'Content-Type':'application/json'}).status_code==413
    assert web.client.post('/api/query/select',json={'kb_id':'unknown'}).status_code==404


def test_unsafe_config_inert_and_expected_kb_checked_before_storage(tmp_path,monkeypatch):
    from agentic_rag.query_cli import open_application
    config=tmp_path/'bad.json'
    config.write_text(json.dumps({'knowledge_bases':[{'kb_id':'c','name':'C','query_config':'p'},{'kb_id':'c','name':'D','query_config':'q'}]}))
    assert WebQueryService.from_config(config).knowledge_bases()==[]
    config.write_text(json.dumps(dict(registry_path='PRIVATE',asset_root='PRIVATE',publication=dict(
        kb_id='other',publication_id='p',generation_id='g',namespace='n',url='u',cluster_uuid='c',index_uuid='i',manifest_sha256='h'))))
    def denied(*a,**k):raise AssertionError('No storage admission for wrong KB')
    monkeypatch.setattr('agentic_rag.query_cli.Registry',denied)
    with pytest.raises(ValueError):open_application(config,ttl_seconds=60,expected_kb_id='c')


def test_frontend_dom_behaviors():
    root=Path(__file__).resolve().parents[2]
    result=subprocess.run(['node',str(root/'tests/frontend/m4_3_dom.cjs')],capture_output=True,text=True,cwd=root)
    assert result.returncode==0,result.stdout+result.stderr
