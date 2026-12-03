"""KB stage plans and isolated M1 workflow."""
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.kb_workflow import execute_workflow, plan_workflow, preflight
from agentic_rag.registry import Registry


def test_stage_planning_and_preflight_are_write_free():
    def forbidden(_):
        raise AssertionError('service must not be created')
    assert plan_workflow('insert').stages == ('intake', 'parse', 'index', 'publish')
    assert plan_workflow('update', 'parse', 'parse').stages == ('parse',)
    with pytest.raises(ValueError, match='later'):
        plan_workflow('insert', 'parse', 'intake')
    for plan in (plan_workflow('insert'), plan_workflow('insert', 'index', 'index'),
                 plan_workflow('update', 'publish', 'publish'), plan_workflow('delete', 'parse', 'parse')):
        with pytest.raises(ValueError):
            execute_workflow(plan, kb_id='a', files=['missing'], service_factory=forbidden)


def test_cli_help_and_full_preflight_without_service(tmp_path_factory, monkeypatch, capsys):
    import agentic_rag.kb_admin as cli
    from agentic_rag import pending_cli_workflow, production_default

    def forbidden(*args, **kwargs):
        pytest.fail('retired stages must not open storage, inspect input or dispatch a write')

    monkeypatch.setattr(cli, '_service', forbidden)
    monkeypatch.setattr(Registry, 'connection', forbidden)
    monkeypatch.setattr(pending_cli_workflow, 'plan_inputs', forbidden)
    monkeypatch.setattr(production_default, 'execute', forbidden)
    root = tmp_path_factory.mktemp('w')
    source = root / 'missing.md'
    store = root / 'store'
    args = ['insert', '--kb', 'a', '--file', str(source), '--until', 'publish']

    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code == 2
    assert 'unrecognized arguments: --until publish' in capsys.readouterr().err
    with pytest.raises(SystemExit) as exc:
        cli._legacy_main(args + ['--storage-root', str(store)])
    assert exc.value.code == 2
    assert 'Legacy workflow tokens and staged write flags are not supported' in capsys.readouterr().err
    assert not list(root.iterdir())

    for entry, has_stages in ((cli.main, False), (cli._legacy_main, True)):
        with pytest.raises(SystemExit) as exc:
            entry(['--help'])
        assert exc.value.code == 0
        assert ('--until' in capsys.readouterr().out) is has_stages


def test_two_kb_source_parse_resume_and_updates(tmp_path_factory):
    root = tmp_path_factory.mktemp('t')
    source = root / 's'
    source.mkdir()
    path = source / 'a.md'
    path.write_bytes(b'# first')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    service = DocumentPersistence(registry, store)
    factory = lambda create: service
    dry = execute_workflow(plan_workflow('insert', until='parse', dry_run=True), kb_id='a', files=[str(path)], service_factory=lambda _: pytest.fail('dry-run wrote'))
    assert dry['dry_run']
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM documents').fetchone()[0] == 0
    first = execute_workflow(plan_workflow('insert', until='intake'), kb_id='a', files=[str(path)], service_factory=factory)
    assert first['documents'][0]['status'] == 'ok'
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 0
        heads = [tuple(row) for row in db.execute('SELECT * FROM kb_heads')]
    execute_workflow(plan_workflow('insert', until='parse'), kb_id='b', files=[str(path)], service_factory=factory)
    path.unlink()
    dry_parse = execute_workflow(plan_workflow('insert', 'parse', 'parse', dry_run=True), kb_id='a', files=['*.md'], service_factory=factory)
    assert dry_parse['documents'] == ['a.md']
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM retrieval_units WHERE kb_id=?', ('a',)).fetchone()[0] == 0
    recovery = execute_workflow(plan_workflow('insert', 'parse', 'parse'), kb_id='a', files=['*.md'], service_factory=factory)
    assert recovery['documents'][0]['status'] == 'ok'
    repeated = execute_workflow(plan_workflow('update', 'parse', 'parse'), kb_id='a', files=['a.md'], service_factory=factory)
    assert repeated['documents'][0]['parse']['status'] == 'recovered'
    path.write_bytes(b'# updated')
    updated = execute_workflow(plan_workflow('update', until='parse'), kb_id='a', files=[str(path)], service_factory=factory)
    assert updated['documents'][0]['intake']['status'] == 'updated'
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions WHERE kb_id=?', ('a',)).fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM document_versions WHERE kb_id=?', ('b',)).fetchone()[0] == 1
        assert [tuple(row) for row in db.execute('SELECT * FROM kb_heads WHERE kb_id=?', ('a',))] == [row for row in heads if row[0] == 'a']


def test_partial_parse_failure_leaves_source_and_recovers(tmp_path_factory, monkeypatch):
    import agentic_rag.ingestion.c_admin as admin
    root = tmp_path_factory.mktemp('u')
    source = root / 's'
    source.mkdir()
    (source / 'a.md').write_bytes(b'# alpha')
    (source / 'b.md').write_bytes(b'# beta')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    service = DocumentPersistence(registry, store)
    original = admin.parse_one
    def fail_first(service, *, document, **kwargs):
        if document.source_locator == 'a.md':
            raise ValueError('synthetic parse failure')
        return original(service, document=document, **kwargs)
    monkeypatch.setattr(admin, 'parse_one', fail_first)
    result = execute_workflow(plan_workflow('insert', until='parse'), kb_id='a',
                              files=[str(source / '*.md')], service_factory=lambda _: service)
    assert [row['status'] for row in result['documents']] == ['failed', 'ok']
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 1
    monkeypatch.setattr(admin, 'parse_one', original)
    (source / 'a.md').unlink()
    recovered = execute_workflow(plan_workflow('insert', 'parse', 'parse'), kb_id='a',
                                 files=['a.md'], service_factory=lambda _: service)
    assert recovered['documents'][0]['status'] == 'ok'
