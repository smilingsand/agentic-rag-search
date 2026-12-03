"""Recovery fault injection against isolated SQLite and mock HTTP only."""
import httpx
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.generation_http import M3AHTTPError
from agentic_rag.publication import PublicationService, Selection, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow, WorkflowError
from agentic_rag.registry import Registry
from test_m3_a_http import fake_state


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def forbidden(*args, **kwargs): raise AssertionError('real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)


def setup_workflow(tmp_path_factory, monkeypatch):
    root=tmp_path_factory.mktemp('z')
    registry,store=Registry(root/'registry.sqlite3'),AssetStore(root/'a')
    registry.initialize()
    item=register_c_document(DocumentPersistence(registry,store),
        document=Document(kb_id='c',document_id='d',source_locator='d.md'),version_id='v',revision_id='r',
        source=b'# Recovery synthetic',extension='md',
        create_kb=KnowledgeBase(kb_id='c',name='synthetic',status='active',config_revision='1')).registered
    service=PublicationService(registry,store)
    definition=IndexDefinition(kb_id='c',index_definition_id='bm25',backend='opensearch',strategy='bm25',schema_version='s1')
    generation=IndexGeneration(kb_id='c',generation_id='g',index_definition_id='bm25',schema_version='s1',generation_number=1,physical_index_name=physical_index_name(definition,1))
    service.register_index(definition,generation)
    service.prepare(kb_id='c',publication_id='p',generation_id='g',expected_head=service.get_head('c'),
        selections=(Selection(version=item.version.ref,revision_id='r',units=tuple(u.ref for u in item.units),derived_assets=tuple(a.ref for a in item.derived_assets)),))
    state,transport=fake_state(generation.physical_index_name)
    original=httpx.Client
    def client(*args,**kwargs):
        kwargs['transport']=transport
        return original(*args,**kwargs)
    monkeypatch.setattr('agentic_rag.indexing.generation_http.httpx.Client',client)
    wf=ProductionWorkflow(service)
    token=wf.create(kb_id='c',publication_id='p',action='insert',cluster_uuid='test-cluster')
    return root,service,wf,token,state


def test_partial_bulk_uncertain_never_retries(tmp_path_factory,monkeypatch):
    root,service,wf,token,state=setup_workflow(tmp_path_factory,monkeypatch)
    state['partial']=True
    with pytest.raises(M3AHTTPError):
        wf.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    assert wf.get(kb_id='c',workflow_id=token)['stage']=='uncertain'
    writes=[x for x in state['requests'] if x[0] in ('PUT','POST') and not x[1].endswith('/_search')]
    restarted=ProductionWorkflow(PublicationService(Registry(root/'registry.sqlite3'),AssetStore(root/'a')))
    with pytest.raises(WorkflowError):
        restarted.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    with pytest.raises(WorkflowError): restarted.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')
    assert writes==[x for x in state['requests'] if x[0] in ('PUT','POST') and not x[1].endswith('/_search')]
    assert service.get_head('c').revision==0


def test_published_commit_ack_loss_same_token_replay(tmp_path_factory,monkeypatch):
    root,service,wf,token,state=setup_workflow(tmp_path_factory,monkeypatch)
    wf.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    original=wf._transition
    def crash(row,stage,**kw):
        if stage=='published': raise RuntimeError('simulated loss after activation commit')
        return original(row,stage,**kw)
    monkeypatch.setattr(wf,'_transition',crash)
    with pytest.raises(RuntimeError,match='simulated loss'):
        wf.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')
    assert service.get_head('c').revision==1 and wf.get(kb_id='c',workflow_id=token)['stage']=='ready'
    writes=[x for x in state['requests'] if x[0] in ('PUT','POST') and not x[1].endswith('/_search')]
    reopened=ProductionWorkflow(PublicationService(Registry(root/'registry.sqlite3'),AssetStore(root/'a')))
    result=reopened.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')
    assert result.status=='activated' and result.head.revision==1
    assert reopened.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')==result
    assert reopened.get(kb_id='c',workflow_id=token)['stage']=='published'
    assert service.get_head('c').revision==1
    assert writes==[x for x in state['requests'] if x[0] in ('PUT','POST') and not x[1].endswith('/_search')]


def test_interrupted_building_state_cannot_retry(tmp_path_factory,monkeypatch):
    root,service,wf,token,state=setup_workflow(tmp_path_factory,monkeypatch)
    row=wf.get(kb_id='c',workflow_id=token)
    wf._transition(row,'building')
    restarted=ProductionWorkflow(PublicationService(Registry(root/'registry.sqlite3'),AssetStore(root/'a')))
    with pytest.raises(WorkflowError):
        restarted.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    with pytest.raises(WorkflowError):
        restarted.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')
    assert state['requests']==[] and service.get_head('c').revision==0


def test_existing_index_collision_never_overwrites(tmp_path_factory,monkeypatch):
    root,service,wf,token,state=setup_workflow(tmp_path_factory,monkeypatch)
    state['created']=True
    with pytest.raises(M3AHTTPError):
        wf.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    writes=[x for x in state['requests'] if x[0] in ('PUT','POST') and not x[1].endswith('/_search')]
    assert writes==[] and wf.get(kb_id='c',workflow_id=token)['stage']=='uncertain'
    assert service.get_head('c').revision==0
