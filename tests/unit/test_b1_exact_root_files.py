"""Root-bound exact file selection without flattening identities."""
import hashlib
import json
from pathlib import Path

import pytest

from agentic_rag.ingestion.parsers import DoclingParser, ParseResult
from tests.support.legacy_kb_admin import main
from agentic_rag.pending_cli_workflow import scan_source_root
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry.pending import current_snapshot
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


def fake_pdf(self, source):
    options = self.profile_options(source.extension)
    output = b"# synthetic PDF text\n" + source.content
    return ParseResult(output, source.sha256, hashlib.sha256(output).hexdigest(),
                       'docling', '2.148.0', digest(canonical(options)),
                       effective_options=tuple(sorted(options.items())))


def test_exact_root_update_insert_and_rejections(wf, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(DoclingParser, 'parse', fake_pdf)
    root = tmp_path / 'site'
    (root / 'pages').mkdir(parents=True)
    (root / 'documents').mkdir()
    page = root / 'pages' / 'Internet nbn-plans.html'
    pdf = root / 'documents' / 'New Customer T&Cs.pdf'
    keep = root / 'pages' / 'other.md'
    page.write_text('<p>old page</p>', encoding='utf-8')
    pdf.write_bytes(b'old pdf')
    keep.write_text('# untouched', encoding='utf-8')
    factory = lambda _: wf
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--recursive'], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    before = {r['source_locator']: r for r in current_snapshot(wf.pub, 'c').documents}
    with wf.pub.registry.connection() as db:
        original_root = tuple(db.execute("SELECT root_id, root_path, root_device, root_inode FROM b1_source_roots WHERE kb_id='c'").fetchone())
    page.write_text('<p>new page</p>', encoding='utf-8')
    pdf.write_bytes(b'new pdf')
    assert main(['update', '--kb', 'c', '--source-root', str(root), '--file', str(page), str(pdf)], pending_workflow_factory=factory) == 0
    result = json.loads(capsys.readouterr().out)
    assert result['status'] == 'activated' and result['intake']['selected'] == 2
    after = {r['source_locator']: r for r in current_snapshot(wf.pub, 'c').documents}
    with wf.pub.registry.connection() as db:
        assert tuple(db.execute("SELECT root_id, root_path, root_device, root_inode FROM b1_source_roots WHERE kb_id='c'").fetchone()) == original_root
    for name in ('pages/Internet nbn-plans.html', 'documents/New Customer T&Cs.pdf'):
        assert after[name]['document_id'] == before[name]['document_id']
        assert after[name]['version_id'] != before[name]['version_id']
    assert after['pages/other.md']['version_id'] == before['pages/other.md']['version_id']
    new = root / 'documents' / 'new.md'
    new.write_text('# new file', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--file', str(new)], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    saved = current_snapshot(wf.pub, 'c')
    assert 'documents/new.md' in {r['source_locator'] for r in saved.documents}
    with wf.pub.registry.connection() as db:
        changes_before = db.execute("SELECT count(*) FROM change_sets WHERE kb_id='c'").fetchone()[0]
    outside = tmp_path / 'outside.md'
    outside.write_text('# outside', encoding='utf-8')
    for bad in (outside, root / 'missing.md'):
        with pytest.raises(SystemExit):
            main(['update', '--kb', 'c', '--source-root', str(root), '--file', str(page), str(bad)], pending_workflow_factory=factory)
        assert current_snapshot(wf.pub, 'c').head == saved.head
    unregistered = root / 'pages' / 'unknown.md'
    unregistered.write_text('# unknown', encoding='utf-8')
    with pytest.raises((SystemExit, ValueError)):
        main(['update', '--kb', 'c', '--source-root', str(root), '--file', str(page), str(unregistered)], pending_workflow_factory=factory)
    assert current_snapshot(wf.pub, 'c').head == saved.head
    other = tmp_path / 'different'
    (other / 'pages').mkdir(parents=True)
    (other / 'pages' / page.name).write_text('<p>other</p>', encoding='utf-8')
    with pytest.raises((SystemExit, ValueError)):
        main(['update', '--kb', 'c', '--source-root', str(other), '--file', str(other / 'pages' / page.name)], pending_workflow_factory=factory)
    assert current_snapshot(wf.pub, 'c').head == saved.head
    with wf.pub.registry.connection() as db:
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='c'").fetchone()[0] == changes_before
    assert main(['delete', '--kb', 'c', '--doc-name', 'documents/new.md'], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    deleted_head = wf.pub.get_head('c')
    with pytest.raises((SystemExit, ValueError)):
        main(['update', '--kb', 'c', '--source-root', str(root), '--file', str(new)], pending_workflow_factory=factory)
    assert wf.pub.get_head('c') == deleted_head


def test_exact_selection_does_not_read_other_file(tmp_path, monkeypatch):
    root = tmp_path / 'site'
    root.mkdir()
    a, b = root / 'a.md', root / 'b.md'
    a.write_text('a', encoding='utf-8')
    b.write_text('b', encoding='utf-8')
    from agentic_rag import pending_cli_workflow as module
    original = module.capture
    def capture(path):
        assert Path(path) != b
        return original(path)
    monkeypatch.setattr(module, 'capture', capture)
    assert scan_source_root(root, recursive=True, exact_files=[str(a)]) == ((a, 'a.md'),)
    with pytest.raises(ValueError):
        scan_source_root(root, recursive=True, exact_files=[str(a), str(a)])
    with pytest.raises(ValueError):
        scan_source_root(root, recursive=True, exact_files=[str(root / '*.md')])


def test_exact_selection_refuses_directory_link(tmp_path):
    root = tmp_path / 'site'
    root.mkdir()
    outside = tmp_path / 'outside'
    outside.mkdir()
    (outside / 'p.md').write_text('# outside', encoding='utf-8')
    try:
        (root / 'link').symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip('Windows symlink privilege unavailable')
    with pytest.raises(ValueError, match='links or junctions'):
        scan_source_root(root, recursive=True, exact_files=[str(root / 'link' / 'p.md')])


def test_exact_selection_rejects_simulated_junction(tmp_path, monkeypatch):
    root = tmp_path / 'site'
    nested = root / 'nested'
    nested.mkdir(parents=True)
    page = nested / 'p.md'
    page.write_text('# test', encoding='utf-8')
    path_type = type(root)
    original = getattr(path_type, 'is_junction', lambda self: False)
    monkeypatch.setattr(path_type, 'is_junction', lambda self: self == nested or original(self), raising=False)
    with pytest.raises(ValueError, match='links or junctions'):
        scan_source_root(root, recursive=True, exact_files=[str(page)])


def test_exact_selection_checks_unselected_unicode_collisions(tmp_path):
    root = tmp_path / 'site'
    root.mkdir()
    a, b = root / '\u00e9.md', root / 'e\u0301.md'
    a.write_text('one', encoding='utf-8')
    b.write_text('two', encoding='utf-8')
    if len(list(root.iterdir())) < 2:
        pytest.skip('Filesystem normalizes Unicode names')
    with pytest.raises(ValueError, match='ambiguous'):
        scan_source_root(root, recursive=True, exact_files=[str(a)])


def test_exact_update_cannot_use_other_kb_document(wf, tmp_path, capsys):
    root = tmp_path / 'shared'
    root.mkdir()
    own, foreign = root / 'own.md', root / 'foreign.md'
    own.write_text('# own', encoding='utf-8')
    foreign.write_text('# foreign', encoding='utf-8')
    factory = lambda _: wf
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--file', str(own)], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    assert main(['insert', '--kb', 'other', '--source-root', str(root), '--file', str(foreign)], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    before = (wf.pub.get_head('c'), wf.pub.get_head('other'))
    with pytest.raises((SystemExit, ValueError)):
        main(['update', '--kb', 'c', '--source-root', str(root), '--file', str(foreign)], pending_workflow_factory=factory)
    assert (wf.pub.get_head('c'), wf.pub.get_head('other')) == before


def test_c_explicit_file_list_remains_flat(wf, tmp_path, capsys):
    (tmp_path / 'a').mkdir()
    (tmp_path / 'b').mkdir()
    one, two = tmp_path / 'a' / 'one.md', tmp_path / 'b' / 'two.md'
    one.write_text('# one', encoding='utf-8')
    two.write_text('# two', encoding='utf-8')
    factory = lambda _: wf
    assert main(['insert', '--kb', 'c', '--file', str(one), str(two)], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    assert {r['source_locator'] for r in current_snapshot(wf.pub, 'c').documents} == {'one.md', 'two.md'}
    one.write_text('# updated', encoding='utf-8')
    assert main(['update', '--kb', 'c', '--file', str(one)], pending_workflow_factory=factory) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'


def test_default_production_dispatch_receives_exact_locators(tmp_path, monkeypatch, capsys):
    from agentic_rag import production_default
    root = tmp_path / 'site'
    (root / 'pages').mkdir(parents=True)
    (root / 'documents').mkdir()
    page = root / 'pages' / 'Internet nbn-plans.html'
    pdf = root / 'documents' / 'Promo T&Cs.pdf'
    other = root / 'pages' / 'other.html'
    for path in (page, pdf, other):
        path.write_bytes(b'synthetic')
    seen = []
    def fake(args):
        seen.extend((item.locator, item.path) for item in args.directory_selection)
        return {'status': 'activated', 'stage': 'published'}
    monkeypatch.setattr(production_default, 'execute', fake)
    assert main(['update', '--kb', 'synthetic', '--source-root', str(root), '--file', str(page), str(pdf)]) == 0
    assert json.loads(capsys.readouterr().out)['intake']['selected'] == 2
    assert {name for name, _ in seen} == {'pages/Internet nbn-plans.html', 'documents/Promo T&Cs.pdf'}


@pytest.mark.parametrize('extra', [('--no-recursive',), ('--file-type', '*.md')])
def test_exact_files_reject_incompatible_selection_flags(wf, tmp_path, extra):
    root = tmp_path / 'site'
    root.mkdir()
    page = root / 'a.md'
    page.write_text('# a', encoding='utf-8')
    before = wf.pub.get_head('c')
    with pytest.raises(SystemExit):
        main(['insert', '--kb', 'c', '--source-root', str(root), '--file', str(page), *extra], pending_workflow_factory=lambda _: wf)
    assert wf.pub.get_head('c') == before
