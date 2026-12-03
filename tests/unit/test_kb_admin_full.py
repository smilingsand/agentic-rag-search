import json
import pytest

from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import IndexDefinition
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.registry import Registry
from test_m3_a_http import fake_state


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def forbidden(*args, **kwargs):
        raise AssertionError('real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)


@pytest.mark.parametrize('partial', [False, True])
def test_first_full_workflow_announces_token_before_index_writes(tmp_path_factory, monkeypatch, partial):
    import agentic_rag.indexing.generation_http as http_module
    from agentic_rag.kb_workflow import execute_production_first, execute_production_resume, plan_workflow
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    from agentic_rag.publication.production_workflow import WorkflowError

    root = tmp_path_factory.mktemp('f')
    registry = Registry(root / 'b' / 'registry.sqlite3')
    store = AssetStore(root / 'b')
    namespace = 'a' * 32
    bootstrap_new_registry(kb_id='c', namespace=namespace, registry=registry, store=store, enabled=True)
    persistence = DocumentPersistence(registry, store)
    publication = PublicationService(registry, store)
    before = publication.get_head('c')
    source = root / 'one.md'
    source.write_bytes(b'# Synthetic document')
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25-m3a-v1',
        backend='opensearch', strategy='bm25', schema_version='1')
    index = physical_index_name(definition, 1)
    state, transport = fake_state(index)
    state['partial'] = partial
    tokens = []

    def receipt(token):
        with registry.connection() as db:
            return db.execute('SELECT stage, publication_id FROM production_workflows WHERE kb_id=? AND workflow_id=?',
                              ('c', token)).fetchone()

    def announce(token):
        assert not tokens
        assert receipt(token)['stage'] == 'prepared'
        assert publication.get_head('c') == before
        assert all(method == 'GET' for method, _ in state['requests'])
        tokens.append(token)

    original_handler = transport.handler
    def handler(req):
        if req.method == 'PUT' or req.url.path == '/_bulk':
            assert len(tokens) == 1
            assert receipt(tokens[0])['stage'] == 'building'
        return original_handler(req)
    transport.handler = handler

    original_client = http_module.httpx.Client
    def mocked_client(*args, **kwargs):
        kwargs['transport'] = transport
        return original_client(*args, **kwargs)
    monkeypatch.setattr(http_module.httpx, 'Client', mocked_client)

    runtime = dict(kb_id='c', service_factory=lambda _: persistence, enabled=True,
                   allowed_kb='c', url='http://127.0.0.1:9210', cluster_uuid='test-cluster')
    initial_plan = plan_workflow('insert')
    if partial:
        with pytest.raises(RuntimeError, match='inspect receipt before retry'):
            execute_production_first(initial_plan, files=[str(source)], namespace=namespace, announce=announce, **runtime)
        token, = tokens
        assert receipt(token)['stage'] == 'uncertain'
        assert publication.get_head('c') == before
        requests = state['requests'][:]
        with pytest.raises(WorkflowError, match='Only an unbound prepared workflow'):
            execute_production_resume(plan_workflow('insert', 'index', 'index'), workflow_id=token,
                                      files=None, expected_namespace=namespace, require_namespace=True, **runtime)
        assert state['requests'] == requests
        assert receipt(token)['stage'] == 'uncertain'
        assert publication.get_head('c') == before
    else:
        result = execute_production_first(initial_plan, files=[str(source)], namespace=namespace, announce=announce, **runtime)
        token, = tokens
        assert result['stage'] == 'published' and result['workflow_id'] == token
        row = receipt(token)
        assert row['stage'] == 'published'
        assert publication.get_head('c').active_publication_id == row['publication_id']
    assert ('PUT', '/' + index) in state['requests']


def test_full_preflight_rejects_before_registry_or_source(monkeypatch):
    import agentic_rag.kb_admin as cli
    monkeypatch.setattr(cli, '_service', lambda _: pytest.fail('preflight opened Registry'))
    monkeypatch.delenv('ARP_INDEX_NAMESPACE', raising=False)
    with pytest.raises(SystemExit):
        cli._legacy_main(['insert', '--kb', 'c', '--file', 'missing.md'])


