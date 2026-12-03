"""Default production CLI v2 with socket-denying HTTP Mock; no live service."""
import json

from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry.pending import current_snapshot
from test_default_production_cli import default_cli
from test_m2_a_publication import forbid_network


def test_fresh_default_b_html_pdf_update_delete_and_c(default_cli, monkeypatch):
    parent, root, state_path, run = default_cli
    monkeypatch.chdir(parent)
    hook = parent / 'sitecustomize.py'
    hook.write_text(hook.read_text(encoding='utf-8') + """
from agentic_rag.ingestion.parsers import DoclingParser, ParseResult
from agentic_rag.publication.manifest import canonical, digest
def synthetic_pdf(self, source):
    options = self.profile_options(source.extension)
    content = b'# synthetic PDF content'
    return ParseResult(content, source.sha256, digest(content), 'docling', '2.148.0', digest(canonical(options)), effective_options=tuple(sorted(options.items())))
DoclingParser.parse = synthetic_pdf
""", encoding='utf-8')
    assert run('new', '--kb', 'b')['status'] == 'created'
    assert run('new', '--kb', 'c')['status'] == 'created'
    site = parent / 'site'
    (site / 'pages').mkdir(parents=True)
    (site / 'documents').mkdir()
    page = site / 'pages' / 'Internet nbn-plans.html'
    pdf = site / 'documents' / 'Tangerine-NBN-New-Customer-Promo-T&Cs.pdf'
    page.write_text('<a href="../documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf">CIS</a>', encoding='utf-8')
    pdf.write_bytes(b'old synthetic pdf')
    keep = site / 'pages' / 'untouched.html'
    keep.write_text('<p>untouched content</p>', encoding='utf-8')
    result = run('insert', '--kb', 'b', '--source-root', './site', '--file-type', '*.html', '*.pdf', '--recursive')
    assert result['status'] == 'activated', result
    registry, store = _production_targets(str(root))
    pub = PublicationService(registry, store)
    first_head = pub.get_head('b')
    first = pub.get_manifest('b', first_head.active_publication_id)
    assert first.format == 'arp-publication-v2'
    locators = ['documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf',
                'pages/Internet nbn-plans.html', 'pages/untouched.html']
    assert run('list-docs', '--kb', 'b') == {'kb_id': 'b', 'count': 3, 'documents': locators}
    relation = next(r for r in first.relations if r.target_locator == 'documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf')
    assert relation.status == 'resolved'
    import hashlib
    assert relation.source_sha256 == hashlib.sha256(page.read_bytes()).hexdigest()
    assert relation.target_source_sha256 == hashlib.sha256(pdf.read_bytes()).hexdigest()
    old_version = relation.target_version_id
    keep_before = next(e for e in first.entries if e.document.source_locator == 'pages/untouched.html')
    with registry.connection() as db:
        from agentic_rag.registry.version_roots import lookup
        assert db.execute("SELECT count(*) FROM b3_version_roots WHERE kb_id='b'").fetchone()[0] == 3
        assert all(lookup(db, entry.version.ref) == first.source_root_id for entry in first.entries)
    pdf.write_bytes(b'new synthetic pdf')
    page.write_text('<a href="../documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf">updated CIS</a>', encoding='utf-8')
    result = run('update', '--kb', 'b', '--source-root', str(site), '--file', page.relative_to(parent).as_posix(), str(pdf))
    assert result['status'] == 'activated', result
    second = pub.get_manifest('b', pub.get_head('b').active_publication_id)
    assert second.source_root_id == first.source_root_id
    new_relation = next(r for r in second.relations if r.target_locator == 'documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf')
    assert new_relation.status == 'resolved' and new_relation.target_version_id != old_version
    assert new_relation.target_source_sha256 == hashlib.sha256(pdf.read_bytes()).hexdigest()
    assert new_relation.source_sha256 == hashlib.sha256(page.read_bytes()).hexdigest()
    assert new_relation.source_document_id == relation.source_document_id
    assert new_relation.target_document_id == relation.target_document_id
    assert new_relation.source_version_id != relation.source_version_id
    keep_after = next(e for e in second.entries if e.document.source_locator == 'pages/untouched.html')
    assert keep_after.version.ref == keep_before.version.ref
    assert run('list-docs', '--kb', 'b') == {'kb_id': 'b', 'count': 3, 'documents': locators}
    result = run('delete', '--kb', 'b', '--doc-name', 'documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf')
    assert result['status'] == 'activated', result
    third = pub.get_manifest('b', pub.get_head('b').active_publication_id)
    assert next(r for r in third.relations if r.target_locator == 'documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf').status == 'missing'
    assert run('list-docs', '--kb', 'b') == {'kb_id': 'b', 'count': 2, 'documents': locators[1:]}
    cfile = parent / 'c.md'
    cfile.write_text('# independent C', encoding='utf-8')
    assert run('insert', '--kb', 'c', '--file', './c*.md')['status'] == 'activated'
    assert pub.get_manifest('c', pub.get_head('c').active_publication_id).format == 'arp-publication-v1'
    assert run('list-docs', '--kb', 'c') == {'kb_id': 'c', 'count': 1, 'documents': ['c.md']}
    cfile.write_text('# updated independent C', encoding='utf-8')
    assert run('update', '--kb', 'c', '--file', str(cfile))['status'] == 'activated'
    cfile.write_text('# updated via relative glob', encoding='utf-8')
    assert run('update', '--kb', 'c', '--file', './c*.md')['status'] == 'activated'
    extra, more = parent / 'extra.md', parent / 'more.md'
    extra.write_text('# Extra', encoding='utf-8')
    more.write_text('# More', encoding='utf-8')
    assert run('insert', '--kb', 'c', '--file', './extra.md', str(more))['status'] == 'activated'
    extra.write_text('# Updated Extra', encoding='utf-8')
    more.write_text('# Updated More', encoding='utf-8')
    assert run('update', '--kb', 'c', '--file', str(extra), './more.md')['status'] == 'activated'
    assert {row['source_locator'] for row in current_snapshot(pub, 'b').documents} == {'pages/Internet nbn-plans.html', 'pages/untouched.html'}
    assert run('query', '--kb', 'b', '--text', 'CIS')['search']['total'] >= 1
    before_failure = pub.get_head('b')
    wrong = parent / 'wrong'
    (wrong / 'pages').mkdir(parents=True)
    (wrong / 'pages' / 'Internet nbn-plans.html').write_text('<p>wrong root</p>', encoding='utf-8')
    assert 'relocation' in run('update', '--kb', 'b', '--source-root', str(wrong), '--file', str(wrong / 'pages' / 'Internet nbn-plans.html'), expected=2)
    assert pub.get_head('b') == before_failure
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state['partial'] = True
    state_path.write_text(json.dumps(state), encoding='utf-8')
    page.write_text('<a href="../documents/Tangerine-NBN-New-Customer-Promo-T&Cs.pdf">changed CIS</a>', encoding='utf-8')
    failed = run('update', '--kb', 'b', '--source-root', './site', '--file', str(page), expected=1)
    assert failed['status'] == 'failed' and pub.get_head('b') == before_failure
    pending = site / 'pages' / 'pending.html'
    pending.write_text('<p>unpublished content</p>', encoding='utf-8')
    failed = run('insert', '--kb', 'b', '--source-root', str(site), '--file', pending.relative_to(parent).as_posix(), expected=1)
    assert failed['status'] == 'failed'
    assert run('list-docs', '--kb', 'b') == {'kb_id': 'b', 'count': 2, 'documents': locators[1:]}
