import json
import httpx
import pytest
from agentic_rag.indexing.generation_http import M3AHTTPError, M3AOpenSearch
from agentic_rag.indexing.generation_documents import index_spec, materialize
from test_m3_a_materialize import candidate

UUID = 'test-index-uuid'


def fake_state(index):
    state = {'created': False, 'wrong_cluster': False, 'alias': False, 'partial': False,
             'documents': {}, 'requests': [], 'corrupt': False, 'wrong_uuid': False, 'missing': False, 'changed': False, 'blocked': False, 'truncated': False, 'wrong_mapping': False}
    def handler(req):
        state['requests'].append((req.method, req.url.path))
        if req.url.path == '/':
            return httpx.Response(200, json={'cluster_uuid': 'wrong' if state['wrong_cluster'] else 'test-cluster', 'version': {'distribution': 'opensearch'}})
        if req.url.path == '/' + index:
            if req.method == 'PUT':
                state['created'] = True
                return httpx.Response(200, json={'acknowledged': True})
            if not state['created']:
                return httpx.Response(404, json={})
            settings = {'uuid': 'other' if state['wrong_uuid'] else UUID, 'number_of_shards': '1', 'number_of_replicas': '0', 'blocks': {'write': 'true' if state['blocked'] else 'false'}}
            return httpx.Response(200, json={index: {'aliases': {'old': {}} if state['alias'] else {}, 'settings': {'index': settings}, 'mappings': ({'dynamic': 'true', 'properties': {}} if state['wrong_mapping'] else index_spec('s1')['mappings'])}})
        if req.url.path == '/' + index + '/_settings' and req.method == 'PUT':
            state['blocked'] = True
            return httpx.Response(200, json={'acknowledged': True})
        if req.url.path == '/_bulk':
            lines = req.content.decode().splitlines()
            responses = []
            for pos in range(0, len(lines), 2):
                identity = json.loads(lines[pos])['create']
                state['documents'][identity['_id']] = json.loads(lines[pos + 1])
                responses.append({'create': {'_index': identity['_index'], '_id': identity['_id'], 'status': 201}})
            return httpx.Response(200, json={'errors': state['partial'], 'items': responses})
        if req.url.path == '/' + index + '/_refresh':
            return httpx.Response(200, json={'_shards': {'failed': 0}})
        if req.url.path == '/' + index + '/_search':
            docs = dict(state['documents'])
            if state['missing'] and docs:
                docs.pop(next(iter(docs)))
            if state['changed'] and docs:
                key = next(iter(docs))
                docs[key] = {**docs[key], 'text': 'altered'}
            if state['corrupt']:
                docs['u-' + 'f' * 64] = {'text': 'extra'}
            rows = [{'_index': index, '_id': key, '_source': value} for key, value in docs.items()]
            request = json.loads(req.content)
            if 'match' in request.get('query', {}):
                rows = [{**row, '_score': 1.0} for row in rows]
            total = {'value': len(rows), 'relation': 'gte' if state['truncated'] else 'eq'}
            return httpx.Response(200, json={'timed_out': False, '_shards': {'failed': 0},
                'hits': {'total': total, 'hits': rows}})
        return httpx.Response(500, json={})
    return state, httpx.MockTransport(handler)


def adapter(candidate, transport):
    service, _ = candidate
    with service.registry.connection() as db:
        env = db.execute('select mode, namespace from publication_environment').fetchone()
    return M3AOpenSearch(service=service, kb_id='c', publication_id='p1', generation_id='g1',
        environment=env['mode'], namespace=env['namespace'], url='http://127.0.0.1:9210',
        cluster_uuid='test-cluster', transport=transport)


def test_mock_manifest_build_and_visible_set(candidate):
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    client = adapter(candidate, transport)
    try:
        assert client.index == index
        uuid = client.build()
        assert uuid == UUID
        assert state['documents'] == materialize(service, kb_id='c', publication_id='p1', generation_id='g1')
        assert client.verify_visible(uuid) is True
        assert service.get_head('c').active_publication_id is None
        for mode in ('corrupt', 'missing', 'changed'):
            state[mode] = True
            with pytest.raises(M3AHTTPError): client.verify_visible(uuid)
            state[mode] = False
    finally:
        client.close()


