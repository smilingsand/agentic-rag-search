"""B1 directory selection and the existing isolated Pending CLI."""
import json

import pytest

from tests.support.legacy_kb_admin import main
from agentic_rag.pending_cli_workflow import plan_source_root, scan_source_root, match_relative_glob
from agentic_rag.registry.pending import current_snapshot
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf
from test_r2a6_subprocess_cli import offline_cli
from test_default_production_cli import default_cli


def test_flat_directory_insert_update(wf, tmp_path, capsys):
    root = tmp_path / 'inputs'
    root.mkdir()
    a, b = root / 'a.md', root / 'b.md'
    a.write_text('# Old', encoding='utf-8')
    b.write_text('# Other', encoding='utf-8')
    (root / 'ignore.txt').write_text('ignore', encoding='utf-8')
    args = ['--kb', 'c', '--source-root', str(root), '--file_type', '*.md']
    assert main(['insert', *args], pending_workflow_factory=lambda _: wf) == 0
    outcome = json.loads(capsys.readouterr().out)
    assert outcome['status'] == 'activated'
    assert outcome['intake'] == {'files_scanned': 3, 'selected': 2, 'ignored_unsupported': 1, 'ignored_by_filter': 0}
    assert outcome['summary']['outcome'] == 'success' and outcome['summary']['message']
    assert {r['source_locator'] for r in current_snapshot(wf.pub, 'c').documents} == {'a.md', 'b.md'}
    a.write_text('# New', encoding='utf-8')
    assert main(['update', '--no-recursive', *args], pending_workflow_factory=lambda _: wf) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    assert wf.pub.get_head('c').revision == 2


def test_nested_insert_published_with_independent_evidence(wf, platform, tmp_path, capsys):
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService

    root = tmp_path / 'inputs'
    (root / 'pages' / 'hr').mkdir(parents=True)
    (root / 'pages' / 'legal').mkdir(parents=True)
    (root / 'pages' / 'hr' / 'policy.md').write_text('# Human resources\nleave policy', encoding='utf-8')
    (root / 'pages' / 'legal' / 'policy.md').write_text('# Legal\ncontract policy', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--recursive', '--source-root', str(root)],
                pending_workflow_factory=lambda _: wf) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'activated' and result['stage'] == 'published'
    snapshot = current_snapshot(wf.pub, 'c')
    docs = {row['source_locator']: row['document_id'] for row in snapshot.documents}
    assert set(docs) == {'pages/hr/policy.md', 'pages/legal/policy.md'}
    assert len(set(docs.values())) == 2
    assert snapshot.head.revision == 1 and snapshot.head.active_publication_id == result['publication_id']
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, wf.backend)
    app = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    for locator, expected in [('pages/hr/policy.md', 'leave policy'), ('pages/legal/policy.md', 'contract policy')]:
        read = app.read_tool.read(docs[locator])
        assert expected in read.text
        assert read.evidence.document_reference.source_path == locator
    app.close()



@pytest.mark.parametrize('options', [
    ['--file_type', '*.md'], ['--recursive'], ['--no-recursive'],
    ['--source-root', 'ROOT', '--file', 'x.md'],
    ['--source-root', 'ROOT', '--file_type', '../*.md'],
    ['--source-root', 'ROOT', '--file_type', '*.exe'],
])
def test_invalid_options_fail_before_workflow(wf, tmp_path, options):
    root = tmp_path / 'inputs'
    root.mkdir()
    (root / 'x.md').write_text('# a', encoding='utf-8')
    before = wf.pub.get_head('c')
    with pytest.raises(SystemExit) as error:
        main(['insert', '--kb', 'c', *[str(root) if a == 'ROOT' else a for a in options]], pending_workflow_factory=lambda _: wf)
    assert error.value.code == 2
    assert wf.pub.get_head('c') == before


