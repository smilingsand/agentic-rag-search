"""Synthetic Delete state-machine tests; mock HTTP and forbidden real sockets."""
import json
import sqlite3
from types import SimpleNamespace
import httpx
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import collect_full_kb, prepare_full_kb_candidate
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow
from agentic_rag.registry import Registry, migrations
from agentic_rag.registry.withdrawals import withdrawn_ids
from test_m3_a_http import fake_state, UUID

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

def active_ids(s):
    service = PublicationService(s.registry, s.store)
    head = service.get_head('c')
    return {e.document.document_id for e in service.get_manifest('c', head.active_publication_id).entries}

def call(s, capsys, *args):
    code = s.cli._legacy_main(list(args))
    output = capsys.readouterr()
    return code, json.loads(output.out), output.err

def delete(s, capsys, name='a.md', *args):
    return call(s, capsys, 'delete', '--kb', 'c', '--doc_name', name, *args)

def test_serial_delete_allows_new_identity_without_resurrection(system, capsys):
    s = system
    old = s.manifest
    _, removed, _ = delete(s, capsys, 'a.md', '--enable-production-indexing')
    old_delete_token = removed['workflow_id']
    assert active_ids(s) == {'b', 'z'}
    with s.registry.connection() as db:
        assert withdrawn_ids(db, 'c') == {'a'}
        assert not withdrawn_ids(db, 'other')
        assert db.execute('SELECT COUNT(*) FROM documents WHERE kb_id=?', ('c',)).fetchone()[0] == 3
    assert s.persistence.read_registered_source(old.entries[0].version.ref) == b'# Synthetic a'
    service = PublicationService(s.registry, s.store)
    assert service.get_manifest('c', 'initial') == old
    assert len(collect_full_kb(service, 'other')) == 1
    for action, name in (('insert', 'n'), ('update', 'b')):
        source = s.root / (name + '.md')
        source.write_bytes(b'# New synthetic content')
        code, result, _ = call(s, capsys, action, '--kb', 'c', '--file', str(source), '--enable-production-indexing')
        assert code == 0 and result['summary']['outcome'] == 'success'
        assert 'a' not in active_ids(s)
    source = s.root / 'a.md'
    source.write_bytes(b'# Same withdrawn name')
    code, result, _ = call(s, capsys, 'update', '--kb', 'c', '--file', str(source), '--until', 'parse')
    assert code == 1 and 'use insert' in result['documents'][0]['error']
    assert 'restore' not in result['documents'][0]['error'].lower()
    with pytest.raises(SystemExit) as exc:
        delete(s, capsys, 'a.md', '--until', 'parse')
    assert exc.value.code == 2
    capsys.readouterr()
    assert call(s, capsys, 'insert', '--kb', 'c', '--file', str(source), '--enable-production-indexing')[0] == 0
    with s.registry.transaction() as repo:
        current = next(d for d in repo.list_effective_documents('c') if d.source_locator == 'a.md')
        assert current.document_id != 'a'
        versions = repo._db.execute('SELECT version_id,previous_version_id FROM document_versions WHERE kb_id=? AND document_id=?',
                                   ('c', current.document_id)).fetchall()
        assert len(versions) == 1 and versions[0]['previous_version_id'] is None
    assert current.document_id in active_ids(s) and 'a' not in active_ids(s)
    before = service.get_head('c')
    _, replay, _ = call(s, capsys, 'delete', '--kb', 'c', '--from', 'publish', '--workflow', old_delete_token,
                        '--enable-production-indexing')
    assert replay['result'] == removed['result']
    assert service.get_head('c') == before and current.document_id in active_ids(s)
    source.write_bytes(b'# Updated new identity')
    assert call(s, capsys, 'update', '--kb', 'c', '--file', str(source), '--enable-production-indexing')[0] == 0
    with s.registry.transaction() as repo:
        assert next(d for d in repo.list_effective_documents('c') if d.source_locator == 'a.md') == current
        assert repo._db.execute('SELECT count(*) FROM document_versions WHERE kb_id=? AND document_id=?',
                               ('c', current.document_id)).fetchone()[0] == 2
    assert delete(s, capsys, 'a.md', '--enable-production-indexing')[0] == 0
    with pytest.raises(SystemExit):
        delete(s, capsys, 'a.md', '--until', 'parse')
    capsys.readouterr()
    assert current.document_id not in active_ids(s)
    assert delete(s, capsys, 'b.md', '--enable-production-indexing')[0] == 0
    assert 'a' not in active_ids(s) and len(active_ids(s)) == 2
    from agentic_rag.kb_lifecycle import list_kbs
    row = list_kbs(s.registry, s.store, 'c')['knowledge_bases'][0]
    assert row['documents'] == 2 and row['registered_documents'] == 5


