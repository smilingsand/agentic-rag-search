from dataclasses import replace
import hashlib
import json
from pathlib import Path

import pytest

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.ingestion.links import extract_links, local_target, original_url
from agentic_rag.ingestion.manifest import build_manifest, document_id, write_manifest


@pytest.fixture
def dataset(tmp_path, monkeypatch):
    # Real .env and service variables are irrelevant to fixture inventories.
    for key in tuple(__import__('os').environ):
        if key.startswith(('RAG_', 'POSTGRES_', 'OPENSEARCH_')):
            monkeypatch.delenv(key)
    root = tmp_path / '中文 project & files'
    root.mkdir()
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(root))
    settings = load_settings()
    source = settings.source_web_dir / 'Tangerine'
    parsed = settings.output_dir / 'docling/tangerine'
    for folder in ('pages', 'documents'):
        (source / folder).mkdir(parents=True)
        (parsed / folder).mkdir(parents=True)
    (source / 'pages/main.html').write_text('''<!-- Page saved with SingleFile
url: https://example.test/page?a=1&amp;b=2
--><a href="../documents/条款%20%26%20规则.pdf?download=1#page=2">条款 <b>PDF</b></a>
<a href="../documents/条款%20%26%20规则.pdf?download=1#page=2">条款 <b>PDF</b></a>
<a href="https://example.test/more">remote</a><a href="#skip">skip</a>''', encoding='utf-8')
    (source / 'documents/条款 & 规则.pdf').write_bytes(b'fixture PDF - never converted')
    for file in source.rglob('*'):
        if file.is_file():
            destination = parsed / file.parent.name / file.stem
            destination.with_suffix('.md').write_text('# Existing artifact', encoding='utf-8')
            destination.with_suffix('.json').write_text(json.dumps(dict(schema_name='DoclingDocument', version='1.5.0', origin=dict(filename=file.name))), encoding='utf-8')
    return settings, source, parsed


def test_manifest_ids_hashes_paths_and_repeat(dataset, monkeypatch, tmp_path):
    settings, source, _ = dataset
    first = build_manifest(settings)
    monkeypatch.chdir(tmp_path)
    second = build_manifest(settings)
    assert first.stable_data() == second.stable_data()
    assert len(first.documents) == 2
    assert first.report['artifacts_complete'] == 2
    assert first.report['duplicate_document_ids'] == 0
    assert first.report['links_to_indexed_documents'] == 2
    assert first.report['distinct_internal_target_documents'] == 1
    html = first.documents[0]
    assert html['source_project_path'] == 'source-web/Tangerine/pages/main.html'
    assert html['document_id'] == document_id('pages/main.html')
    assert html['sha256'] == hashlib.sha256((source / html['source_path']).read_bytes()).hexdigest()
    assert html['original_url'] == 'https://example.test/page?a=1&b=2'
    assert html['artifacts']['markdown'] == 'output/docling/tangerine/pages/main.md'
    # The fixture is not the 16-document corpus: baseline failure is explicit.
    assert first.report['validation_passed'] is False


def test_document_ids_match_stable_path_hash(dataset):
    settings, _, _ = dataset
    current = build_manifest(settings)
    for doc in current.documents:
        expected = 'doc_' + hashlib.sha256(doc['source_path'].encode()).hexdigest()[:20]
        assert doc['document_id'] == expected


def test_source_change_keeps_id_changes_hash(dataset):
    settings, source, _ = dataset
    first = build_manifest(settings)
    path = source / 'documents/条款 & 规则.pdf'
    path.write_bytes(path.read_bytes() + b' changed')
    second = build_manifest(settings)
    assert first.documents[1]['document_id'] == second.documents[1]['document_id']
    assert first.documents[1]['sha256'] != second.documents[1]['sha256']


@pytest.mark.parametrize('href', ['../../outside.pdf', '%2e%2e/%2e%2e/outside.pdf', '/outside.pdf', '%2Foutside.pdf', 'file:///outside.pdf', '//remote/path', 'https://example.test/a', 'missing.pdf', '../documents/%00.pdf'])
def test_local_link_boundaries(dataset, href):
    _, source, _ = dataset
    (source.parent / 'outside.pdf').write_bytes(b'outside')
    assert local_target(source / 'pages/main.html', href, source) is None


def test_backslash_encoded_fragment_link(dataset):
    _, source, _ = dataset
    assert local_target(source / 'pages/main.html', '..%5Cdocuments%5C条款%20%26%20规则.pdf#p2', source) == 'documents/条款 & 规则.pdf'