def test_mock_wrong_cluster_alias_uuid_and_bulk_failure(candidate):
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    client = adapter(candidate, transport)
    try:
        state['wrong_cluster'] = True
        with pytest.raises(M3AHTTPError): client.build()
        assert ('PUT', '/' + index) not in state['requests']
        state['wrong_cluster'] = False
        with pytest.raises(M3AHTTPError, match='uncertain'):
            client.create(index_spec('s1'))
        client.close()
        client = adapter(candidate, transport)
        client.create(index_spec('s1'))
        docs = materialize(service, kb_id='c', publication_id='p1', generation_id='g1')
        key = next(iter(docs))
        with pytest.raises(M3AHTTPError): client.bulk_create(UUID, {key: {**docs[key], 'text': 'altered'}})
        with pytest.raises(M3AHTTPError): client.bulk_create('wrong', docs)
        state['alias'] = True
        with pytest.raises(M3AHTTPError): client.bulk_create(UUID, docs)
        state['alias'] = False
        state['wrong_uuid'] = True
        with pytest.raises(M3AHTTPError): client.bulk_create(UUID, docs)
        state['wrong_uuid'] = False
        state['partial'] = True
        with pytest.raises(M3AHTTPError): client.bulk_create(UUID, docs)
    finally:
        client.close()


def test_collision_and_untrusted_target_fail_closed(candidate):
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    state['created'] = True
    client = adapter(candidate, transport)
    try:
        with pytest.raises(M3AHTTPError): client.create(index_spec('s1'))
        assert ('PUT', '/' + index) not in state['requests']
    finally:
        client.close()
    with pytest.raises(TypeError):
        M3AOpenSearch(service=service, kb_id='c', publication_id='p1', generation_id='g1', environment='offline-test', namespace='x', url='http://127.0.0.1:9210', cluster_uuid='test-cluster', index='agentic-rag-test1-documents-v1', transport=transport)


class OfflineHTTPBackend:
    """Test-only adapter to M2's offline evidence, never production proof."""
    def __init__(self, client, index_uuid):
        self.client, self.index_uuid = client, index_uuid

    def validate(self, manifest, namespace):
        from agentic_rag.publication import IndexEvidence
        from agentic_rag.publication.manifest import canonical, digest
        if namespace != self.client.namespace or manifest != self.client.manifest:
            raise M3AHTTPError('Backend scope mismatch')
        self.client.verify_sealed(self.index_uuid)
        identity = dict(definition=manifest.definition.model_dump(), generation=manifest.generation.model_dump())
        revision = digest(canonical(dict(cluster=self.client.cluster_uuid, index_uuid=self.index_uuid,
                                         manifest=manifest.sha256, namespace=namespace)))
        return IndexEvidence(environment='offline-test', namespace=namespace, backend_id='m3a-http-mock',
            backend_revision=revision, kb_id=manifest.kb_id, publication_id=manifest.publication_id,
            generation_id=manifest.generation.generation_id, physical_index_name=manifest.generation.physical_index_name,
            manifest_sha256=manifest.sha256, generation_sha256=digest(canonical(identity)),
            unit_set_sha256=manifest.unit_set_sha256)


def test_m2_offline_ready_rechecks_seal_and_preserves_head(candidate):
    from agentic_rag.domain.contracts import ActivationRequest
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    client = adapter(candidate, transport)
    try:
        uuid = client.build()
        service._backend = OfflineHTTPBackend(client, uuid)
        with pytest.raises(M3AHTTPError):
            service.validate('c', 'p1')
        assert service.get_head('c').active_publication_id is None
        client.seal(uuid)
        assert client.verify_sealed(uuid)
        state['truncated'] = True
        with pytest.raises(M3AHTTPError): client.verify_sealed(uuid)
        state['truncated'] = False
        assert service.validate('c', 'p1').status == 'ready'
        state['blocked'] = False
        with pytest.raises(M3AHTTPError):
            service.activate(ActivationRequest(kb_id='c', candidate_publication_id='p1',
                expected_publication_id=None, expected_revision=0, operation_id='op1'))
        assert service.get_head('c').active_publication_id is None
        state['blocked'] = True
        result = service.activate(ActivationRequest(kb_id='c', candidate_publication_id='p1',
            expected_publication_id=None, expected_revision=0, operation_id='op1'))
        assert result.status == 'activated'
        state['changed'] = True
        with pytest.raises(M3AHTTPError):
            service.verify_query_publication('c', 'p1')
    finally:
        client.close()