def test_parse_resume_and_dry_run(system, capsys):
    s = system
    before = {p.relative_to(s.store.root): p.read_bytes() for p in s.store.root.rglob('*') if p.is_file()}
    code, result, err = delete(s, capsys, 'a.md', '--until', 'parse', '--dry-run')
    assert code == 0 and result['summary']['outcome'] == 'dry_run' and not err
    assert before == {p.relative_to(s.store.root): p.read_bytes() for p in s.store.root.rglob('*') if p.is_file()}
    code, result, err = delete(s, capsys, 'a.md', '--until', 'parse')
    assert code == 0 and result['stage'] == 'parsed'
    assert result['summary']['requested_stages'] == ['parse']
    assert json.loads(err)['workflow_id'] == result['workflow_id']
    token = result['workflow_id']
    with s.registry.connection() as db:
        for sql in ('UPDATE candidate_deletions SET document_id=document_id', 'DELETE FROM candidate_deletions'):
            with pytest.raises(sqlite3.IntegrityError):
                db.execute(sql)
    assert active_ids(s) == {'a', 'b', 'z'}
    for stage, expected in (('index', 'ready'), ('publish', 'published')):
        args = ('delete', '--kb', 'c', '--from', stage, '--until', stage,
                '--workflow', token, '--enable-production-indexing')
        code, result, _ = call(s, capsys, *args, '--dry-run')
        assert code == 0 and result['summary']['achieved_stage'] is None
        code, result, _ = call(s, capsys, *args)
        assert code == 0 and result['stage'] == expected
        if stage == 'index':
            assert active_ids(s) == {'a', 'b', 'z'}
    assert active_ids(s) == {'b', 'z'}

def test_validation_and_last_document(system, capsys):
    s = system
    for name in ('*.md', '?.md', '[a].md', '../a.md', 'A.md', 'missing.md'):
        with pytest.raises(SystemExit) as exc:
            delete(s, capsys, name, '--until', 'parse')
        assert exc.value.code == 2
        assert not capsys.readouterr().out
    assert delete(s, capsys, 'a.md', '--enable-production-indexing')[0] == 0
    assert delete(s, capsys, 'b.md', '--enable-production-indexing')[0] == 0
    with pytest.raises(SystemExit) as exc:
        delete(s, capsys, 'z.md', '--until', 'parse')
    assert exc.value.code == 2 and 'last published' in capsys.readouterr().err
    assert active_ids(s) == {'z'}
    with s.registry.transaction() as repo:
        repo.create_document(Document(kb_id='c', document_id='unpublished', source_locator='u.md'))
    with pytest.raises(SystemExit):
        delete(s, capsys, 'u.md', '--until', 'parse')
    assert 'not in the active Publication' in capsys.readouterr().err
    with s.registry.transaction() as repo:
        repo.create_document(Document(kb_id='c', document_id='ambiguous', source_locator='nested/z.md'))
    with pytest.raises(SystemExit):
        delete(s, capsys, 'z.md', '--until', 'parse')
    assert 'ambiguous' in capsys.readouterr().err

