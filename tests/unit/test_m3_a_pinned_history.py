"""Production-path historical publication verification with hermetic HTTP."""
import httpx
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration, ActivationRequest, KBScopeViolation
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.generation_http import M3AOpenSearch, M3AHTTPError
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.registry import Registry
from agentic_rag.sessions.service import SessionService
from agentic_rag.sessions.pinned_search import search_units
from tests.support.pinned_read import read_unit
from tests.support.pinned_find import find_unit
from test_m3_a_http import fake_state, UUID


def test_production_pinned_history_across_update(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp('h')
    registry, store = Registry(root/'registry.sqlite3'), AssetStore(root/'a')
    registry.initialize()
    persistence = DocumentPersistence(registry, store)
    doc = Document(kb_id='c', document_id='d', source_locator='d.md')
    register_c_document(persistence, document=doc, version_id='v1', revision_id='r1',
        source=b'# Old needle\n', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1'))
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    states, transports = {}, {}
    original_client = httpx.Client
    def handler(request):
        if request.url.path == '/':
            return httpx.Response(200,json={'cluster_uuid':'test-cluster','version':{'distribution':'opensearch'}})
        for name, transport in transports.items():
            if request.url.path.startswith('/'+name):
                return transport.handle_request(request)
        return httpx.Response(404,json={})
    def mocked_client(*args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(handler)
        return original_client(*args, **kwargs)
    monkeypatch.setattr('agentic_rag.indexing.generation_http.httpx.Client', mocked_client)
    def publish(number):
        service = PublicationService(registry, store)
        generation = IndexGeneration(kb_id='c', generation_id=f'g{number}', index_definition_id='bm25', schema_version='s1', generation_number=number, physical_index_name=physical_index_name(definition, number))
        manifest = prepare_full_kb_candidate(service, definition=definition, generation=generation, publication_id=f'p{number}', expected_head=service.get_head('c'))
        with registry.connection() as db:
            ns = db.execute('select namespace from publication_environment').fetchone()[0]
        state, transport = fake_state(generation.physical_index_name)
        states[number], transports[generation.physical_index_name] = state, transport
        # Route the build's cluster-level bulk call to this newly created index only.
        def build_handler(request):
            return transport.handle_request(request)
        adapter = M3AOpenSearch(service=service,kb_id='c',publication_id=f'p{number}',generation_id=f'g{number}',environment='production',namespace=ns,url='http://127.0.0.1:9210',cluster_uuid='test-cluster',transport=httpx.MockTransport(build_handler))
        # Temporarily use a client factory preserving this explicit build transport.
        monkeypatch.setattr('agentic_rag.indexing.generation_http.httpx.Client', original_client)
        adapter.close()
        adapter = M3AOpenSearch(service=service,kb_id='c',publication_id=f'p{number}',generation_id=f'g{number}',environment='production',namespace=ns,url='http://127.0.0.1:9210',cluster_uuid='test-cluster',transport=transport)
        try: adapter.build_and_audit()
        finally: adapter.close()
        monkeypatch.setattr('agentic_rag.indexing.generation_http.httpx.Client', mocked_client)
        backend = VerifiedOpenSearchBackend(service=service,kb_id='c',publication_id=f'p{number}',generation_id=f'g{number}',namespace=ns,url='http://127.0.0.1:9210',cluster_uuid='test-cluster',index_uuid=UUID,manifest_sha256=manifest.sha256)
        service.bind_verified_opensearch(backend)
        service.validate('c',f'p{number}')
        h=service.get_head('c')
        result=service.activate(ActivationRequest(kb_id='c',candidate_publication_id=f'p{number}',expected_publication_id=h.active_publication_id,expected_revision=h.revision,operation_id=f'op{number}'),require_full_kb=True)
        assert result.status == 'activated'
        sessions=SessionService.for_verified_publication(registry,store,kb_id='c',publication_id=f'p{number}',generation_id=f'g{number}',namespace=ns,url='http://127.0.0.1:9210',cluster_uuid='test-cluster',index_uuid=UUID,manifest_sha256=manifest.sha256)
        token='x'*40
        snap=sessions.create_session('c',operation_id=f'session{number}',token=token,ttl_seconds=3600)
        return manifest,sessions,token,snap
    m1,s1,t1,q1=publish(1)
    register_c_document(persistence, document=doc, version_id='v2', revision_id='r2',source=b'# New needle\n',extension='md',previous_version_id='v1')
    m2,s2,t2,q2=publish(2)
    for manifest,svc,token,snap,expected in ((m1,s1,t1,q1,'Old'),(m2,s2,t2,q2,'New')):
        unit=manifest.entries[0].units[0].ref.unit_id
        scope=svc.resolve_session('c',snap.session_id,token=token)
        assert scope.publication_id == manifest.publication_id
        hits=search_units(svc,kb_id='c',session_id=snap.session_id,token=token,query='needle')
        assert hits['hits'][0]['unit_id']==unit
        read=read_unit(svc,kb_id='c',session_id=snap.session_id,token=token,document_id='d',unit_id=unit)
        found=find_unit(svc,kb_id='c',session_id=snap.session_id,token=token,document_id='d',unit_id=unit,query=expected)
        assert expected in read['text'] and found['matches'] and read['version_id']==manifest.entries[0].version.ref.version_id
    with pytest.raises(KBScopeViolation):
        s1.validate_scope('c',s1.resolve_session('c',q1.session_id,token=t1).model_copy(update={'generation_id':'g2'}),token=t1)
    for field in ('wrong_uuid','blocked','changed'):
        states[1][field] = False if field == 'blocked' else True
        with pytest.raises(M3AHTTPError):
            s1._publication.verify_query_publication('c','p1')
        states[1][field] = True if field == 'blocked' else False
