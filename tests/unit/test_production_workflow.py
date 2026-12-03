import sqlite3
import httpx
import pytest

from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.generation_http import M3AHTTPError
from agentic_rag.publication import PublicationService, Selection, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow, WorkflowError
from agentic_rag.registry import Registry, migrations
from test_m3_a_http import fake_state, UUID


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def forbidden(*args, **kwargs):
        raise AssertionError('real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)


def test_registry_v3_upgrade_preserves_migration_checksums():
    db = sqlite3.connect(':memory:', isolation_level=None)
    db.execute('PRAGMA foreign_keys=ON')
    migrations._apply_v1(db)
    migrations._apply_v2(db)
    migrations._apply_v3(db)
    for version, checksum in ((1, migrations._CHECKSUM), (2, migrations._V2_CHECKSUM), (3, migrations._V3_CHECKSUM)):
        db.execute('INSERT INTO schema_migrations VALUES (?,?)', (version, checksum))
    db.execute(f'PRAGMA application_id={migrations.APPLICATION_ID}')
    db.execute('PRAGMA user_version=3')
    migrations.migrate(db)
    assert db.execute('PRAGMA user_version').fetchone()[0] == 6
    assert db.execute('SELECT checksum FROM schema_migrations ORDER BY version').fetchall()[:3] == [
        (migrations._CHECKSUM,), (migrations._V2_CHECKSUM,), (migrations._V3_CHECKSUM,)]
    migrations.check_current(db)
    db.close()


@pytest.mark.parametrize('stale', [False, True])
def test_production_workflow_reopen_publish(tmp_path_factory, monkeypatch, stale):
    root = tmp_path_factory.mktemp('w')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root / 'a')
    registry.initialize()
    item = register_c_document(DocumentPersistence(registry, store),
        document=Document(kb_id='c', document_id='d', source_locator='d.md'),
        version_id='v', revision_id='r', source=b'# Synthetic', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1')).registered
    service = PublicationService(registry, store)
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    generation = IndexGeneration(kb_id='c', generation_id='g1', index_definition_id='bm25', schema_version='s1',
        generation_number=1, physical_index_name=physical_index_name(definition, 1))
    service.register_index(definition, generation)
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'),
        selections=(Selection(version=item.version.ref, revision_id='r', units=tuple(u.ref for u in item.units),
                              derived_assets=tuple(a.ref for a in item.derived_assets)),))
    state, transport = fake_state(generation.physical_index_name)
    import agentic_rag.indexing.generation_http as module
    client = module.httpx.Client
    def mock_client(*args, **kwargs):
        kwargs['transport'] = transport
        return client(*args, **kwargs)
    monkeypatch.setattr(module.httpx, 'Client', mock_client)
    workflow = ProductionWorkflow(service)
    token = workflow.create(kb_id='c', publication_id='p1', action='insert', cluster_uuid='test-cluster')
    with pytest.raises(WorkflowError): workflow.get(kb_id='other', workflow_id=token)
    with pytest.raises(WorkflowError): workflow.build_index(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210')
    row = workflow.build_index(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210', write_authorized=True)
    assert row['stage'] == 'ready' and row['index_uuid'] == UUID
    with pytest.raises(WorkflowError): workflow.build_index(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210', write_authorized=True)
    reopened = ProductionWorkflow(PublicationService(Registry(root / 'registry.sqlite3'), AssetStore(root / 'a')))
    if stale:
        from agentic_rag.registry import RegistryConflict
        register_c_document(DocumentPersistence(registry, store),
            document=Document(kb_id='c', document_id='new', source_locator='new.md'),
            version_id='v1', revision_id='r1', source=b'# new', extension='md')
        with pytest.raises(RegistryConflict): reopened.publish(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210')
        assert service.get_head('c').active_publication_id is None
    else:
        state['blocked'] = False
        with pytest.raises(M3AHTTPError): reopened.publish(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210')
        assert service.get_head('c').active_publication_id is None
        state['blocked'] = True
        result = reopened.publish(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210')
        assert result.status == 'activated'
        assert reopened.publish(kb_id='c', workflow_id=token, url='http://127.0.0.1:9210') == result
        assert reopened.get(kb_id='c', workflow_id=token)['stage'] == 'published'
        from agentic_rag.query_cli import resolve_active_pins, open_application
        from agentic_rag.publication.index_validation import IndexNotVerified
        with registry.connection() as db:
            namespace = db.execute('SELECT namespace FROM publication_environment').fetchone()[0]
        stable = dict(kb_id='c', namespace=namespace, url='http://127.0.0.1:9210', cluster_uuid='test-cluster')
        pins = resolve_active_pins(registry, store, stable)
        assert (pins['publication_id'], pins['generation_id'], pins['index_uuid']) == ('p1', 'g1', UUID)
        config = dict(registry_path=str(registry.path), asset_root=str(store.root), publication=stable)
        app = open_application(config, ttl_seconds=60, expected_kb_id='c')
        assert app.status().publication_id == 'p1'
        app.close()
        for change in (dict(cluster_uuid='other'), dict(namespace='other')):
            with pytest.raises(IndexNotVerified):
                resolve_active_pins(registry, store, dict(stable, **change))


def test_cli_token_resume_uses_registered_candidate_without_source(tmp_path_factory, monkeypatch, capsys):
    import json
    import agentic_rag.kb_admin as cli
    root = tmp_path_factory.mktemp('z')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root / 'a')
    registry.initialize()
    persistence = DocumentPersistence(registry, store)
    item = register_c_document(persistence,
        document=Document(kb_id='c', document_id='d', source_locator='d.md'),
        version_id='v', revision_id='r', source=b'# Synthetic', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1')).registered
    service = PublicationService(registry, store)
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    generation = IndexGeneration(kb_id='c', generation_id='g1', index_definition_id='bm25', schema_version='s1',
        generation_number=1, physical_index_name=physical_index_name(definition, 1))
    service.register_index(definition, generation)
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'),
        selections=(Selection(version=item.version.ref, revision_id='r', units=tuple(u.ref for u in item.units),
                              derived_assets=tuple(a.ref for a in item.derived_assets)),))
    token = ProductionWorkflow(service).create(kb_id='c', publication_id='p1', action='insert', cluster_uuid='test-cluster')
    state, transport = fake_state(generation.physical_index_name)
    import agentic_rag.indexing.generation_http as module
    original_client = module.httpx.Client
    def mocked_client(*args, **kwargs):
        kwargs['transport'] = transport
        return original_client(*args, **kwargs)
    monkeypatch.setattr(module.httpx, 'Client', mocked_client)
    monkeypatch.setattr(cli, '_service', lambda create: persistence)
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB', 'c')
    monkeypatch.setenv('ARP_OPENSEARCH_URL', 'http://127.0.0.1:9210')
    monkeypatch.setenv('ARP_OPENSEARCH_CLUSTER_UUID', 'test-cluster')
    base = ['insert', '--kb', 'c', '--workflow', token, '--enable-production-indexing']
    assert cli._legacy_main(base + ['--from', 'index', '--until', 'index']) == 0
    assert json.loads(capsys.readouterr().out)['stage'] == 'ready'
    assert cli._legacy_main(base + ['--from', 'publish', '--until', 'publish']) == 0
    assert json.loads(capsys.readouterr().out)['stage'] == 'published'
    assert cli._legacy_main(base + ['--from', 'publish', '--until', 'publish']) == 0
    assert json.loads(capsys.readouterr().out)['stage'] == 'published'
    with pytest.raises(SystemExit):
        cli._legacy_main(['insert', '--kb', 'other', '--workflow', token, '--enable-production-indexing', '--from', 'publish'])
    assert service.get_head('c').active_publication_id == 'p1'


def test_cli_resume_requires_explicit_preflight(monkeypatch):
    import agentic_rag.kb_admin as cli
    monkeypatch.setattr(cli, '_service', lambda _: pytest.fail('preflight opened Registry'))
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB', 'c')
    monkeypatch.setenv('ARP_OPENSEARCH_URL', 'http://127.0.0.1:9210')
    monkeypatch.setenv('ARP_OPENSEARCH_CLUSTER_UUID', 'test-cluster')
    for args in (['insert', '--kb', 'c', '--from', 'index'],
                 ['insert', '--kb', 'c', '--from', 'publish', '--enable-production-indexing'],
                 ['delete', '--kb', 'c', '--from', 'index', '--enable-production-indexing', '--workflow', 'invalid']):
        with pytest.raises(SystemExit):
            cli._legacy_main(args)


def test_parse_creates_persisted_workflow_without_network(tmp_path_factory, monkeypatch):
    from agentic_rag.kb_workflow import execute_production_first, plan_workflow
    root = tmp_path_factory.mktemp('parse')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root / 'a')
    registry.initialize()
    persistence = DocumentPersistence(registry, store)
    register_c_document(persistence,
        document=Document(kb_id='c', document_id='d', source_locator='old.md'),
        version_id='v', revision_id='r', source=b'# Old', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1'))
    service = PublicationService(registry, store)
    with service._transaction() as repo:
        namespace = service._bind_environment(repo)['namespace']
    source = root / 'new.md'
    source.write_text('# New', encoding='utf-8')
    tokens = []
    result = execute_production_first(plan_workflow('insert', until='parse'), kb_id='c',
        files=[str(source)], service_factory=lambda _: persistence, enabled=False, allowed_kb=None,
        url='http://127.0.0.1:9210', cluster_uuid='test-cluster', namespace=namespace, announce=tokens.append)
    assert result['stage'] == 'parsed' and tokens == [result['workflow_id']]
    row = ProductionWorkflow(PublicationService(registry, store)).get_parsed(kb_id='c', workflow_id=tokens[0])
    manifest = service.get_manifest('c', row['publication_id'])
    assert len(manifest.entries) == 2
    with registry.connection() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute('DELETE FROM parsed_workflow_receipts_v1 WHERE workflow_id=?', (tokens[0],))
    assert service.get_head('c').active_publication_id is None
    register_c_document(persistence, document=Document(kb_id='c', document_id='later', source_locator='later.md'),
        version_id='v', revision_id='r', source=b'# Later', extension='md')
    from agentic_rag.indexing.full_kb_candidate import assert_candidate_current
    from agentic_rag.registry import RegistryConflict
    with pytest.raises(RegistryConflict):
        assert_candidate_current(service, manifest)
    with pytest.raises(RegistryConflict):
        ProductionWorkflow(service).bind_parsed(kb_id='c', workflow_id=tokens[0], action='insert', cluster_uuid='test-cluster')
    with registry.connection() as db:
        assert not db.execute('SELECT 1 FROM production_workflows WHERE workflow_id=?', (tokens[0],)).fetchone()


def test_cli_parse_then_index_and_publish_same_token_without_reparse(tmp_path_factory, monkeypatch, capsys):
    import json
    import agentic_rag.kb_admin as cli
    import agentic_rag.ingestion.c_admin as admin
    import agentic_rag.indexing.generation_http as module
    root = tmp_path_factory.mktemp('e')
    registry, store = Registry(root / 'registry.sqlite3'), AssetStore(root / 'a')
    registry.initialize()
    persistence = DocumentPersistence(registry, store)
    register_c_document(persistence, document=Document(kb_id='c', document_id='old', source_locator='old.md'),
        version_id='v', revision_id='r', source=b'# Old', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1'))
    source = root / 'new.md'
    source.write_text('# New', encoding='utf-8')
    monkeypatch.setattr(cli, '_service', lambda _: persistence)
    for name in ('ARP_INDEX_NAMESPACE', 'ARP_INDEX_ALLOWED_KB', 'ARP_OPENSEARCH_URL', 'ARP_OPENSEARCH_CLUSTER_UUID'):
        monkeypatch.delenv(name, raising=False)
    assert cli._legacy_main(['insert', '--kb', 'c', '--file', str(source), '--until', 'parse']) == 0
    output = json.loads(capsys.readouterr().out)
    assert output['stage'] == 'parsed'
    token = output['workflow_id']
    service = PublicationService(registry, store)
    workflow = ProductionWorkflow(service)
    parsed = workflow.get_parsed(kb_id='c', workflow_id=token)
    manifest = service.get_manifest('c', parsed['publication_id'])
    assert len(manifest.entries) == 2
    state, transport = fake_state(manifest.generation.physical_index_name)
    original_client = module.httpx.Client
    def mocked_client(*args, **kwargs):
        kwargs['transport'] = transport
        return original_client(*args, **kwargs)
    monkeypatch.setattr(module.httpx, 'Client', mocked_client)
    monkeypatch.setattr(admin, 'parse_one', lambda *a, **kw: pytest.fail('unexpected reparse'))
    monkeypatch.setattr(admin, 'ingest_one', lambda *a, **kw: pytest.fail('unexpected intake'))
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB', 'c')
    monkeypatch.setenv('ARP_OPENSEARCH_URL', 'http://127.0.0.1:9210')
    monkeypatch.setenv('ARP_OPENSEARCH_CLUSTER_UUID', 'test-cluster')
    base = ['insert', '--kb', 'c', '--workflow', token, '--enable-production-indexing']
    assert cli._legacy_main(base + ['--from', 'index', '--until', 'index']) == 0
    assert json.loads(capsys.readouterr().out)['stage'] == 'ready'
    assert cli._legacy_main(base + ['--from', 'publish', '--until', 'publish']) == 0
    assert json.loads(capsys.readouterr().out)['stage'] == 'published'
    assert service.get_head('c').active_publication_id == manifest.publication_id


def test_failed_parse_never_announces_receipt(tmp_path_factory, monkeypatch):
    from agentic_rag.kb_workflow import execute_production_first, plan_workflow
    import agentic_rag.ingestion.c_admin as admin
    root = tmp_path_factory.mktemp('fail')
    registry, store = Registry(root / 'registry.sqlite3'), AssetStore(root / 'a')
    registry.initialize()
    persistence = DocumentPersistence(registry, store)
    register_c_document(persistence, document=Document(kb_id='c', document_id='old', source_locator='old.md'),
        version_id='v', revision_id='r', source=b'# Old', extension='md',
        create_kb=KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1'))
    source = root / 'new.md'
    source.write_text('# New', encoding='utf-8')
    monkeypatch.setattr(admin, 'parse_one', lambda *a, **kw: (_ for _ in ()).throw(ValueError('synthetic')))
    tokens = []
    result = execute_production_first(plan_workflow('insert', until='parse'), kb_id='c', files=[str(source)],
        service_factory=lambda _: persistence, enabled=False, allowed_kb=None, url=None, cluster_uuid=None,
        namespace=None, announce=tokens.append)
    assert result['status'] == 'failed' and not tokens
    with registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='parsed_workflow_receipts_v1'").fetchone()