def test_empty_and_case_collisions(tmp_path):
    with pytest.raises(ValueError, match='empty'):
        plan_source_root(tmp_path)
    (tmp_path / 'x.md').write_text('x', encoding='utf-8')
    (tmp_path / 'X.md').write_text('x', encoding='utf-8')
    if len(list(tmp_path.iterdir())) < 2:
        pytest.skip('Filesystem is case-insensitive')
    with pytest.raises(ValueError, match='ambiguous'):
        plan_source_root(tmp_path)


def test_recursive_directory_link_fails_closed(tmp_path):
    root = tmp_path / 'inputs'
    root.mkdir()
    (root / 'ok.md').write_text('# ok', encoding='utf-8')
    target = tmp_path / 'outside'
    target.mkdir()
    try:
        (root / 'link').symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip('Directory symlink creation unavailable')
    with pytest.raises(ValueError, match='links or junctions'):
        plan_source_root(root, recursive=True)


def test_unicode_normalized_name_collision(tmp_path):
    (tmp_path / "\u00e9.md").write_text('one', encoding='utf-8')
    (tmp_path / "e\u0301.md").write_text('two', encoding='utf-8')
    if len(list(tmp_path.iterdir())) < 2:
        pytest.skip('Filesystem normalizes Unicode names')
    with pytest.raises(ValueError, match='ambiguous'):
        plan_source_root(tmp_path)


def test_scan_nested_same_basename_and_shallow_mode(tmp_path):
    root = tmp_path / 'input'
    (root / 'a').mkdir(parents=True)
    (root / 'b').mkdir()
    (root / 'a' / 'policy.pdf').write_bytes(b'a')
    (root / 'b' / 'policy.pdf').write_bytes(b'b')
    (root / 'root.pdf').write_bytes(b'root')
    assert [locator for _, locator in scan_source_root(root, ['*.pdf'], recursive=True)] == [
        'a/policy.pdf', 'b/policy.pdf', 'root.pdf']
    assert [locator for _, locator in scan_source_root(root, ['*.pdf'])] == ['root.pdf']


def test_scan_nested_nfc_collision(tmp_path):
    root = tmp_path / 'input'
    root.mkdir()
    (root / "\u00e9").mkdir()
    (root / "e\u0301").mkdir(exist_ok=True)
    if len(list(root.iterdir())) < 2:
        pytest.skip('Filesystem normalizes Unicode names')
    (root / "\u00e9" / 'a.md').write_bytes(b'1')
    (root / "e\u0301" / 'a.md').write_bytes(b'2')
    with pytest.raises(ValueError, match='ambiguous'):
        scan_source_root(root, recursive=True)


def test_scan_rejects_parent_traversal(tmp_path):
    with pytest.raises(ValueError, match='parent traversal'):
        scan_source_root(tmp_path / '..')


@pytest.mark.parametrize(('locator', 'pattern', 'expected'), [
    ('a.pdf', '*.pdf', True), ('a/b.pdf', '*.pdf', False),
    ('a.pdf', '**/*.pdf', True), ('a/b.pdf', '**/*.pdf', True),
    ('a/b/c.pdf', '**/*.pdf', True), ('a/b/c.pdf', 'a/*.pdf', False),
    ('a/b.pdf', 'a/*.pdf', True), ('a/b.PDF', '**/*.pdf', False),
])
def test_relative_glob_components(locator, pattern, expected):
    assert match_relative_glob(locator, pattern) is expected


@pytest.mark.parametrize('pattern', ['../*.pdf', '/x', 'a\\b', 'a/**x'])
def test_relative_glob_rejects_unsafe_patterns(pattern):
    with pytest.raises(ValueError):
        match_relative_glob('a.pdf', pattern)


