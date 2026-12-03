from pathlib import Path
import hashlib
import pytest
from agentic_rag.ingestion.c_intake import IntakeConfig, preview
from agentic_rag.ingestion.parsers import SourceSnapshot, LocalTextParser, DoclingParser, DoclingUnavailable


def config(root, kb, ids, profiles=None):
    return IntakeConfig(kb, root, ('md',), profiles or {'md': 'markdown'}, ids)


def test_two_collections_explicit_ids_and_retry(tmp_path):
    a, b = tmp_path / 'a', tmp_path / 'b'
    a.mkdir(); b.mkdir()
    (a / 'same.md').write_text('# Alpha', encoding='utf-8')
    (b / 'same.md').write_text('# Beta', encoding='utf-8')
    x = preview(config(a, 'one', {'same.md': 'stable-one'}))
    y = preview(config(b, 'two', {'same.md': 'stable-two'}))
    assert x == preview(config(a, 'one', {'same.md': 'stable-one'}))
    assert x[0]['document_id'] != y[0]['document_id']
    assert x[0]['result'].markdown == b'# Alpha'
    assert x[0]['result'].source_sha256 == hashlib.sha256(b'# Alpha').hexdigest()
    assert preview(config(a, 'one', {}))[0]['status'] == 'identity_required'


def test_malformed_file_does_not_stop_batch(tmp_path):
    (tmp_path / 'a.md').write_bytes(b'\xff')
    (tmp_path / 'b.md').write_bytes(b'good')
    rows = preview(config(tmp_path, 'one', {'a.md': 'a', 'b.md': 'b'}))
    assert [row['status'] for row in rows] == ['failed', 'parsed']
    with pytest.raises(ValueError):
        preview(config(tmp_path, 'one', {'a.md': 'same', 'b.md': 'same'}))


def test_docling_explicitly_unavailable_and_source_hash_checked(monkeypatch):
    from importlib import metadata
    def missing(_name):
        raise metadata.PackageNotFoundError('docling')
    monkeypatch.setattr(metadata, 'version', missing)
    with pytest.raises(ValueError):
        SourceSnapshot(b'abc', '0' * 64, 'pdf')
    source = SourceSnapshot(b'abc', hashlib.sha256(b'abc').hexdigest(), 'pdf')
    with pytest.raises(DoclingUnavailable):
        DoclingParser().parse(source)


def test_selection_recursion_globs_and_identity(tmp_path):
    from agentic_rag.ingestion.c_intake import IntakeConfig
    (tmp_path / 'sub').mkdir()
    for name in ('a.md', 'ignore.md', 'sub/b.md', 'sub/c.txt'):
        (tmp_path / name).write_text('# text', encoding='utf-8')
    cfg = IntakeConfig('kb', tmp_path, ('md',), {'md': 'markdown'},
                       {'a.md': 'one', 'sub/b.md': 'two'},
                       include=('**/*.md', 'a.md'), exclude=('ignore.md',), recursive=True)
    rows = preview(cfg)
    assert [r['source_locator'] for r in rows] == ['a.md', 'sub/b.md']
    assert [r['status'] for r in rows] == ['parsed', 'parsed']
    shallow = IntakeConfig('kb', tmp_path, ('md',), {'md': 'markdown'}, {}, recursive=False)
    assert [r['status'] for r in preview(shallow)] == ['identity_required', 'identity_required']
    assert [r['source_locator'] for r in preview(shallow)] == ['a.md', 'ignore.md']
    for pattern in ('../*.md', '/a.md', 'C:*.md', 'a\\b.md', 'a**b.md'):
        invalid = IntakeConfig('kb', tmp_path, ('md',), {'md': 'markdown'}, {}, include=(pattern,))
        with pytest.raises(ValueError):
            preview(invalid)


def test_cli_default_explicit_config_and_bad_config(tmp_path, monkeypatch, capsys):
    import json
    import sys
    import agentic_rag.ingestion.c_intake as intake
    source = tmp_path / 'input'
    source.mkdir()
    (source / 'a.md').write_text('example', encoding='utf-8')
    data = {'kb_id': 'kb', 'source_root': str(source), 'formats': ['md'],
            'parser_profiles': {'md': 'markdown'}, 'document_ids': {'a.md': 'stable'}}
    cfg = tmp_path / 'intake.json'
    cfg.write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(intake, 'PROJECT_ROOT', tmp_path)
    for args in ([], ['--config', str(cfg)], [str(cfg)]):
        monkeypatch.setattr(sys, 'argv', ['c_intake', *args])
        assert intake.main() == 0
        assert json.loads(capsys.readouterr().out)['documents'][0]['document_id'] == 'stable'
    data['include'] = ['../*.md']
    cfg.write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['c_intake'])
    with pytest.raises(SystemExit) as exc:
        intake.main()
    assert exc.value.code == 2


def test_recursive_rejects_symlink_before_selection(tmp_path, monkeypatch):
    from agentic_rag.ingestion.c_intake import IntakeConfig
    linked = tmp_path / 'unselected'
    linked.mkdir()
    original = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda p: p == linked or original(p))
    cfg = IntakeConfig('kb', tmp_path, ('md',), {'md': 'markdown'}, {},
                       exclude=('unselected/**',), recursive=True)
    with pytest.raises(ValueError, match='link'):
        preview(cfg)