def test_bootstrap_create_only_and_cli(tmp_path_factory, monkeypatch, capsys):
    import agentic_rag.kb_admin as cli
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    root = tmp_path_factory.mktemp('b') / 'new'
    registry, store = Registry(root / 'registry.sqlite3'), AssetStore(root)
    namespace = 'b' * 32
    with pytest.raises(ValueError, match='authorization'):
        bootstrap_new_registry(kb_id='c', namespace=namespace, registry=registry, store=store)
    with pytest.raises(ValueError, match='Namespace'):
        bootstrap_new_registry(kb_id='c', namespace='not-unique', registry=registry, store=store, enabled=True)
    assert not root.exists()
    monkeypatch.setattr(cli, '_bootstrap_targets', lambda: (registry, store))
    assert cli._legacy_main(['init', '--kb', 'c', '--namespace', namespace, '--enable-production-bootstrap', '--dry-run']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'dry-run'
    assert not root.exists()
    assert cli._legacy_main(['init', '--kb', 'c', '--namespace', namespace, '--enable-production-bootstrap']) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'initialized'
    with registry.connection() as db:
        env = db.execute('SELECT mode,namespace,store_root FROM publication_environment').fetchone()
        assert tuple(env) == ('production', namespace, str(root))
        assert db.execute('SELECT kb_id FROM knowledge_bases').fetchone()[0] == 'c'
        assert db.execute('SELECT active_publication_id FROM kb_heads').fetchone()[0] is None
    before = registry.path.read_bytes()
    monkeypatch.setattr(cli, '_service', lambda _: DocumentPersistence(registry, store))
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB', 'wrong')
    monkeypatch.setenv('ARP_INDEX_NAMESPACE', namespace)
    monkeypatch.setenv('ARP_OPENSEARCH_URL', 'http://127.0.0.1:9210')
    monkeypatch.setenv('ARP_OPENSEARCH_CLUSTER_UUID', 'test-cluster')
    with pytest.raises(SystemExit):
        cli._legacy_main(['insert', '--kb', 'wrong', '--file', str(root / 'missing.md'), '--enable-production-indexing'])
    assert 'Target KB must already exist' in capsys.readouterr().err
    with pytest.raises(ValueError, match='already exists'):
        bootstrap_new_registry(kb_id='c', namespace='c' * 32, registry=registry, store=store, enabled=True)
    assert registry.path.read_bytes() == before


def test_bootstrap_rejects_preexisting_unbound_root_and_mismatched_store(tmp_path_factory):
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    root = tmp_path_factory.mktemp('j')
    existing = root / 'existing'
    existing.mkdir()
    marker = existing / 'marker.txt'
    marker.write_bytes(b'unchanged')
    with pytest.raises(ValueError, match='already exists'):
        bootstrap_new_registry(kb_id='c', namespace='a' * 32,
            registry=Registry(existing / 'registry.sqlite3'), store=AssetStore(existing), enabled=True)
    assert marker.read_bytes() == b'unchanged'
    with pytest.raises(ValueError, match='share'):
        bootstrap_new_registry(kb_id='c', namespace='a' * 32,
            registry=Registry(root / 'x' / 'registry.sqlite3'), store=AssetStore(root / 'y'), enabled=True)
    assert not (root / 'x').exists() and not (root / 'y').exists()


def test_explicit_storage_root_full_workflow_and_wrong_root(tmp_path_factory, monkeypatch, capsys):
    import agentic_rag.kb_admin as cli
    import agentic_rag.indexing.generation_http as http_module
    root = tmp_path_factory.mktemp('x')
    one, two = root / 'one', root / 'two'
    namespace = 'f' * 32
    for target in (one, two):
        assert cli._legacy_main(['init', '--kb', 'c', '--storage-root', str(target), '--namespace', namespace,
                         '--enable-production-bootstrap']) == 0
        assert json.loads(capsys.readouterr().out)['status'] == 'initialized'
    source = root / 'one.md'
    source.write_bytes(b'# synthetic isolated test')
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25-m3a-v1',
        backend='opensearch', strategy='bm25', schema_version='1')
    state, transport = fake_state(physical_index_name(definition, 1))
    original_client = http_module.httpx.Client
    def mocked_client(*args, **kwargs):
        kwargs['transport'] = transport
        return original_client(*args, **kwargs)
    monkeypatch.setattr(http_module.httpx, 'Client', mocked_client)
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB', 'c')
    monkeypatch.setenv('ARP_INDEX_NAMESPACE', namespace)
    monkeypatch.setenv('ARP_OPENSEARCH_URL', 'http://127.0.0.1:9210')
    monkeypatch.setenv('ARP_OPENSEARCH_CLUSTER_UUID', 'test-cluster')
    assert cli._legacy_main(['insert', '--kb', 'c', '--storage-root', str(one), '--file', str(source),
                     '--enable-production-indexing']) == 0
    output = capsys.readouterr()
    result = json.loads(output.out)
    token = result['workflow_id']
    assert result['stage'] == 'published' and token in output.err
    args = ['insert', '--kb', 'c', '--from', 'publish', '--workflow', token, '--enable-production-indexing']
    assert cli._legacy_main(args + ['--storage-root', str(one)]) == 0
    assert json.loads(capsys.readouterr().out)['stage'] == 'published'
    with pytest.raises(SystemExit):
        cli._legacy_main(args + ['--storage-root', str(two)])
    assert 'No workflow' in capsys.readouterr().err
    with Registry(two / 'registry.sqlite3').connection() as db:
        assert db.execute('SELECT active_publication_id FROM kb_heads WHERE kb_id=?', ('c',)).fetchone()[0] is None
    monkeypatch.setenv('ARP_INDEX_NAMESPACE', 'e' * 32)
    with pytest.raises(SystemExit):
        cli._legacy_main(args + ['--storage-root', str(one)])
    assert 'namespace mismatch' in capsys.readouterr().err
    monkeypatch.setenv('ARP_INDEX_NAMESPACE', namespace)
    assert cli._legacy_main(['insert', '--kb', 'c', '--storage-root', str(two), '--file', str(source), '--until', 'parse']) == 0
    assert json.loads(capsys.readouterr().out)['documents'][0]['status'] == 'ok'
    with pytest.raises(SystemExit):
        cli._legacy_main(['init', '--kb', 'c', '--storage-root', str(one), '--namespace', namespace,
                  '--enable-production-bootstrap'])


