"""B2 offline link analysis is versioned and is not a publication feature."""
import json
import hashlib

import pytest

from agentic_rag.ingestion.source_links import extract, normalize
from tests.support.legacy_kb_admin import main
from agentic_rag.registry.link_snapshots import analyze_current, read_snapshot
from agentic_rag.registry.pending import current_snapshot
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf
from test_r2a8_production_registry import production


def test_normalization_safety_and_classification():
    assert normalize('dept/a.md', '../x%20y.html?q=1#sec') == {
        'status': 'local_candidate', 'target_locator': 'x y.html', 'query': 'q=1', 'fragment': 'sec'}
    assert normalize('dept/a.md', '/dept/x.html')['target_locator'] == 'dept/x.html'
    assert normalize('x.md', 'caf%C3%A9.md')['target_locator'] == 'caf\u00e9.md'
    assert normalize('dept/a.md', '#part')['status'] == 'fragment'
    assert normalize('dept/a.md', 'https://outside.example/x')['status'] == 'external'
    assert normalize('dept/a.md', 'javascript:alert(1)')['status'] == 'unsupported'
    for href in ('../../outside.md', '/../../x.md', '%2e%2e/%2e%2e/x', 'bad%xx', 'x%5cy'):
        assert normalize('dept/a.md', href)['status'] == 'unsafe'


def test_markdown_skips_images_inline_and_fenced_code():
    raw = b'[real](a.md) ![image](x.png) `[code](b.md)`\n```md\n[fenced](c.md)\n```\n[end](#top)'
    rows = extract(raw, 'md', 'index.md')
    assert [row['href'] for row in rows] == ['a.md', '#top']


def test_four_document_snapshot_update_and_historical_read(wf, platform, tmp_path, capsys):
    root = tmp_path / 'site'
    (root / 'dept').mkdir(parents=True)
    (root / 'other').mkdir()
    (root / 'index.html').write_text(
        '<h1>Index</h1><a href="dept/a.md?q=1#top">A</a>'
        '<a href="/other/b.html">B</a><a href="https://example.invalid/a">Outside</a>'
        '<a href="#local">Here</a><a href="../escape">Bad</a><a href="/Dept/a.md">Case</a>'
        '<script><a href="not-real.html">bad</a></script>', encoding='utf-8')
    a = root / 'dept' / 'a.md'
    a.write_text('# A\n[home](../index.html)\n[missing](missing.md)\n', encoding='utf-8')
    (root / 'dept' / 'b.html').write_text('<p>Dept B</p><a href="a.md">A</a>', encoding='utf-8')
    (root / 'other' / 'b.html').write_text('<p>Other B</p><a href="../index.html">Home</a>', encoding='utf-8')
    args = ['--kb', 'c', '--source-root', str(root), '--recursive']
    assert main(['insert', *args], pending_workflow_factory=lambda _: wf) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    first = current_snapshot(wf.pub, 'c')
    identities = {row['source_locator']: (row['document_id'], row['version_id']) for row in first.documents}
    report = analyze_current(wf.pub, 'c')
    assert report['publication_id'] == first.head.active_publication_id
    links = report['links']
    from_index = {row['href']: row for row in links if row['source_locator'] == 'index.html'}
    assert from_index['dept/a.md?q=1#top']['target_document_id'] == identities['dept/a.md'][0]
    assert from_index['dept/a.md?q=1#top']['target_version_id'] == identities['dept/a.md'][1]
    assert from_index['dept/a.md?q=1#top']['source_sha256'] == hashlib.sha256((root / 'index.html').read_bytes()).hexdigest()
    assert from_index['dept/a.md?q=1#top']['target_source_sha256'] == hashlib.sha256(a.read_bytes()).hexdigest()
    assert from_index['/other/b.html']['target_document_id'] == identities['other/b.html'][0]
    assert identities['other/b.html'][0] != identities['dept/b.html'][0]
    assert from_index['https://example.invalid/a']['status'] == 'external'
    assert from_index['#local']['status'] == 'fragment'
    assert from_index['../escape']['status'] == 'unsafe'
    assert from_index['/Dept/a.md']['status'] == 'missing'
    assert 'not-real.html' not in from_index
    assert next(row for row in links if row['href'] == 'missing.md')['status'] == 'missing'
    assert analyze_current(wf.pub, 'c') == report
    a.write_text('# A updated\n[new](../other/b.html)\n', encoding='utf-8')
    assert main(['update', *args], pending_workflow_factory=lambda _: wf) == 0
    assert json.loads(capsys.readouterr().out)['status'] == 'activated'
    second = current_snapshot(wf.pub, 'c')
    report2 = analyze_current(wf.pub, 'c')
    old_rows = [row for row in report['links'] if row['source_locator'] == 'dept/a.md']
    new_rows = [row for row in report2['links'] if row['source_locator'] == 'dept/a.md']
    assert [row['href'] for row in old_rows] == ['../index.html', 'missing.md']
    assert [row['href'] for row in new_rows] == ['../other/b.html']
    target = next(row for row in second.documents if row['source_locator'] == 'other/b.html')
    assert (new_rows[0]['target_document_id'], new_rows[0]['target_version_id']) == (target['document_id'], target['version_id'])
    assert old_rows[0]['source_document_id'] == new_rows[0]['source_document_id']
    assert old_rows[0]['source_version_id'] != new_rows[0]['source_version_id']
    assert report2['publication_id'] == second.head.active_publication_id != report['publication_id']
    assert read_snapshot(wf.pub, 'c', report['publication_id']) == report
    assert read_snapshot(wf.pub, 'c', report2['publication_id']) == report2
    with platform.registry.connection() as db:
        from agentic_rag.registry import migrations
        from agentic_rag.registry.source_roots import verify as verify_roots
        from agentic_rag.registry.link_snapshots import verify
        import sqlite3
        migrations.check_current(db)
        verify_roots(db)
        verify(db)
        assert db.execute('SELECT count(*) FROM b2_link_snapshots').fetchone()[0] == 2
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(sqlite3.IntegrityError, match='immutable'):
            db.execute("UPDATE b2_link_snapshots SET payload_json='{}'")
        db.rollback()
    from agentic_rag.registry.offline_drop_gate import close
    from agentic_rag.registry.migrations import RegistrySchemaError
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        with pytest.raises(RegistrySchemaError, match='B2 analysis'):
            close(db, 'c')
        assert not db.execute("SELECT 1 FROM offline_drop_gates WHERE kb_id='c'").fetchone()
        db.rollback()