def test_index_uncertain_preserves_head(system, capsys):
    s = system
    _, result, _ = delete(s, capsys, 'a.md', '--until', 'parse')
    token = result['workflow_id']
    workflow = ProductionWorkflow(PublicationService(s.registry, s.store))
    parsed = workflow.get_parsed(kb_id='c', workflow_id=token)
    manifest = workflow.service.get_manifest('c', parsed['publication_id'])
    state, transport = fake_state(manifest.generation.physical_index_name)
    state['partial'] = True
    s.states[manifest.generation.physical_index_name] = state, transport
    args = ('delete', '--kb', 'c', '--from', 'index', '--workflow', token, '--enable-production-indexing')
    for _ in range(2):
        with pytest.raises(SystemExit) as exc:
            call(s, capsys, *args)
        assert exc.value.code == 2
        capsys.readouterr()
        assert active_ids(s) == {'a', 'b', 'z'}
    assert workflow.get(kb_id='c', workflow_id=token)['stage'] == 'uncertain'
    with s.registry.connection() as db:
        assert not withdrawn_ids(db, 'c')

def test_publish_failure_and_cas_conflict(system, capsys, monkeypatch):
    s = system
    _, result, _ = delete(s, capsys, 'a.md', '--until', 'index', '--enable-production-indexing')
    token = result['workflow_id']
    workflow = ProductionWorkflow(PublicationService(s.registry, s.store))
    row = workflow.get(kb_id='c', workflow_id=token)
    s.states[row['physical_index_name']][0]['blocked'] = False
    args = ('delete', '--kb', 'c', '--from', 'publish', '--workflow', token, '--enable-production-indexing')
    with pytest.raises(SystemExit):
        call(s, capsys, *args)
    capsys.readouterr()
    assert active_ids(s) == {'a', 'b', 'z'}
    s.states[row['physical_index_name']][0]['blocked'] = True
    original = PublicationService.activate
    def interrupted(self, request, **kwargs):
        def fault(stage):
            if stage == 'after_head':
                raise RuntimeError('Synthetic crash inside CAS transaction')
        return original(self, request, **dict(kwargs, _fault=fault))
    with monkeypatch.context() as patch:
        patch.setattr(PublicationService, 'activate', interrupted)
        with pytest.raises(SystemExit):
            call(s, capsys, *args)
        capsys.readouterr()
    assert active_ids(s) == {'a', 'b', 'z'}
    with s.registry.connection() as db:
        assert not withdrawn_ids(db, 'c')
    # Advance HEAD with the same members to exercise an actual CAS conflict.
    service = PublicationService(s.registry, s.store)
    definition = s.manifest.definition
    generation = IndexGeneration(kb_id='c', generation_id='advance', index_definition_id=definition.index_definition_id,
        schema_version=definition.schema_version, generation_number=3, physical_index_name=physical_index_name(definition, 3))
    prepare_full_kb_candidate(service, definition=definition, generation=generation,
                             publication_id='advance', expected_head=service.get_head('c'))
    advance = ProductionWorkflow(service)
    advance_token = advance.create(kb_id='c', publication_id='advance', action='insert', cluster_uuid='test-cluster')
    advance.build_index(kb_id='c', workflow_id=advance_token, url='http://127.0.0.1:9210', write_authorized=True)
    advance.publish(kb_id='c', workflow_id=advance_token, url='http://127.0.0.1:9210')
    head = PublicationService(s.registry, s.store).get_head('c')
    with pytest.raises(SystemExit):
        call(s, capsys, *args)
    capsys.readouterr()
    assert PublicationService(s.registry, s.store).get_head('c') == head
    with s.registry.connection() as db:
        assert not withdrawn_ids(db, 'c')
        assert db.execute("SELECT result_status FROM activation_operations WHERE operation_id=?",
                          (row['operation_id'],)).fetchone()[0] == 'conflict'

def test_preflight_no_write(system, capsys, monkeypatch):
    s = system
    requests = sum(len(state['requests']) for state, _ in s.states.values())
    assert delete(s, capsys, 'a.md', '--dry-run', '--enable-production-indexing')[0] == 0
    assert sum(len(state['requests']) for state, _ in s.states.values()) == requests
    monkeypatch.delenv('ARP_INDEX_ALLOWED_KB')
    with pytest.raises(SystemExit) as exc:
        delete(s, capsys, 'a.md', '--enable-production-indexing')
    assert exc.value.code == 2
    capsys.readouterr()
    assert PublicationService(s.registry, s.store).get_head('c') == s.head
    with s.registry.connection() as db:
        assert db.execute('SELECT COUNT(*) FROM candidate_deletions').fetchone()[0] == 0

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