def test_nested_offline_subprocess_publication(offline_cli):
    parent, _, run = offline_cli
    run('init', '--kb', 'nested')
    run('new', '--kb', 'nested')
    root = parent / 'site'
    (root / 'hr').mkdir(parents=True)
    (root / 'legal').mkdir()
    hr_path = root / 'hr' / 'policy.md'
    hr_path.write_text('# HR\nleave marker', encoding='utf-8')
    (root / 'legal' / 'policy.md').write_text('# Legal\ncontract marker', encoding='utf-8')
    (root / 'root.md').write_text('# Root\nroot marker', encoding='utf-8')
    result = run('insert', '--kb', 'nested', '--source-root', str(root), '--recursive')
    assert result['status'] == 'activated'
    hr = run('query', '--kb', 'nested', '--text', 'leave marker')
    legal = run('query', '--kb', 'nested', '--text', 'contract marker')
    hr_ref = hr['results'][0]['document_reference']
    legal_ref = legal['results'][0]['document_reference']
    assert hr_ref['source_path'] == 'hr/policy.md'
    assert legal_ref['source_path'] == 'legal/policy.md'
    assert hr_ref['document_id'] != legal_ref['document_id']
    assert hr['publication_id'] == legal['publication_id'] == result['publication_id']
    hr_path.write_text('# HR\nupdated leave marker', encoding='utf-8')
    update = run('update', '--kb', 'nested', '--source-root', str(root), '--recursive')
    assert update['status'] == 'activated' and update['result']['head']['revision'] == 2
    new_hr = run('query', '--kb', 'nested', '--text', 'updated leave marker')
    assert new_hr['results'][0]['document_reference']['document_id'] == hr_ref['document_id']
    assert run('query', '--kb', 'nested', '--text', 'contract marker')['results'][0]['document_reference']['document_id'] == legal_ref['document_id']
    preview = run('delete', '--kb', 'nested', '--doc_name', '*.md', '--dry-run')
    assert preview['documents'] == ['root.md'] and preview['summary']['outcome'] == 'dry_run'
    assert preview['summary']['message']
    assert run('delete', '--kb', 'nested', '--doc_name', 'hr/**/*.md', '--dry-run')['documents'] == ['hr/policy.md']
    assert run('delete', '--kb', 'nested', '--doc_name', '**/policy.md', '--dry-run')['documents'] == ['hr/policy.md', 'legal/policy.md']
    assert 'last effective document' in run('delete', '--kb', 'nested', '--doc_name', '**/*.md', '--dry-run', expected=2)
    root.rename(parent / 'moved-site')
    deleted = run('delete', '--kb', 'nested', '--doc_name', 'hr/policy.md')
    assert deleted['status'] == 'activated' and deleted['result']['head']['revision'] == 3
    assert deleted['summary']['outcome'] == 'success' and deleted['summary']['message']
    assert not run('query', '--kb', 'nested', '--text', 'updated leave marker')['results']
    assert len(run('query', '--kb', 'nested', '--text', 'contract marker')['results']) == 1



def test_nested_capture_rejects_replaced_root(wf, tmp_path):
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.migrations import RegistrySchemaError

    root = tmp_path / 'inputs'
    (root / 'dir').mkdir(parents=True)
    path = root / 'dir' / 'a.md'
    path.write_bytes(b'# original')
    before = wf.pub.get_head('c')
    cs = wf.prep.pending.register('c', expected_head=before, source_root=root, changes=[
        {'action': 'insert', 'name': 'dir/a.md', 'source_sha256': digest(path.read_bytes()),
         'processing_profile': 'markdown'}])
    wf.prep.enable('c', cs)
    ticket = wf.prep.work_item('c', cs, 'dir/a.md')
    root.rename(tmp_path / 'old-inputs')
    (root / 'dir').mkdir(parents=True)
    (root / 'dir' / 'a.md').write_bytes(b'# original')
    with pytest.raises(RegistrySchemaError, match='identity changed'):
        wf.prep.capture_source(ticket, root / 'dir' / 'a.md')
    assert wf.pub.get_head('c') == before


def test_mismatched_planned_locator_does_not_register(wf, tmp_path):
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    root = tmp_path / 'inputs'
    (root / 'a').mkdir(parents=True)
    path = root / 'a' / 'a.md'
    path.write_bytes(b'# original')
    before = wf.pub.get_head('c')
    with pytest.raises(ValueError, match='planned relative locator'):
        execute_batch(wf, kb_id='c', action='insert', source_root=root,
                      selection=[DirectoryInput(path, 'b/a.md')])
    assert wf.pub.get_head('c') == before
    with wf.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_source_roots'").fetchone()