def test_over_limit_fails_before_search(candidate, monkeypatch):
    import agentic_rag.indexing.generation_http as module
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    client = adapter(candidate, transport)
    try:
        monkeypatch.setattr(module, 'materialize', lambda *_args, **_kw: {str(i): {} for i in range(10000)})
        with pytest.raises(M3AHTTPError, match='one-page'):
            client.verify_visible(UUID)
        assert not any(path.endswith('/_search') for _, path in state['requests'])
    finally:
        client.close()


@pytest.fixture(autouse=True)
def deny_real_network(monkeypatch):
    import socket
    def blocked(*args, **kwargs):
        raise AssertionError('Real network forbidden in transport tests')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket, 'create_connection', blocked)


def test_full_build_and_audit_is_diagnostic_only(candidate):
    from agentic_rag.indexing.generation_http import IndexAudit
    service, _ = candidate
    manifest = service.get_manifest('c', 'p1')
    state, transport = fake_state(manifest.generation.physical_index_name)
    client = adapter(candidate, transport)
    try:
        proof = client.build_and_audit()
        assert isinstance(proof, IndexAudit)
        assert (proof.index_uuid, proof.cluster_uuid, proof.document_count) == (UUID, 'test-cluster', 1)
        assert proof.manifest_sha256 == manifest.sha256
        assert proof.unit_set_sha256 == manifest.unit_set_sha256
        from agentic_rag.publication.manifest import canonical, digest
        from agentic_rag.publication.index_validation import verify_index_for_ready, IndexNotVerified
        assert proof.observed_documents_sha256 == digest(canonical(state['documents']))
        assert len(proof.observed_mapping_settings_sha256) == 64
        with pytest.raises(IndexNotVerified, match='not READY evidence'):
            verify_index_for_ready(proof, environment='production')
        with pytest.raises(IndexNotVerified):
            verify_index_for_ready(proof, environment='offline-test')
        assert state['blocked'] and service.get_head('c').active_publication_id is None
        assert service.get_publication('c', 'p1').status == 'preparing'
        with pytest.raises(M3AHTTPError, match='already attempted'):
            client.build()
    finally:
        client.close()


@pytest.mark.parametrize('failure', ['partial', 'changed', 'truncated', 'wrong_cluster', 'wrong_mapping'])
def test_audit_failure_never_retries_writes(candidate, failure):
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    state[failure] = True
    client = adapter(candidate, transport)
    try:
        with pytest.raises(M3AHTTPError):
            client.build_and_audit()
        writes = [(m, p) for m, p in state['requests'] if m in ('PUT', 'POST')]
        state[failure] = False
        with pytest.raises(M3AHTTPError):
            client.build()
        assert [(m, p) for m, p in state['requests'] if m in ('PUT', 'POST')] == writes
        assert service.get_head('c').active_publication_id is None
    finally:
        client.close()


def test_full_kb_update_rejects_before_index_create(candidate):
    from agentic_rag.domain.contracts import Document
    from agentic_rag.ingestion import DocumentPersistence
    from agentic_rag.ingestion.c_pipeline import register_c_document
    from agentic_rag.registry import RegistryConflict
    service, _ = candidate
    index = service.get_manifest('c', 'p1').generation.physical_index_name
    state, transport = fake_state(index)
    client = adapter(candidate, transport)
    try:
        register_c_document(DocumentPersistence(service.registry, service.store),
            document=Document(kb_id='c', document_id='new', source_locator='new.md'),
            version_id='v1', revision_id='r1', source=b'# new', extension='md')
        with pytest.raises(RegistryConflict):
            client.build_and_audit()
        assert ('PUT', '/' + index) not in state['requests']
    finally:
        client.close()


