"""Conservative index work reuse; synthetic local candidates and HTTP mocks only."""
import json
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.indexing.generation_http import M3AOpenSearch, M3AHTTPError
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow
from agentic_rag.registry import Registry
from test_m3_a_http import candidate, adapter, fake_state, UUID


@pytest.fixture(autouse=True)
def isolated_io(tmp_path_factory, monkeypatch):
    import socket
    base = tmp_path_factory.getbasetemp().resolve()
    original = Registry.connection
    def connection(registry, *args, **kwargs):
        assert registry.path.resolve().is_relative_to(base), 'Registry outside synthetic run'
        return original(registry, *args, **kwargs)
    def forbidden(*args, **kwargs):
        raise AssertionError('Real network forbidden')
    monkeypatch.setattr(Registry, 'connection', connection)
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)


@pytest.fixture
def production_candidate(tmp_path_factory, monkeypatch):
    import agentic_rag.indexing.generation_http as module
    root = tmp_path_factory.mktemp('b')
    registry, store = Registry(root / 'registry.sqlite3'), AssetStore(root / 'a')
    registry.initialize()
    register_c_document(DocumentPersistence(registry, store),
        document=Document(kb_id='c', document_id='d', source_locator='d.md'), version_id='v', revision_id='r',
        source=b'# Synthetic', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1'))
    service = PublicationService(registry, store)
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    generation = IndexGeneration(kb_id='c', generation_id='g1', index_definition_id='bm25', schema_version='s1',
        generation_number=1, physical_index_name=physical_index_name(definition, 1))
    manifest = prepare_full_kb_candidate(service, definition=definition, generation=generation,
                                         publication_id='p1', expected_head=service.get_head('c'))
    workflow = ProductionWorkflow(service)
    token = workflow.create(kb_id='c', publication_id='p1', action='insert', cluster_uuid='test-cluster')
    state, transport = fake_state(generation.physical_index_name)
    original = module.httpx.Client
    monkeypatch.setattr(module.httpx, 'Client', lambda *a, **kw: original(*a, **dict(kw, transport=transport)))
    return service, workflow, token, state


def test_same_path_index_and_independent_publish_counts(production_candidate, monkeypatch):
    import agentic_rag.indexing.generation_http as module
    service, workflow, token, state = production_candidate
    original = module.materialize
    calls = []
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(module, 'materialize', counted)
    row = workflow.build_index(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210', write_authorized=True)
    assert row['stage'] == 'ready'
    index_audits = sum(path.endswith('/_search') for _, path in state['requests'])
    index_materializations = len(calls)
    # A new service exercises the independent stage, without an in-memory proof.
    reopened = ProductionWorkflow(PublicationService(service.registry, service.store))
    result = reopened.publish(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210')
    assert result.status == 'activated'
    publish_audits = sum(path.endswith('/_search') for _, path in state['requests']) - index_audits
    measured = dict(index_audits=index_audits, index_materializations=index_materializations, publish_audits=publish_audits)
    print(json.dumps(measured))
    assert measured == dict(index_audits=2, index_materializations=3, publish_audits=1)


def synthetic_units(count):
    # Transport-level scale fixture: formal candidate admission is covered by
    # production_candidate. No claim of a 1001-document Registry E2E is made.
    return {f'u-{i:064x}': {'kb_id':'c', 'publication_id':'p1', 'generation_id':'g1',
        'document_id':f'd{i}', 'version_id':'v', 'revision_id':'r', 'unit_id':f'whole-{i}',
        'asset_sha256':'a'*64, 'text':f'Synthetic unit {i}'} for i in range(count)}


@pytest.mark.parametrize('count', [1001,1250])
def test_build_over_1000_units_uses_one_frozen_materialization(candidate, monkeypatch, count):
    import copy
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    state, transport = fake_state(service.get_manifest('c','p1').generation.physical_index_name)
    docs = synthetic_units(count)
    expected = copy.deepcopy(docs)
    calls, batches = [], []
    def generated(*args, **kwargs):
        calls.append(1)
        return docs
    monkeypatch.setattr(module, 'materialize', generated)
    original = transport.handler
    def handler(req):
        response = original(req)
        if req.url.path == '/_bulk':
            batches.append(len(req.content.splitlines()) // 2)
            if len(batches) == 1:
                docs[f'u-{500:064x}']['text'] = 'Changed outside frozen snapshot'
        return response
    transport.handler = handler
    client = adapter(candidate, transport)
    try:
        assert client.build() == UUID
        assert len(calls) == 1
        assert batches == [500,500,count-1000]
        assert state['documents'] == expected
        assert len(client._written_ids) == count
    finally:
        client.close()


@pytest.mark.parametrize('failure', ['same_count_change','missing','duplicate_hit','duplicate_ack','short_ack','binding_change','skipped_ack','duplicate_slice','missing_slice'])
def test_build_snapshot_failures_never_reach_ready(candidate, monkeypatch, failure):
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    state, transport = fake_state(service.get_manifest('c','p1').generation.physical_index_name)
    monkeypatch.setattr(module, 'materialize', lambda *a, **kw: synthetic_units(1001))
    client = adapter(candidate, transport)
    original = transport.handler
    def handler(req):
        response = original(req)
        if req.url.path == '/_bulk':
            if failure in ('duplicate_ack','short_ack'):
                body = response.json()
                if failure == 'duplicate_ack' and len(body['items']) > 1:
                    body['items'][1] = body['items'][0]
                elif failure == 'short_ack':
                    body['items'].pop()
                return module.httpx.Response(200,json=body)
            if failure == 'binding_change':
                client.manifest = client.manifest.model_copy(update={'publication_id':'different'})
        if req.url.path.endswith('/_search'):
            body = response.json()
            rows = body['hits']['hits']
            if failure == 'same_count_change':
                rows[0]['_source'] = dict(rows[0]['_source'],text='Altered but same count')
            elif failure == 'missing':
                rows.pop()
                body['hits']['total']['value'] -= 1
            elif failure == 'duplicate_hit':
                rows[1] = rows[0]
            return module.httpx.Response(200,json=body)
        return response
    transport.handler = handler
    if failure in ('duplicate_slice','missing_slice'):
        offsets = [0,0] if failure == 'duplicate_slice' else [0,500]
        monkeypatch.setattr(module,'range',lambda *a: offsets,raising=False)
    if failure == 'skipped_ack':
        monkeypatch.setattr(client, '_bulk_create_verified', lambda *a, **kw: 0)
    try:
        with pytest.raises(M3AHTTPError):
            client.build_and_audit()
        assert service.get_head('c').active_publication_id is None
        assert service.get_publication('c','p1').status == 'preparing'
        writes = list(state['requests'])
        with pytest.raises(M3AHTTPError):
            client.build()
        assert state['requests'] == writes
    finally:
        client.close()


@pytest.mark.parametrize('count', [0,500,501])
def test_independent_batch_keeps_full_validation_and_limits(candidate, monkeypatch, count):
    import inspect
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    state, transport = fake_state(service.get_manifest('c','p1').generation.physical_index_name)
    calls = []
    docs = synthetic_units(count)
    def generated(*a, **kw):
        calls.append(1)
        return docs
    monkeypatch.setattr(module, 'materialize', generated)
    client = adapter(candidate, transport)
    try:
        client.create(module.index_spec('s1'))
        assert tuple(inspect.signature(client.bulk_create).parameters) == ('index_uuid','documents')
        if count != 500:
            with pytest.raises(M3AHTTPError): client.bulk_create(UUID,docs)
            assert not state['documents']
        else:
            client.bulk_create(UUID,docs)
            assert len(calls) == 1 and len(state['documents']) == 500
            with pytest.raises(M3AHTTPError,match='Duplicate'):
                client.bulk_create(UUID,docs)
            assert len(calls) == 2
    finally:
        client.close()


@pytest.mark.parametrize('extra', [0,1])
def test_exact_five_mib_ndjson_limit(candidate, monkeypatch, extra):
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    index = service.get_manifest('c','p1').generation.physical_index_name
    state, transport = fake_state(index)
    key = 'u-' + '0' * 64
    empty = (json.dumps({'create':{'_index':index,'_id':key}},separators=(',',':')) + '\n' +
             json.dumps({'text':''},separators=(',',':')) + '\n').encode()
    doc = {'text':'x' * (5*1024*1024-len(empty)+extra)}
    docs = {key:doc}
    monkeypatch.setattr(module, 'materialize', lambda *a, **kw: docs)
    client = adapter(candidate, transport)
    try:
        client.create(module.index_spec('s1'))
        if extra:
            with pytest.raises(M3AHTTPError,match='oversized'):
                client.bulk_create(UUID,docs)
            assert not state['documents']
        else:
            client.bulk_create(UUID,docs)
            assert state['documents'] == docs
    finally:
        client.close()


@pytest.mark.parametrize('mutation', ['changed','missing','corrupt','wrong_uuid','wrong_mapping','alias','blocked'])
def test_independent_publish_rechecks_after_ready(production_candidate, mutation):
    service, workflow, token, state = production_candidate
    workflow.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    if mutation == 'blocked': state['blocked'] = False
    else: state[mutation] = True
    reopened = ProductionWorkflow(PublicationService(service.registry,service.store))
    with pytest.raises(M3AHTTPError):
        reopened.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')
    assert service.get_head('c').active_publication_id is None
    assert reopened.get(kb_id='c',workflow_id=token)['stage'] == 'ready'


def test_diagnostic_audit_cannot_replace_formal_ready(production_candidate, monkeypatch):
    from agentic_rag.publication.index_validation import IndexNotVerified
    service, workflow, token, state = production_candidate
    monkeypatch.setattr(service,'validate',lambda *a, **kw: None)
    with pytest.raises(IndexNotVerified):
        workflow.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    assert workflow.get(kb_id='c',workflow_id=token)['stage'] == 'uncertain'
    assert service.get_head('c').active_publication_id is None


def test_independent_batch_uncertain_response_poisoned(candidate, monkeypatch):
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    state, transport = fake_state(service.get_manifest('c','p1').generation.physical_index_name)
    docs = synthetic_units(2)
    monkeypatch.setattr(module,'materialize',lambda *a, **kw: docs)
    client = adapter(candidate,transport)
    try:
        client.create(module.index_spec('s1'))
        state['partial'] = True
        with pytest.raises(M3AHTTPError): client.bulk_create(UUID,docs)
        requests = list(state['requests'])
        state['partial'] = False
        with pytest.raises(M3AHTTPError): client.bulk_create(UUID,docs)
        assert state['requests'] == requests
    finally:
        client.close()


def test_independent_batch_validates_private_copy_of_caller_input(candidate, monkeypatch):
    import copy
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    expected = module.materialize(service,kb_id='c',publication_id='p1',generation_id='g1')
    caller_docs = copy.deepcopy(expected)
    state, transport = fake_state(service.get_manifest('c','p1').generation.physical_index_name)
    def changed_caller(*a, **kw):
        next(iter(caller_docs.values()))['text'] = 'Caller mutation while validating'
        return expected
    monkeypatch.setattr(module,'materialize',changed_caller)
    client = adapter(candidate,transport)
    try:
        client.create(module.index_spec('s1'))
        client.bulk_create(UUID,caller_docs)
        assert state['documents'] == expected
        assert caller_docs != expected
    finally:
        client.close()
