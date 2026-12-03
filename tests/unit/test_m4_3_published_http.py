"""One synthetic production-path M4.2 QueryApplication through the existing Web app."""
import json
import socket
import httpx
import pytest
from fastapi.testclient import TestClient
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration, ActivationRequest
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.registry import Registry
from agentic_rag.web.app import create_app
from agentic_rag.web.service import WebQueryService
from test_m3_a_http import fake_state, UUID


@pytest.mark.parametrize('dynamic', [False, True])
def test_published_query_application_via_http(tmp_path_factory,monkeypatch,dynamic):
    def forbidden(*args,**kwargs):raise AssertionError('No real network or taxonomy load')
    # Windows asyncio needs its own socketpair; block outbound HTTP/TCP creation instead.
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',forbidden)
    monkeypatch.setattr(socket,'create_connection',forbidden)
    monkeypatch.setattr('agentic_rag.classification.taxonomy.load_taxonomy',forbidden)
    root=tmp_path_factory.mktemp('p')
    registry,store=Registry(root/'registry.sqlite3'),AssetStore(root/'a')
    registry.initialize()
    persistence=DocumentPersistence(registry,store)
    register_c_document(persistence,document=Document(kb_id='c',document_id='generic',source_locator='guide.md'),
        version_id='v1',revision_id='r1',source=b'# Synthetic\nneedle one\nneedle two\n',extension='md',
        create_kb=KnowledgeBase(kb_id='c',name='Synthetic C',status='active',config_revision='1'))
    service=PublicationService(registry,store)
    definition=IndexDefinition(kb_id='c',index_definition_id='bm25',backend='opensearch',strategy='bm25',schema_version='s1')
    generation=IndexGeneration(kb_id='c',generation_id='g1',index_definition_id='bm25',schema_version='s1',generation_number=1,physical_index_name=physical_index_name(definition,1))
    manifest=prepare_full_kb_candidate(service,definition=definition,generation=generation,publication_id='p1',expected_head=service.get_head('c'))
    with registry.connection() as db:namespace=db.execute('select namespace from publication_environment').fetchone()[0]
    state,transport=fake_state(generation.physical_index_name)
    pins=dict(kb_id='c',publication_id='p1',generation_id='g1',namespace=namespace,url='http://127.0.0.1:9210',cluster_uuid='test-cluster',index_uuid=UUID,manifest_sha256=manifest.sha256)
    adapter=M3AOpenSearch(service=service,environment='production',transport=transport,**{k:v for k,v in pins.items() if k not in ('index_uuid','manifest_sha256')})
    try:adapter.build_and_audit()
    finally:adapter.close()
    original=httpx.Client
    def client(*args,**kwargs):
        kwargs['transport']=transport
        return original(*args,**kwargs)
    monkeypatch.setattr('agentic_rag.indexing.generation_http.httpx.Client',client)
    service.bind_verified_opensearch(VerifiedOpenSearchBackend(service=service,**pins))
    service.validate('c','p1')
    assert service.activate(ActivationRequest(kb_id='c',candidate_publication_id='p1',expected_publication_id=None,expected_revision=0,operation_id='activate'),require_full_kb=True).status=='activated'
    publication = {k: pins[k] for k in ('kb_id','namespace','url','cluster_uuid')} if dynamic else pins
    config = dict(registry_path=str(registry.path),asset_root=str(store.root),publication=publication)
    query_config=root/'query.json'
    query_config.write_text(json.dumps(config))
    catalog=root/'catalog.json'
    catalog.write_text(json.dumps({'knowledge_bases': [dict(kb_id='c', name='Synthetic C',
        query_config=config if dynamic else str(query_config))]}))
    web=WebQueryService.from_config(catalog)
    with TestClient(create_app(web),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as browser:
        assert browser.get('/api/knowledge-bases').json()['knowledge_bases']==[dict(kb_id='c',name='Synthetic C')]
        selected=browser.post('/api/query/select',json={'kb_id':'c'})
        assert selected.status_code==200,selected.text
        view=selected.json()['data']['view_id']
        hits=browser.post('/api/query/search',json=dict(view_id=view,query='needle')).json()['data']
        assert hits['total']==1 and hits['result_kind']=='candidate'
        hit=hits['results'][0]
        read=browser.post('/api/query/read',json=dict(view_id=view,candidate=hit['candidate']))
        assert read.status_code==200,read.text
        assert read.json()['data']['text']=='# Synthetic\nneedle one\nneedle two\n'
        assert read.json()['data']['lines'][1]==dict(number=2,text='needle one')
        found=browser.post('/api/query/find',json=dict(view_id=view,candidate=hit['candidate'],query='needle',max_matches=1))
        assert found.status_code==200,found.text
        assert found.json()['data']['matches'][0]['start_line']==2
        assert found.json()['data']['has_more']
        app=next(iter(web._browsers.values()))['app']
        from agentic_rag.query import QueryApplication
        from agentic_rag.repository.published import PublishedDocumentRepository
        from agentic_rag.tools.find import FindInDocumentTool
        assert type(app) is QueryApplication and type(app.repository) is PublishedDocumentRepository
        assert type(app.find_tool) is FindInDocumentTool
        assert browser.post('/api/query/close',json={'view_id':view}).status_code==200
        assert app.status().state=='closed'
    # Only the synthetic Mock index saw build writes. No other root/service is opened.
    assert service.get_head('c').active_publication_id=='p1'