@pytest.mark.parametrize('name', ['../a.md', '/a.md', 'a/../b.md', 'a//b.md', 'a\\b.md', 'a/CON.md'])
def test_nested_pending_rejects_unsafe_locators(name):
    from agentic_rag.registry.pending import _validate_change
    from agentic_rag.registry import RegistryConflict
    with pytest.raises(RegistryConflict):
        _validate_change({'action': 'insert', 'name': name, 'source_sha256': 'a'*64,
                          'processing_profile': 'markdown'}, 'c', allow_nested=True)


def test_drop_is_blocked_before_gate_on_root_schema_drift(wf, tmp_path, capsys):
    from agentic_rag.registry.offline_drop_gate import close
    from agentic_rag.registry.migrations import RegistrySchemaError
    root = tmp_path / 'inputs'
    (root / 'dir').mkdir(parents=True)
    (root / 'dir' / 'a.md').write_text('# one', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--recursive'],
                pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    with wf.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DROP TRIGGER b1_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            close(db, 'c')
        assert not db.execute("SELECT 1 FROM offline_drop_gates WHERE kb_id='c'").fetchone()
        db.rollback()


def test_nested_update_rejects_different_root(wf, tmp_path, capsys):
    root = tmp_path / 'one'
    other = tmp_path / 'two'
    for directory in (root, other):
        (directory / 'hr').mkdir(parents=True)
        (directory / 'hr' / 'policy.md').write_text('# one', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--recursive'],
                pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    before = wf.pub.get_head('c')
    with pytest.raises(SystemExit) as error:
        main(['update', '--kb', 'c', '--source-root', str(other), '--recursive'],
             pending_workflow_factory=lambda _: wf)
    assert error.value.code == 2
    assert 'relocation' in capsys.readouterr().err
    assert wf.pub.get_head('c') == before


def test_production_nested_directory_reaches_controlled_dispatch(tmp_path, monkeypatch, capsys):
    from agentic_rag import production_default
    root = tmp_path / 'source'
    (root / 'dir').mkdir(parents=True)
    (root / 'dir' / 'a.md').write_text('# a', encoding='utf-8')
    seen = []
    def fake(args):
        seen.extend(item.locator for item in args.directory_selection)
        return {'status': 'activated', 'stage': 'published'}
    monkeypatch.setattr(production_default, 'execute', fake)
    assert main(['insert', '--kb', 'synthetic', '--source-root', str(root), '--recursive']) == 0
    assert seen == ['dir/a.md']
    assert json.loads(capsys.readouterr().out)['summary']['outcome'] == 'success'


def test_root_binding_rejects_unknown_historical_nested_ownership(wf, platform, tmp_path, capsys):
    from agentic_rag.domain.contracts import Document
    from agentic_rag.indexing.generation_documents import index_spec, materialize
    from agentic_rag.ingestion.c_pipeline import register_c_document
    from test_m2_a_publication import index, request, select
    old = Document(kb_id='c', document_id='legacy', source_locator='old/a.md', source_base='old/')
    entry = register_c_document(platform, document=old, version_id='v1', revision_id='r1',
                                source=b'# historical', extension='md').registered
    _, generation = index(wf.pub)
    wf.pub.prepare(kb_id='c', publication_id='legacy', generation_id=generation.generation_id,
                   expected_head=wf.pub.get_head('c'), selections=[select(entry)])
    manifest = wf.pub.get_manifest('c', 'legacy')
    with platform.registry.connection() as db:
        namespace = db.execute('SELECT namespace FROM publication_environment').fetchone()[0]
    target = wf.backend.target(manifest, namespace)
    uuid = wf.backend.io.create(target, index_spec(manifest.definition.schema_version))
    wf.backend.io.write(target, uuid, materialize(wf.pub, kb_id='c', publication_id='legacy', generation_id=generation.generation_id))
    wf.backend.io.seal(target, uuid)
    wf.pub.validate('c', 'legacy')
    wf.pub.activate(request(manifest, 'legacy-operation'))
    head = wf.pub.get_head('c')
    root = tmp_path / 'root'
    (root / 'new').mkdir(parents=True)
    (root / 'new' / 'a.md').write_text('# new', encoding='utf-8')
    with pytest.raises(SystemExit) as error:
        main(['insert', '--kb', 'c', '--source-root', str(root), '--recursive'], pending_workflow_factory=lambda _: wf)
    assert error.value.code == 2 and 'ownership is unknown' in capsys.readouterr().err
    assert wf.pub.get_head('c') == head
    with platform.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_source_roots'").fetchone()


def test_offline_html_and_markdown_publish_with_local_text_only(wf, platform, tmp_path, capsys):
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    root = tmp_path / 'source'
    (root / 'site').mkdir(parents=True)
    html = root / 'site' / 'guide.html'
    html.write_text('<html><head><title>hidden title</title></head><body><h1>Guide</h1>'
                    '<p>Leave &amp; benefits</p><script>do not index</script>'
                    '<a href="other.html">Read more</a></body></html>', encoding='utf-8')
    (root / 'site' / 'other.md').write_text('# Other\nEligible staff', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--recursive'],
                pending_workflow_factory=lambda _: wf) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'activated' and result['stage'] == 'published'
    snapshot = current_snapshot(wf.pub, 'c')
    docs = {row['source_locator']: row['document_id'] for row in snapshot.documents}
    assert set(docs) == {'site/guide.html', 'site/other.md'}
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, wf.backend)
    app = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    try:
        read = app.read_tool.read(docs['site/guide.html'])
        assert 'Leave & benefits' in read.text and 'Read more' in read.text
        assert 'hidden title' not in read.text and 'do not index' not in read.text
        assert read.evidence.document_reference.source_path == 'site/guide.html'
    finally:
        app.close()


def test_html_parser_rejects_non_utf8_and_empty_visible_content():
    import hashlib
    from agentic_rag.ingestion.parsers import LocalTextParser, SourceSnapshot
    from agentic_rag.ingestion.c_text import TextExtractionError
    for raw in (b'\xff', b'<script>nothing visible</script>'):
        with pytest.raises(TextExtractionError):
            LocalTextParser('html-text').parse(SourceSnapshot(raw, hashlib.sha256(raw).hexdigest(), 'html'))


def test_html_directory_preview_reports_selection_without_binding(wf, tmp_path, capsys):
    root = tmp_path / 'source'
    root.mkdir()
    (root / 'a.html').write_text('<p>Hello</p>', encoding='utf-8')
    (root / 'a.md').write_text('# md', encoding='utf-8')
    (root / 'a.txt').write_text('ignored', encoding='utf-8')
    head = wf.pub.get_head('c')
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--file-type', '*.html', '--dry-run'],
                pending_workflow_factory=lambda _: wf) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['items'] == ['a.html'] and result['summary']['outcome'] == 'dry_run'
    assert result['intake'] == {'files_scanned': 3, 'selected': 1, 'ignored_unsupported': 1, 'ignored_by_filter': 1}
    assert wf.pub.get_head('c') == head
    with wf.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_source_roots'").fetchone()