def test_explicit_storage_root_rejects_protected_and_traversal(tmp_path_factory):
    import agentic_rag.kb_admin as cli
    from agentic_rag.registry.db import PROJECT_ROOT
    from agentic_rag.config import ConfigurationError
    for path in (PROJECT_ROOT / 'knowledge_bases', PROJECT_ROOT / 'test_data' / 'kb_c_01',
                 PROJECT_ROOT / 'codex' / 'm3k', PROJECT_ROOT / 'codex' / 'm3_a' / 'o409',
                 PROJECT_ROOT / 'codex' / '..' / 'other'):
        with pytest.raises((ValueError, ConfigurationError)):
            cli._isolated_targets(str(path))
    root = tmp_path_factory.mktemp('y')
    # An existing junction is refused before Registry or AssetStore use.
    import _winapi
    outside = root / 'outside'
    outside.mkdir()
    link = root / 'junction'
    _winapi.CreateJunction(str(outside), str(link))
    with pytest.raises((ValueError, ConfigurationError)):
        cli._isolated_targets(str(link / 'new'))


def test_storage_root_help(capsys):
    import agentic_rag.kb_admin as cli
    with pytest.raises(SystemExit) as exc:
        cli._legacy_main(['--help'])
    assert exc.value.code == 0 and '--storage-root' in capsys.readouterr().out


def test_explicit_storage_root_rejects_overlong_claim_before_init(tmp_path_factory, capsys):
    import agentic_rag.kb_admin as cli
    root = tmp_path_factory.mktemp('z') / ('a' * 90)
    with pytest.raises(SystemExit):
        cli._legacy_main(['init', '--kb', 'kb-e2e-12345678', '--storage-root', str(root),
                  '--namespace', 'f' * 32, '--enable-production-bootstrap'])
    assert 'path length' in capsys.readouterr().err
    assert not root.exists()