def reopen_pinned(candidate, transport, manifest_sha, index_uuid=UUID):
    service, _ = candidate
    with service.registry.connection() as db:
        env = db.execute('select mode, namespace from publication_environment').fetchone()
    return M3AOpenSearch.reopen_sealed(
        service=service, kb_id='c', publication_id='p1', generation_id='g1',
        environment=env['mode'], namespace=env['namespace'],
        url='http://127.0.0.1:9210', cluster_uuid='test-cluster', transport=transport,
        expected_manifest_sha256=manifest_sha, expected_index_uuid=index_uuid)


@pytest.mark.parametrize('failure', [None, 'wrong_cluster', 'wrong_uuid', 'wrong_mapping',
                                     'alias', 'missing', 'changed', 'corrupt', 'truncated', 'unsealed'])
def test_reopen_sealed_full_readback(candidate, failure):
    from agentic_rag.publication.index_validation import verify_index_for_ready, IndexNotVerified
    service, _ = candidate
    manifest = service.get_manifest('c', 'p1')
    state, transport = fake_state(manifest.generation.physical_index_name)
    initial = adapter(candidate, transport)
    try:
        initial.build_and_audit()
    finally:
        initial.close()
    state['requests'].clear()
    if failure == 'unsealed':
        state['blocked'] = False
    elif failure:
        state[failure] = True
    if failure:
        with pytest.raises(M3AHTTPError):
            recovered = reopen_pinned(candidate, transport, manifest.sha256)
            try:
                recovered.revalidate_sealed(UUID)
            finally:
                recovered.close()
    else:
        recovered = reopen_pinned(candidate, transport, manifest.sha256)
        try:
            audit = recovered.revalidate_sealed(UUID)
            assert (audit.manifest_sha256, audit.index_uuid, audit.document_count) == (manifest.sha256, UUID, 1)
            with pytest.raises(IndexNotVerified):
                verify_index_for_ready(audit, environment='production')
            with pytest.raises(M3AHTTPError): recovered.refresh(UUID)
            with pytest.raises(M3AHTTPError): recovered.build()
            with pytest.raises(M3AHTTPError): recovered.bulk_create(UUID, {})
        finally:
            recovered.close()
    assert all(method == 'GET' or (method == 'POST' and path.endswith('/_search'))
               for method, path in state['requests'])
    assert service.get_head('c').active_publication_id is None


def test_reopen_sealed_rejects_wrong_pins_and_stale_candidate(candidate):
    from agentic_rag.domain.contracts import Document
    from agentic_rag.ingestion import DocumentPersistence
    from agentic_rag.ingestion.c_pipeline import register_c_document
    from agentic_rag.registry import RegistryConflict
    service, _ = candidate
    manifest = service.get_manifest('c', 'p1')
    state, transport = fake_state(manifest.generation.physical_index_name)
    initial = adapter(candidate, transport)
    try:
        initial.build_and_audit()
    finally:
        initial.close()
    with pytest.raises(M3AHTTPError): reopen_pinned(candidate, transport, '0' * 64)
    with pytest.raises(M3AHTTPError): reopen_pinned(candidate, transport, manifest.sha256, 'wrong')
    recovered = reopen_pinned(candidate, transport, manifest.sha256)
    try:
        register_c_document(DocumentPersistence(service.registry, service.store),
            document=Document(kb_id='c', document_id='new', source_locator='new.md'),
            version_id='v1', revision_id='r1', source=b'# new', extension='md')
        with pytest.raises(RegistryConflict): recovered.revalidate_sealed(UUID)
    finally:
        recovered.close()
    assert service.get_head('c').active_publication_id is None