def test_offline_html_directory_subprocess(offline_cli):
    parent, _, run = offline_cli
    run('init', '--kb', 'html')
    run('new', '--kb', 'html')
    root = parent / 'site'
    root.mkdir()
    (root / 'guide.html').write_text('<h1>Guide</h1><p>reliable answer</p>', encoding='utf-8')
    (root / 'ignored.txt').write_text('ignored', encoding='utf-8')
    result = run('insert', '--kb', 'html', '--source-root', str(root), '--file_type', '*.html')
    assert result['status'] == 'activated' and result['intake']['ignored_unsupported'] == 1
    assert result['summary']['outcome'] == 'success' and result['summary']['message']
    found = run('query', '--kb', 'html', '--text', 'reliable answer')
    assert found['results'][0]['document_reference']['source_path'] == 'guide.html'


def test_invalid_html_batch_does_not_publish(wf, tmp_path, capsys):
    root = tmp_path / 'site'
    root.mkdir()
    (root / 'good.md').write_text('# safe', encoding='utf-8')
    (root / 'bad.html').write_bytes(b'\xff')
    before = wf.pub.get_head('c')
    assert main(['insert', '--kb', 'c', '--source-root', str(root)],
                pending_workflow_factory=lambda _: wf) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'failed' and result['stage'] == 'preparation'
    assert result['summary']['outcome'] == 'failed'
    assert wf.pub.get_head('c') == before


