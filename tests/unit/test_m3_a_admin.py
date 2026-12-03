"""Isolated source intake and separate parse behavior."""
import sys
from dataclasses import replace
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_admin import find_inputs, ingest_one, parse_one, select_documents
from agentic_rag.ingestion.parsers import LocalTextParser
from agentic_rag.registry import Registry, RegistryConflict


def platform(tmp_path_factory, name):
    root = tmp_path_factory.mktemp(name)
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    return root, registry, store, DocumentPersistence(registry, store)


def test_intake_and_parse_are_separate_for_two_kbs(tmp_path_factory, monkeypatch):
    root, registry, store, service = platform(tmp_path_factory, 'o')
    path = root / 'x.md'
    path.write_bytes(b'# first')
    original = LocalTextParser.parse
    def must_not_parse(*args):
        raise AssertionError('intake must not parse')
    monkeypatch.setattr(LocalTextParser, 'parse', must_not_parse)
    one = ingest_one(service, kb_id='a', path=path, action='insert')
    other = ingest_one(service, kb_id='b', path=path, action='insert')
    assert one['status'] == other['status'] == 'created'
    with registry.connection() as db:
        docs = db.execute('SELECT kb_id,document_id FROM documents ORDER BY kb_id').fetchall()
        assert docs[0]['document_id'] != docs[1]['document_id']
        assert db.execute('SELECT count(*) FROM processing_revisions').fetchone()[0] == 0
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 0
        heads = [tuple(row) for row in db.execute('SELECT * FROM kb_heads')]
    assert len(list((store.root / store._kb('a') / 'sources' / 'sha256').rglob('*'))) >= 1
    monkeypatch.setattr(LocalTextParser, 'parse', original)
    path.unlink()
    selected = select_documents(service, 'a', ['*.md'])
    assert len(selected) == 1
    assert parse_one(service, document=selected[0])['status'] == 'extended'
    assert parse_one(service, document=selected[0])['status'] == 'recovered'
    path.write_bytes(b'# first')
    assert ingest_one(service, kb_id='a', path=path, action='update')['status'] == 'recovered'
    with pytest.raises(RegistryConflict):
        ingest_one(service, kb_id='a', path=path, action='insert')
    path.write_bytes(b'# changed')
    updated = ingest_one(service, kb_id='a', path=path, action='update')
    assert updated['status'] == 'updated' and updated['version_id'] != one['version_id']
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions WHERE kb_id=?', ('a',)).fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 1
        assert [tuple(row) for row in db.execute('SELECT * FROM kb_heads')] == heads
    assert parse_one(service, document=selected[0])['status'] == 'extended'
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 2
        assert db.execute('SELECT count(*) FROM document_versions WHERE kb_id=?', ('b',)).fetchone()[0] == 1
    def changed_config(parser, snapshot):
        return replace(original(parser, snapshot), config_fingerprint='a' * 64)
    monkeypatch.setattr(LocalTextParser, 'parse', changed_config)
    assert parse_one(service, document=selected[0])['status'] == 'extended'
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM processing_revisions').fetchone()[0] == 3


def test_parse_failure_preserves_source_and_recovers(tmp_path_factory, monkeypatch):
    root, registry, store, service = platform(tmp_path_factory, 'i')
    path = root / 'a.md'
    path.write_bytes(b'# valid')
    assert ingest_one(service, kb_id='a', path=path, action='insert')['status'] == 'created'
    document = select_documents(service, 'a')[0]
    original = LocalTextParser.parse
    def fail(*args):
        raise ValueError('synthetic parser failure')
    monkeypatch.setattr(LocalTextParser, 'parse', fail)
    with pytest.raises(ValueError, match='synthetic'):
        parse_one(service, document=document)
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM derived_assets').fetchone()[0] == 0
    monkeypatch.setattr(LocalTextParser, 'parse', original)
    path.unlink()
    assert parse_one(service, document=document)['status'] == 'extended'


def test_selection_and_delete_fail_closed(tmp_path, monkeypatch, capsys):
    import agentic_rag.ingestion.c_intake as intake
    (tmp_path / 'a.md').write_bytes(b'alpha')
    (tmp_path / 'b.md').write_bytes(b'beta')
    assert len(find_inputs([str(tmp_path / '*.md'), str(tmp_path / 'a.md')])) == 2
    with pytest.raises(ValueError):
        find_inputs([str(tmp_path / '*.pdf')])
    monkeypatch.setattr(sys, 'argv', ['c_intake', 'delete', '--kb', 'a', '--file', 'a.md'])
    assert intake.main() == 1
    assert 'not_implemented' in capsys.readouterr().out


def test_registry_name_glob_and_ambiguity(tmp_path_factory):
    from agentic_rag.domain.contracts import Document
    from agentic_rag.registry import RegistryNotFound
    root, registry, store, service = platform(tmp_path_factory, 'q')
    first, second = root / 'a.md', root / 'b.md'
    first.write_bytes(b'# a')
    second.write_bytes(b'# b')
    ingest_one(service, kb_id='a', path=first, action='insert')
    ingest_one(service, kb_id='a', path=second, action='insert')
    assert [d.source_locator for d in select_documents(service, 'a', ['*.md', 'a.md'])] == ['a.md', 'b.md']
    with pytest.raises(RegistryNotFound):
        select_documents(service, 'a', ['missing.md'])
    with registry.transaction() as repo:
        repo.create_document(Document(kb_id='a', document_id='other', source_locator='nested/a.md'))
    with pytest.raises(RegistryConflict):
        select_documents(service, 'a', ['a.md'])