def test_old_session_pin_and_new_search_read_isolation(system, capsys):
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions.service import SessionService
    from agentic_rag.repository.errors import RepositoryError
    s = system
    def open_app():
        service = PublicationService(s.registry, s.store)
        manifest = service.get_manifest('c', service.get_head('c').active_publication_id)
        sessions = SessionService.for_verified_publication(s.registry, s.store, kb_id='c',
            publication_id=manifest.publication_id, generation_id=manifest.generation.generation_id,
            namespace='a' * 32, url='http://127.0.0.1:9210', cluster_uuid='test-cluster',
            index_uuid=UUID, manifest_sha256=manifest.sha256)
        return QueryApplication.open(sessions, kb_id='c', ttl_seconds=3600)
    old = open_app()
    old_ref = old.repository.get_document('a').document_reference
    assert delete(s, capsys, 'a.md', '--enable-production-indexing')[0] == 0
    new = open_app()
    try:
        assert old.status().publication_id == 'initial'
        assert old.repository.get_markdown('a').document_reference == old_ref
        assert {d.document_reference.document_id for d in new.repository.list_documents()} == {'b', 'z'}
        with pytest.raises(RepositoryError):
            new.repository.get_markdown('a')
        with pytest.raises(RepositoryError):
            new.validate_reference(old_ref)
        result = new.execute({'action': 'search', 'query': 'Synthetic', 'top_k': 5})
        assert {hit.document_id for hit in result.results} == {'b', 'z'}
        assert all(hit.document_reference.published.publication_id != old_ref.published.publication_id for hit in result.results)
        source = s.root / 'a.md'
        source.write_bytes(b'# New incarnation after business delete')
        assert call(s, capsys, 'insert', '--kb', 'c', '--file', str(source), '--enable-production-indexing')[0] == 0
        replacement = open_app()
        try:
            assert old.repository.get_markdown('a').document_reference == old_ref
            assert {d.document_reference.document_id for d in new.repository.list_documents()} == {'b', 'z'}
            assert len(replacement.repository.list_documents()) == 3
            with pytest.raises(RepositoryError):
                replacement.validate_reference(old_ref)
            assert 'a' not in {d.document_reference.document_id for d in replacement.repository.list_documents()}
        finally:
            replacement.close()
    finally:
        old.close()
        new.close()

@pytest.mark.parametrize('action', ['insert', 'update'])
def test_old_candidate_cannot_target_reinserted_name(system, capsys, action):
    s = system
    service = PublicationService(s.registry, s.store)
    definition = s.manifest.definition
    generation = IndexGeneration(kb_id='c', generation_id='old-insert', index_definition_id=definition.index_definition_id,
        schema_version='1', generation_number=2, physical_index_name=physical_index_name(definition, 2))
    manifest = prepare_full_kb_candidate(service, definition=definition, generation=generation,
        publication_id='old-insert', expected_head=service.get_head('c'))
    token = ProductionWorkflow(service).create_parsed(kb_id='c', publication_id=manifest.publication_id, action=action)
    assert delete(s, capsys, 'a.md', '--enable-production-indexing')[0] == 0
    source = s.root / 'a.md'
    source.write_bytes(b'# New pending identity after delete')
    assert call(s, capsys, 'insert', '--kb', 'c', '--file', str(source), '--until', 'parse')[0] == 0
    requests = sum(len(state['requests']) for state, _ in s.states.values())
    with pytest.raises(SystemExit) as exc:
        call(s, capsys, action, '--kb', 'c', '--from', 'index', '--workflow', token, '--enable-production-indexing')
    assert exc.value.code == 2
    capsys.readouterr()
    assert sum(len(state['requests']) for state, _ in s.states.values()) == requests
    assert active_ids(s) == {'b', 'z'}