@pytest.mark.parametrize('stale', [False, True])
def test_verified_production_backend_with_mock_http(tmp_path_factory, monkeypatch, stale):
    from agentic_rag.assets import AssetStore
    from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
    from agentic_rag.ingestion import DocumentPersistence
    from agentic_rag.ingestion.c_pipeline import register_c_document
    from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
    from agentic_rag.publication import PublicationService, Selection, physical_index_name
    from agentic_rag.publication.index_validation import check_evidence, IndexNotVerified
    from agentic_rag.registry import Registry
    root = tmp_path_factory.mktemp('v')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root / 'a')
    registry.initialize()
    item = register_c_document(DocumentPersistence(registry, store),
        document=Document(kb_id='c', document_id='d', source_locator='d.md'),
        version_id='v', revision_id='r', source=b'# Synthetic\n', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1')).registered
    service = PublicationService(registry, store)
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    generation = IndexGeneration(kb_id='c', generation_id='g1', index_definition_id='bm25', schema_version='s1',
        generation_number=1, physical_index_name=physical_index_name(definition, 1))
    service.register_index(definition, generation)
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'),
        selections=(Selection(version=item.version.ref, revision_id='r', units=tuple(u.ref for u in item.units),
                              derived_assets=tuple(a.ref for a in item.derived_assets)),))
    manifest = service.get_manifest('c', 'p1')
    with registry.connection() as db:
        namespace = db.execute('select namespace from publication_environment').fetchone()['namespace']
    state, transport = fake_state(generation.physical_index_name)
    initial = M3AOpenSearch(service=service, kb_id='c', publication_id='p1', generation_id='g1',
        environment='production', namespace=namespace, url='http://127.0.0.1:9210',
        cluster_uuid='test-cluster', transport=transport)
    try:
        initial.build_and_audit()
    finally:
        initial.close()
    import agentic_rag.indexing.generation_http as module
    original_client = module.httpx.Client
    def mocked_client(*args, **kwargs):
        kwargs['transport'] = transport
        return original_client(*args, **kwargs)
    monkeypatch.setattr(module.httpx, 'Client', mocked_client)
    backend = VerifiedOpenSearchBackend(service=service, kb_id='c', publication_id='p1', generation_id='g1',
        namespace=namespace, url='http://127.0.0.1:9210', cluster_uuid='test-cluster',
        index_uuid=UUID, manifest_sha256=manifest.sha256)
    evidence = backend.validate(manifest, namespace)
    assert evidence.environment == 'production' and evidence.index_uuid == UUID
    with pytest.raises(IndexNotVerified): check_evidence(manifest, namespace, evidence)
    with pytest.raises(IndexNotVerified): service.validate('c', 'p1')
    state['changed'] = True
    with pytest.raises(M3AHTTPError): backend.validate(manifest, namespace)
    state['changed'] = False
    service.bind_verified_opensearch(backend)
    assert service.validate('c', 'p1').status == 'ready'
    from agentic_rag.domain.contracts import ActivationRequest
    request = ActivationRequest(kb_id='c', candidate_publication_id='p1',
        expected_publication_id=None, expected_revision=0, operation_id='production-op')
    with pytest.raises(IndexNotVerified): service.activate(request)
    if stale:
        from agentic_rag.registry import RegistryConflict
        register_c_document(DocumentPersistence(registry, store),
            document=Document(kb_id='c', document_id='new', source_locator='new.md'),
            version_id='v1', revision_id='r1', source=b'# new', extension='md')
        with pytest.raises(RegistryConflict): service.activate(request, require_full_kb=True)
        assert service.get_head('c').active_publication_id is None
        return
    state['changed'] = True
    with pytest.raises(M3AHTTPError): service.activate(request, require_full_kb=True)
    assert service.get_head('c').active_publication_id is None
    state['changed'] = False
    asset_path = store.root.joinpath(*item.units[0].ref.content_asset.storage_ref.split('/'))
    original_asset = asset_path.read_bytes()
    asset_path.write_bytes(b'corrupt synthetic asset')
    try:
        with pytest.raises(Exception): service.activate(request, require_full_kb=True)
        assert service.get_head('c').active_publication_id is None
    finally:
        asset_path.write_bytes(original_asset)
    state['blocked'] = False
    with pytest.raises(M3AHTTPError): service.activate(request, require_full_kb=True)
    assert service.get_head('c').active_publication_id is None
    state['blocked'] = True
    result = service.activate(request, require_full_kb=True)
    assert result.status == 'activated' and result.head.active_publication_id == 'p1'
    assert service.activate(request, require_full_kb=True) == result
    from agentic_rag.sessions.service import SessionService
    from tests.support.pinned_read import read_unit
    from agentic_rag.domain.contracts import KBScopeViolation
    sessions = SessionService.for_verified_publication(registry, store, kb_id='c',
        publication_id='p1', generation_id='g1', namespace=namespace,
        url='http://127.0.0.1:9210', cluster_uuid='test-cluster',
        index_uuid=UUID, manifest_sha256=manifest.sha256)
    token = 'x' * 40
    session = sessions.create_session('c', operation_id='prod-session', token=token, ttl_seconds=300)
    scope = sessions.resolve_session('c', session.session_id, token=token)
    assert (scope.publication_id, scope.generation_id) == ('p1', 'g1')
    unit_id = item.units[0].ref.unit_id
    read = read_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                     document_id='d', unit_id=unit_id)
    assert read['text'] == '# Synthetic' and read['source_sha256'] == item.version.source_sha256
    from agentic_rag.sessions.pinned_search import search_units
    from tests.support.pinned_find import find_unit
    found = search_units(sessions, kb_id='c', session_id=session.session_id, token=token, query='Synthetic')
    assert len(found['hits']) == 1 and found['hits'][0]['unit_id'] == unit_id
    match = find_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                      document_id='d', unit_id=unit_id, query='Synthetic')
    assert match['matches'][0]['line'] == 1 and match['source_sha256'] == read['source_sha256']
    with pytest.raises(KBScopeViolation):
        search_units(sessions, kb_id='other', session_id=session.session_id, token=token, query='Synthetic')
    with pytest.raises(KBScopeViolation):
        find_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                  document_id='d', unit_id='wrong', query='Synthetic')
    with pytest.raises(KBScopeViolation):
        sessions.validate_scope('c', scope.model_copy(update={'generation_id': 'g2'}), token=token)
    with pytest.raises(KBScopeViolation):
        read_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                  document_id='d', unit_id='other')
    state['changed'] = True
    with pytest.raises(M3AHTTPError): service.verify_query_publication('c', 'p1')
    # Index text is checked by the explicit audit, not routine session resolution.
    assert sessions.resolve_session('c', session.session_id, token=token) == scope
    state['changed'] = False
    # Search does not traverse content assets, but Read/Find and maintenance do.
    from agentic_rag.assets import AssetIntegrityError
    asset = item.units[0].ref.content_asset
    path = store.root.joinpath(*asset.storage_ref.split('/'))
    original = path.read_bytes()
    reads = []
    read_file = AssetStore._read_file
    def tracked(store_instance, name, *, limit):
        reads.append(name)
        return read_file(store_instance, name, limit=limit)
    monkeypatch.setattr(AssetStore, '_read_file', tracked)
    path.write_bytes(b'changed synthetic content')
    try:
        assert len(search_units(sessions, kb_id='c', session_id=session.session_id,
                                token=token, query='Synthetic')['hits']) == 1
        assert path not in reads
        with pytest.raises(AssetIntegrityError):
            read_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                      document_id='d', unit_id=unit_id)
        with pytest.raises(AssetIntegrityError):
            find_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                      document_id='d', unit_id=unit_id, query='Synthetic')
        with pytest.raises(AssetIntegrityError):
            service.verify_query_publication('c', 'p1')
    finally:
        path.write_bytes(original)
    claim = store._claim_path(asset)
    original_claim = claim.read_bytes()
    claim.write_bytes(b'corrupt claim')
    try:
        with pytest.raises(AssetIntegrityError):
            read_unit(sessions, kb_id='c', session_id=session.session_id, token=token,
                      document_id='d', unit_id=unit_id)
    finally:
        claim.write_bytes(original_claim)