def test_duplicate_links_retained_and_multiset_audit(dataset):
    settings, source, parsed = dataset
    rows = extract_links(source / 'pages/main.html', source)
    export = parsed / 'pages/html_links.json'
    export.write_text(json.dumps(rows), encoding='utf-8')
    manifest = build_manifest(settings)
    assert len(manifest.links) == 3
    assert manifest.links[0]['link_id'] == manifest.links[1]['link_id']
    assert [x['source_link_ordinal'] for x in manifest.links] == [1, 2, 3]
    assert manifest.report['links_only_in_current_extraction'] == 0
    export.write_text(json.dumps(rows[1:]), encoding='utf-8')
    assert build_manifest(settings).report['links_only_in_current_extraction'] == 1


@pytest.mark.parametrize('mode', ['missing', 'invalid_json', 'wrong_origin', 'empty_md'])
def test_bad_artifacts_reported(dataset, mode):
    settings, _, parsed = dataset
    artifact = parsed / 'pages/main.json'
    if mode == 'missing':
        artifact.unlink()
    elif mode == 'invalid_json':
        artifact.write_text('broken')
    elif mode == 'wrong_origin':
        artifact.write_text(json.dumps(dict(schema_name='DoclingDocument', origin=dict(filename='wrong.pdf'))))
    else:
        (parsed / 'pages/main.md').write_text('')
    result = build_manifest(settings)
    assert result.report['artifacts_complete'] == 1
    assert result.documents[0]['artifact_status'] == 'INCOMPLETE'
    assert result.report['issues']
    if mode == 'missing':
        assert result.documents[0]['artifacts']['docling_json'] is None


def test_invalid_previous_export(dataset):
    settings, _, parsed = dataset
    (parsed / 'pages/html_links.json').write_text('[{"href": 4}]')
    result = build_manifest(settings)
    assert result.report['issues'][0]['code'] == 'INVALID_PREVIOUS_LINK_EXPORT'


def test_writer_backs_up_and_keeps_inputs(dataset):
    settings, source, parsed = dataset
    before = {str(p): p.read_bytes() for base in (source, parsed) for p in base.rglob('*') if p.is_file()}
    manifest = build_manifest(settings)
    output = write_manifest(manifest, settings)
    first = {p.name: p.read_bytes() for p in output.iterdir() if p.is_file()}
    write_manifest(build_manifest(settings), settings)
    backups = list((output / 'backups').iterdir())
    assert len(backups) == 1
    assert {p.name: p.read_bytes() for p in backups[0].iterdir()} == first
    assert (output / 'documents.json').read_bytes() == first['documents.json']
    assert (output / 'document_links.json').read_bytes() == first['document_links.json']
    assert all(Path(path).read_bytes() == content for path, content in before.items())


def test_missing_source_fails_without_output(dataset):
    settings, _, _ = dataset
    with pytest.raises(ValueError):
        build_manifest(replace(settings, source_web_dir=settings.project_root / 'absent'))


def test_configured_paths_used_without_cwd(dataset, monkeypatch, tmp_path):
    settings, _, _ = dataset
    moved_source = settings.project_root / '其他 来源'
    moved_output = settings.project_root / '其他 输出'
    settings.source_web_dir.rename(moved_source)
    settings.output_dir.rename(moved_output)
    monkeypatch.setenv('RAG_SOURCE_WEB_DIR', '其他 来源')
    monkeypatch.setenv('RAG_OUTPUT_DIR', str(moved_output))
    monkeypatch.chdir(tmp_path)
    configured = load_settings()
    manifest = build_manifest(configured)
    assert manifest.report['artifacts_complete'] == 2
    assert manifest.documents[0]['source_project_path'] == '其他 来源/Tangerine/pages/main.html'
    assert write_manifest(manifest, configured) == moved_output / 'ingestion/tangerine'


def test_writer_rejects_input_overlap(dataset):
    settings, _, _ = dataset
    manifest = build_manifest(settings)
    with pytest.raises(ValueError, match='overlaps'):
        write_manifest(manifest, replace(settings, output_dir=settings.source_web_dir))


def test_only_designated_folders_scanned(dataset):
    settings, source, _ = dataset
    (source / 'pages - copy').mkdir()
    (source / 'pages - copy/extra.html').write_text('ignored')
    assert len(build_manifest(settings).documents) == 2


def test_shared_symlink_resolution_and_escape(dataset):
    settings, source, _ = dataset
    alias = settings.project_root / 'shared'
    try:
        alias.symlink_to(source, target_is_directory=True)
    except OSError:
        pytest.skip('Creating symlinks requires Windows Developer Mode or elevation')
    assert local_target(alias / 'pages/main.html', '../documents/条款%20%26%20规则.pdf', alias) == 'documents/条款 & 规则.pdf'
    escape = source / 'documents/escape.pdf'
    outside = source.parent / 'outside.pdf'
    outside.write_bytes(b'outside')
    escape.symlink_to(outside)
    assert local_target(alias / 'pages/main.html', '../documents/escape.pdf', alias) is None


def test_original_url_not_guessed_from_body(tmp_path):
    path = tmp_path / 'page.html'
    path.write_text('<p>url: https://example.test/fake</p>')
    assert original_url(path) is None