def test_analysis_failure_does_not_install_extension(wf, tmp_path, capsys, monkeypatch):
    from agentic_rag.registry import link_snapshots as links
    root = tmp_path / 'site'
    root.mkdir()
    (root / 'a.md').write_text('[bad](file.md)', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    before = wf.pub.get_head('c')
    def fail(*args):
        raise ValueError('synthetic parser failure')
    monkeypatch.setattr(links, 'extract', fail)
    with pytest.raises(ValueError, match='synthetic parser failure'):
        links.analyze_current(wf.pub, 'c')
    assert wf.pub.get_head('c') == before
    with wf.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b2_link_schema'").fetchone()


def test_unbound_file_sources_are_not_assigned_to_directory_root(wf, tmp_path, capsys):
    file = tmp_path / 'flat.md'
    file.write_text('# C\n[x](dept/a.md)', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--file', str(file)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    root = tmp_path / 'site'
    (root / 'dept').mkdir(parents=True)
    (root / 'dept' / 'a.md').write_text('# A\n[flat](/flat.md)', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root), '--recursive'], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    links = analyze_current(wf.pub, 'c')['links']
    flat = next(row for row in links if row['source_locator'] == 'flat.md')
    nested = next(row for row in links if row['source_locator'] == 'dept/a.md')
    assert flat['status'] == 'unscoped' and flat['target_document_id'] is None
    assert nested['status'] == 'unscoped_target' and nested['target_document_id'] is None


def test_production_analysis_is_not_enabled(production):
    from agentic_rag.registry.migrations import RegistrySchemaError
    _, _, pub, _ = production
    with pytest.raises(RegistrySchemaError, match='offline-test'):
        analyze_current(pub, 'demo')


def test_flat_c_without_links_produces_empty_analysis(wf, tmp_path, capsys):
    file = tmp_path / 'plain.md'
    file.write_text('# Ordinary C document', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--file', str(file)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    before = wf.pub.get_head('c')
    report = analyze_current(wf.pub, 'c')
    assert report['root_id'] is None and report['links'] == []
    assert wf.pub.get_head('c') == before


def test_file_mode_update_does_not_inherit_root_for_new_version(wf, tmp_path, capsys):
    root = tmp_path / 'site'
    root.mkdir()
    (root / 'index.md').write_text('# Index\n[target](b.md)', encoding='utf-8')
    (root / 'b.md').write_text('# Original\n[home](index.md)', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    other = tmp_path / 'outside'
    other.mkdir()
    replacement = other / 'b.md'
    replacement.write_text('# Replacement\n[home](index.md)', encoding='utf-8')
    assert main(['update', '--kb', 'c', '--file', str(replacement)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    links = analyze_current(wf.pub, 'c')['links']
    index_link = next(row for row in links if row['source_locator'] == 'index.md')
    replacement_link = next(row for row in links if row['source_locator'] == 'b.md')
    assert index_link['status'] == 'unscoped_target' and index_link['target_document_id'] is None
    assert replacement_link['status'] == 'unscoped' and replacement_link['target_document_id'] is None


def test_head_change_during_analysis_does_not_save_snapshot(wf, tmp_path, capsys, monkeypatch):
    from agentic_rag.registry import link_snapshots as links
    from agentic_rag.registry.migrations import RegistrySchemaError
    root = tmp_path / 'site'
    root.mkdir()
    source = root / 'a.md'
    source.write_text('# Before\n[one](missing.md)', encoding='utf-8')
    args = ['--kb', 'c', '--source-root', str(root)]
    assert main(['insert', *args], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    initial = wf.pub.get_head('c')
    original = links.extract
    def advance(*args):
        source.write_text('# After\n[two](missing.md)', encoding='utf-8')
        assert main(['update', '--kb', 'c', '--source-root', str(root)], pending_workflow_factory=lambda _: wf) == 0
        capsys.readouterr()
        return original(*args)
    monkeypatch.setattr(links, 'extract', advance)
    with pytest.raises(RegistrySchemaError, match='HEAD changed'):
        links.analyze_current(wf.pub, 'c')
    assert wf.pub.get_head('c').revision == initial.revision + 1
    with wf.pub.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b2_link_schema'").fetchone()


def test_url_authority_and_encoded_path_boundaries():
    assert normalize('dir/a.md', 'file://server/share')['status'] == 'unsupported'
    assert normalize('dir/a.md', 'javascript://host/path')['status'] == 'unsupported'
    assert normalize('dir/a.md', '//example.invalid/path?q=1#f')['status'] == 'external'
    assert normalize('dir/a.md', '%2f%2fserver/path')['status'] == 'unsafe'
    assert normalize('dir/a.md', '../cafe%CC%81.md?q=1#section') == {
        'status': 'local_candidate', 'target_locator': 'caf\u00e9.md', 'query': 'q=1', 'fragment': 'section'}
    rows = extract(b'<a href="../x.md?a=1&amp;b=2#part">X</a>', 'html', 'dir/a.html')
    assert (rows[0]['target_locator'], rows[0]['query'], rows[0]['fragment']) == ('x.md', 'a=1&b=2', 'part')


def test_snapshot_isolation_integrity_and_query_unchanged(wf, platform, tmp_path, capsys, monkeypatch):
    from agentic_rag.query import QueryApplication
    from agentic_rag.registry.migrations import RegistrySchemaError
    from agentic_rag.sessions import SessionService

    root = tmp_path / 'site'
    root.mkdir()
    (root / 'index.md').write_text('# Public\n[other](/secret.md)', encoding='utf-8')
    secret = tmp_path / 'secret.md'
    secret.write_text('# Private other KB', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--source-root', str(root)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    assert main(['insert', '--kb', 'other', '--file', str(secret)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    head = wf.pub.get_head('c')
    document = current_snapshot(wf.pub, 'c').documents[0]['document_id']
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, wf.backend)
    app = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    try:
        before = app.read_tool.read(document).text
        report = analyze_current(wf.pub, 'c')
        assert report['links'][0]['status'] == 'missing'
        assert report['links'][0]['target_document_id'] is None
        assert wf.pub.get_head('c') == head and app.read_tool.read(document).text == before
        with pytest.raises(RegistrySchemaError, match='not found'):
            read_snapshot(wf.pub, 'other', report['publication_id'])
    finally:
        app.close()

    original_load = wf.pub._load
    def mismatched_manifest(*args, **kwargs):
        return original_load(*args, **kwargs).model_copy(update={'entries': ()})
    monkeypatch.setattr(wf.pub, '_load', mismatched_manifest)
    with pytest.raises(RegistrySchemaError, match='Publication mismatch'):
        read_snapshot(wf.pub, 'c', report['publication_id'])
    monkeypatch.setattr(wf.pub, '_load', original_load)

    # Simulate on-disk corruption while restoring the exact protective trigger.
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='b2_link_update'").fetchone()[0]
        db.execute('DROP TRIGGER b2_link_update')
        db.execute("UPDATE b2_link_snapshots SET payload_json='{}' WHERE kb_id='c'")
        db.execute(trigger)
        db.commit()
    with pytest.raises(RegistrySchemaError, match='hash mismatch'):
        read_snapshot(wf.pub, 'c', report['publication_id'])
    from agentic_rag.publication.manifest import canonical, digest
    bad = canonical({**report, 'kb_id': 'other'})
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        trigger = db.execute("SELECT sql FROM sqlite_master WHERE name='b2_link_update'").fetchone()[0]
        db.execute('DROP TRIGGER b2_link_update')
        db.execute("UPDATE b2_link_snapshots SET payload_json=?,payload_sha256=? WHERE kb_id='c'",
                   (bad.decode('utf-8'), digest(bad)))
        db.execute(trigger)
        db.commit()
    with pytest.raises(RegistrySchemaError, match='identity mismatch'):
        read_snapshot(wf.pub, 'c', report['publication_id'])
