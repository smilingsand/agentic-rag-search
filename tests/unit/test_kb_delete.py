"""Isolated published KB fixture and Registry history migration; no real sockets."""
import json
import sqlite3
from types import SimpleNamespace
import httpx
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow
from agentic_rag.registry import Registry, migrations
from test_m3_a_http import fake_state

@pytest.fixture
def system(tmp_path_factory, monkeypatch):
    import socket
    import agentic_rag.kb_admin as cli
    import agentic_rag.indexing.generation_http as module
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    def forbidden(*args, **kwargs):
        raise AssertionError('Real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    root = tmp_path_factory.mktemp('d')
    registry, store = Registry(root / 'k' / 'registry.sqlite3'), AssetStore(root / 'k')
    bootstrap_new_registry(kb_id='c', namespace='a' * 32, registry=registry, store=store, enabled=True)
    persistence = DocumentPersistence(registry, store)
    for kb, name in (('c', 'a'), ('c', 'b'), ('c', 'z'), ('other', 'a')):
        register_c_document(persistence,
            document=Document(kb_id=kb, document_id=name, source_locator=name + '.md'),
            version_id='v1', revision_id='r1', source=('# Synthetic ' + name).encode(), extension='md',
            create_kb=KnowledgeBase(kb_id=kb, name=kb, status='active', config_revision='1'))
    states = {}
    def handler(req):
        if req.url.path == '/':
            return httpx.Response(200, json={'cluster_uuid': 'test-cluster', 'version': {'distribution': 'opensearch'}})
        index = (json.loads(req.content.splitlines()[0])['create']['_index']
                 if req.url.path == '/_bulk' else req.url.path.split('/')[1])
        if index not in states:
            states[index] = fake_state(index)
        return states[index][1].handler(req)
    transport = httpx.MockTransport(handler)
    original = module.httpx.Client
    monkeypatch.setattr(module.httpx, 'Client', lambda *a, **kw: original(*a, **dict(kw, transport=transport)))
    monkeypatch.setattr(cli, '_service', lambda create: persistence)
    for key, value in dict(ARP_INDEX_ALLOWED_KB='c', ARP_INDEX_NAMESPACE='a' * 32,
                           ARP_OPENSEARCH_URL='http://127.0.0.1:9210',
                           ARP_OPENSEARCH_CLUSTER_UUID='test-cluster').items():
        monkeypatch.setenv(key, value)
    service = PublicationService(registry, store)
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25-m3a-v1', backend='opensearch',
                                 strategy='bm25', schema_version='1')
    generation = IndexGeneration(kb_id='c', generation_id='initial', index_definition_id=definition.index_definition_id,
        schema_version='1', generation_number=1, physical_index_name=physical_index_name(definition, 1))
    manifest = prepare_full_kb_candidate(service, definition=definition, generation=generation,
                                         publication_id='initial', expected_head=service.get_head('c'))
    workflow = ProductionWorkflow(service)
    token = workflow.create(kb_id='c', publication_id='initial', action='insert', cluster_uuid='test-cluster')
    workflow.build_index(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210', write_authorized=True)
    workflow.publish(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210')
    return SimpleNamespace(root=root, registry=registry, store=store, persistence=persistence,
                           cli=cli, states=states, manifest=manifest, head=service.get_head('c'))

def test_v4_migration_preserves_workflow_and_history(system):
    from registry_history_fixture import copy_registry_fixture
    target = sqlite3.connect(':memory:', isolation_level=None)
    with system.registry.connection() as source:
        copy_registry_fixture(source, target, 4)
    before = target.execute('SELECT * FROM production_workflows').fetchall()
    history = target.execute('SELECT * FROM schema_migrations').fetchall()
    migrations.migrate(target)
    assert target.execute('SELECT * FROM production_workflows').fetchall() == before
    assert target.execute('SELECT * FROM schema_migrations WHERE version<5').fetchall() == history
    assert not target.execute('PRAGMA foreign_key_check').fetchall()
    migrations.check_current(target)
    target.close()