def test_offline_file_mode_html_keeps_flat_identity(wf, platform, tmp_path, capsys):
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    file = tmp_path / 'single.html'
    file.write_text('<h1>Notice</h1><p>file mode text</p>', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--file', str(file)], pending_workflow_factory=lambda _: wf) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'activated' and result['summary']['message']
    snapshot = current_snapshot(wf.pub, 'c')
    assert len(snapshot.documents) == 1 and snapshot.documents[0]['source_locator'] == 'single.html'
    with platform.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_source_roots'").fetchone()
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, wf.backend)
    app = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    try:
        assert 'file mode text' in app.read_tool.read(snapshot.documents[0]['document_id']).text
    finally:
        app.close()


@pytest.mark.xfail(strict=True, raises=AssertionError, reason='Production Drop of a B Root KB remains unsupported')
def test_production_nested_default_subprocess(default_cli):
    from agentic_rag.kb_storage import _production_targets
    from agentic_rag.publication.service import PublicationService
    parent, root, state, run = default_cli
    script = parent / 'sitecustomize.py'
    source_code = script.read_text(encoding='utf-8')
    source_code = source_code.replace("    if data is None:return httpx.Response(404,json={})", "    if data is None:return httpx.Response(404,json={})\n    if not suffix and method=='DELETE':\n        del state['indices'][name];save();return httpx.Response(200,json={'acknowledged':True})")
    script.write_text(source_code, encoding='utf-8')
    run('new', '--kb', 'nested')
    run('new', '--kb', 'other')
    other = parent / 'other.md'
    other.write_text('# independent knowledge', encoding='utf-8')
    run('insert', '--kb', 'other', '--file', str(other))
    source = parent / 'site'
    (source / 'hr').mkdir(parents=True)
    (source / 'legal').mkdir()
    a = source / 'hr' / 'policy.md'
    a.write_text('# HR\nleave marker', encoding='utf-8')
    (source / 'legal' / 'policy.md').write_text('# Legal\ncontract marker', encoding='utf-8')
    (source / 'root.html').write_text('<p>root marker</p>', encoding='utf-8')
    inserted = run('insert', '--kb', 'nested', '--source-root', str(source), '--recursive')
    assert inserted['status'] == 'activated' and inserted['result']['head']['revision'] == 1
    registry, store = _production_targets(str(root))
    publications = PublicationService(registry, store)
    ids = {row['source_locator']: row['document_id'] for row in current_snapshot(publications, 'nested').documents}
    assert ids['hr/policy.md'] != ids['legal/policy.md']
    with registry.connection() as db:
        from agentic_rag.registry.source_roots import PRODUCTION_CHECKSUM
        from agentic_rag.registry import migrations
        assert tuple(db.execute('SELECT revision,checksum FROM b1_root_schema').fetchone()) == (2, PRODUCTION_CHECKSUM)
        migrations.check_current(db)
        before_triggers = [tuple(row) for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' ORDER BY name")]
    hr = run('query', '--kb', 'nested', '--text', 'leave marker')
    legal = run('query', '--kb', 'nested', '--text', 'contract marker')
    # Default production search is pinned to the verified published generation.
    assert hr['search']['total'] == 1 and legal['search']['total'] == 1
    a.write_text('# HR\nnew leave marker', encoding='utf-8')
    updated = run('update', '--kb', 'nested', '--source-root', str(source), '--recursive')
    assert updated['status'] == 'activated' and updated['result']['head']['revision'] == 2
    assert {row['source_locator']: row['document_id'] for row in current_snapshot(publications, 'nested').documents} == ids
    assert run('query', '--kb', 'nested', '--text', 'new leave marker')['search']['total'] == 1
    wrong_root = parent / 'wrong-site'
    (wrong_root / 'hr').mkdir(parents=True)
    (wrong_root / 'hr' / 'policy.md').write_text('# changed', encoding='utf-8')
    assert 'relocation' in run('update', '--kb', 'nested', '--source-root', str(wrong_root), '--recursive', expected=2)
    assert publications.get_head('nested').revision == 2
    preview = run('delete', '--kb', 'nested', '--doc_name', '**/policy.md', '--dry-run')
    assert preview['documents'] == ['hr/policy.md', 'legal/policy.md']
    deleted = run('delete', '--kb', 'nested', '--doc_name', 'hr/policy.md')
    assert deleted['status'] == 'activated' and deleted['result']['head']['revision'] == 3
    assert run('query', '--kb', 'nested', '--text', 'new leave marker')['search']['total'] == 0
    assert run('query', '--kb', 'nested', '--text', 'contract marker')['search']['total'] == 1
    plan = run('drop', '--kb', 'nested', '--dry-run')
    assert plan['counts']['b1_source_roots'] == 1
    assert run('drop', '--kb', 'nested', '--force')['status'] == 'deleted'
    assert a.is_file() and (source / 'legal' / 'policy.md').is_file()
    assert run('query', '--kb', 'other', '--text', 'independent')['search']['total'] == 1
    assert run('query', '--kb', 'nested', '--text', 'marker', expected=2)
    with registry.connection() as db:
        from agentic_rag.registry import migrations
        from agentic_rag.registry.source_roots import verify
        verify(db)
        migrations.check_current(db)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        after_triggers = [tuple(row) for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name NOT GLOB 'r2a8_drop_*' ORDER BY name")]
        assert after_triggers == before_triggers
        assert db.execute("SELECT count(*) FROM b1_source_roots WHERE kb_id='nested'").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM knowledge_bases WHERE kb_id='other'").fetchone()[0] == 1


def test_offline_root_aware_full_drop_preserves_other_kb(offline_cli):
    from agentic_rag.kb_storage import _isolated_targets
    from agentic_rag.registry.source_roots import verify
    parent, root, run = offline_cli
    run('init', '--kb', 'nested')
    run('new', '--kb', 'nested')
    run('new', '--kb', 'other')
    source = parent / 'site'
    (source / 'hr').mkdir(parents=True)
    (source / 'hr' / 'a.md').write_text('# owned', encoding='utf-8')
    other = parent / 'other.md'
    other.write_text('# independent', encoding='utf-8')
    assert run('insert', '--kb', 'nested', '--source-root', str(source), '--recursive')['status'] == 'activated'
    assert run('insert', '--kb', 'other', '--file', str(other))['status'] == 'activated'
    registry, store = _isolated_targets(str(root))
    with registry.connection() as db:
        before = [tuple(row) for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name NOT GLOB 'synthetic_*' ORDER BY name")]
    assert run('drop', '--kb', 'nested', '--force')['status'] == 'deleted'
    assert (source / 'hr' / 'a.md').is_file()
    assert not (store.root / store._kb('nested')).exists()
    assert len(run('query', '--kb', 'other', '--text', 'independent')['results']) == 1
    with registry.connection() as db:
        verify(db)
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute("SELECT count(*) FROM b1_source_roots WHERE kb_id='nested'").fetchone()[0] == 0
        after = [tuple(row) for row in db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' AND name NOT GLOB 'synthetic_*' ORDER BY name")]
        assert after == before
