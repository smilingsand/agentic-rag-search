"""Effective collection semantics; only synthetic local M1/M2 and fake indexes."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest
from agentic_rag.domain.contracts import Document, VersionRef
from agentic_rag.ingestion.c_admin import ingest_one, parse_one, select_documents
from agentic_rag.ingestion.source_identity import audit_source_identity
from agentic_rag.indexing.full_kb_candidate import collect_full_kb, prepare_full_kb_candidate
from agentic_rag.kb_workflow import publish_offline
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.withdrawals import withdrawn_ids
from test_kb_workflow_m2 import platform, offline, add, definition_generation


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import socket
    def forbidden(*args, **kwargs):
        raise AssertionError('Real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)


@pytest.fixture
def collection(platform):
    add(platform, 'c', 'a')
    add(platform, 'c', 'b')
    add(platform, 'other', 'a')
    service, backend = offline(platform)
    number = 0
    def prepare(exclude=None):
        nonlocal number
        number += 1
        definition, generation = definition_generation('c', number)
        head = service.get_head('c')
        manifest = prepare_full_kb_candidate(service, definition=definition, generation=generation,
            publication_id=f'p{number}', expected_head=head, delete_document_id=exclude)
        return manifest, head
    def ready(manifest):
        backend.build(manifest)
        service.validate('c', manifest.publication_id)
    def publish(exclude=None):
        manifest, head = prepare(exclude)
        ready(manifest)
        result = publish_offline(service, kb_id='c', publication_id=manifest.publication_id,
                                 operation_id='activate-' + manifest.publication_id, expected_head=head)
        assert result.status == 'activated'
        return manifest
    initial = publish()
    return SimpleNamespace(p=platform, service=service, backend=backend, prepare=prepare, ready=ready,
                           publish=publish, initial=initial)


@pytest.fixture
def deleted(collection):
    collection.publish('a')
    return collection


def test_effective_names_leave_history_and_other_kbs_intact(deleted):
    s = deleted
    p = s.p
    with p.registry.transaction() as repo:
        assert {d.document_id for d in repo.list_documents('c')} == {'a', 'b'}
        assert {d.document_id for d in repo.list_effective_documents('c')} == {'b'}
        assert {d.document_id for d in repo.list_effective_documents('other')} == {'a'}
        old = repo.get_document('c', 'a')
        new = Document(kb_id='c', document_id='replacement', source_locator='a.md')
        assert audit_source_identity(repo, new) == 'unbound'
        repo.create_document(new)
        assert audit_source_identity(repo, new) == 'existing'
        for operation in (lambda: repo.create_document(old), lambda: audit_source_identity(repo, old)):
            with pytest.raises(RegistryConflict, match='use insert'):
                operation()
        with pytest.raises(RegistryConflict):
            repo.create_document(Document(kb_id='c', document_id='duplicate', source_locator='A.md'))
        assert repo.get_document('c', 'a') == old
    assert select_documents(p, 'c', ['a.md']) == [new]
    with pytest.raises(RegistryConflict, match='use insert'):
        parse_one(p, document=old)
    with pytest.raises(RegistryConflict, match='use insert'):
        p.register_document_source(old, 'forged-new-version', b'# Must not attach to deleted identity')
    assert s.service.get_manifest('c', 'p1') == s.initial
    assert p.read_registered_source(VersionRef(kb_id='c', document_id='a', version_id='v1')) == b'# a v1'


def test_same_content_insert_gets_independent_identity_and_chain(deleted):
    s = deleted
    p = s.p
    source = p.registry.path.parent / 'a.md'
    source.write_bytes(b'# a v1')
    row = ingest_one(p, kb_id='c', path=source, action='insert', include_identity=True)
    assert row['_document_id'] != 'a'
    new = select_documents(p, 'c', ['a.md'])[0]
    parse_one(p, document=new)
    with p.registry.transaction() as repo:
        refs = repo._db.execute('SELECT previous_version_id,source_asset_id FROM document_versions WHERE kb_id=? AND document_id=?',
                               ('c', new.document_id)).fetchall()
        assert len(refs) == 1 and refs[0]['previous_version_id'] is None
        old = repo.get_document_version(VersionRef(kb_id='c', document_id='a', version_id='v1'))
        # Content-addressed bytes may be shared; logical version chains may not.
        assert refs[0]['source_asset_id'] == old.source_asset.asset_id
    assert {item.version.document_id for item in collect_full_kb(s.service, 'c')} == {'b', new.document_id}
    assert s.service.get_head('c').active_publication_id == 'p2'  # New insert is not yet published.
    source.write_bytes(b'# Changed replacement')
    updated = ingest_one(p, kb_id='c', path=source, action='update', include_identity=True)
    assert updated['_document_id'] == new.document_id
    with p.registry.connection() as db:
        assert db.execute('SELECT count(*) FROM document_versions WHERE kb_id=? AND document_id=?', ('c','a')).fetchone()[0] == 1
        assert db.execute('SELECT previous_version_id FROM document_versions WHERE kb_id=? AND document_id=? AND version_id=?',
                          ('c',new.document_id,updated['version_id'])).fetchone()[0] == row['version_id']


def test_concurrent_same_name_insert_has_one_effective_owner(deleted, monkeypatch):
    s = deleted
    p = s.p
    files = []
    for i in range(2):
        folder = p.registry.path.parent / f'in{i}'
        folder.mkdir()
        path = folder / 'a.md'
        path.write_bytes(f'# Concurrent replacement {i}'.encode())
        files.append(path)
    barrier = Barrier(2)
    original = p.register_document_source
    def race(*args, **kwargs):
        barrier.wait(timeout=15)
        return original(*args, **kwargs)
    monkeypatch.setattr(p, 'register_document_source', race)
    def attempt(path):
        try:
            return ingest_one(p, kb_id='c', path=path, action='insert', include_identity=True)
        except RegistryConflict as exc:
            return exc
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt, files))
    assert sum(isinstance(r, dict) for r in results) == 1
    assert sum(isinstance(r, RegistryConflict) for r in results) == 1
    with p.registry.transaction() as repo:
        owners = [d for d in repo.list_effective_documents('c') if d.source_locator == 'a.md']
        assert len(owners) == 1 and owners[0].document_id != 'a'
        assert len(repo.list_documents('c')) == 3


def test_pending_or_rolled_back_delete_does_not_release_name(collection):
    from agentic_rag.domain.contracts import ActivationRequest
    s = collection
    manifest, head = s.prepare('a')
    source = s.p.registry.path.parent / 'a.md'
    source.write_bytes(b'# Name remains reserved')
    for check in range(2):
        with s.p.registry.transaction() as repo:
            assert not withdrawn_ids(repo._db, 'c')
            assert {d.document_id for d in repo.list_effective_documents('c')} == {'a', 'b'}
        with pytest.raises(RegistryConflict):
            ingest_one(s.p, kb_id='c', path=source, action='insert')
        if check == 0:
            s.ready(manifest)
            request = ActivationRequest(kb_id='c', candidate_publication_id=manifest.publication_id,
                operation_id='rollback', expected_publication_id=head.active_publication_id, expected_revision=head.revision)
            def fault(stage):
                if stage == 'after_head':
                    raise RuntimeError('Synthetic rollback')
            with pytest.raises(RuntimeError):
                s.service.activate(request, require_full_kb=True, _fault=fault)
            assert s.service.get_head('c') == head


def test_stale_update_does_not_attach_to_reinserted_name(collection, monkeypatch):
    s = collection
    p = s.p
    source = p.registry.path.parent / 'a.md'
    source.write_bytes(b'# Old update captured before delete')
    original = p.register_document_source
    with p.registry.transaction() as repo:
        old = repo.get_document('c', 'a')
    def interleave(*args, **kwargs):
        monkeypatch.setattr(p, 'register_document_source', original)
        s.publish('a')
        source.write_bytes(b'# Fresh replacement')
        ingest_one(p, kb_id='c', path=source, action='insert')
        return original(*args, **kwargs)
    monkeypatch.setattr(p, 'register_document_source', interleave)
    with pytest.raises(RegistryConflict, match='use insert'):
        ingest_one(p, kb_id='c', path=source, action='update')
    new = select_documents(p, 'c', ['a.md'])[0]
    assert new.document_id != 'a'
    with pytest.raises(RegistryConflict):
        parse_one(p, document=old)
    with p.registry.transaction() as repo:
        versions = repo._db.execute('SELECT version_id,previous_version_id FROM document_versions WHERE kb_id=? AND document_id=?',
                                   ('c', new.document_id)).fetchall()
        assert len(versions) == 1 and versions[0]['previous_version_id'] is None
        ref = VersionRef(kb_id='c', document_id=new.document_id, version_id=versions[0]['version_id'])
        assert repo._db.execute('SELECT count(*) FROM document_versions WHERE kb_id=? AND document_id=?', ('c','a')).fetchone()[0] == 1
    assert p.read_registered_source(ref) == b'# Fresh replacement'


def test_inflight_parse_cannot_write_to_old_or_replacement_identity(collection, monkeypatch):
    from agentic_rag.ingestion.parsers import LocalTextParser
    s = collection
    p = s.p
    with p.registry.transaction() as repo:
        old = repo.get_document('c', 'a')
    original = LocalTextParser.parse
    source = p.registry.path.parent / 'a.md'
    def interleave(parser, snapshot):
        monkeypatch.setattr(LocalTextParser, 'parse', original)
        s.publish('a')
        source.write_bytes(b'# Replacement while old parser runs')
        ingest_one(p, kb_id='c', path=source, action='insert')
        return original(parser, snapshot)
    monkeypatch.setattr(LocalTextParser, 'parse', interleave)
    with pytest.raises(RegistryConflict, match='use insert'):
        parse_one(p, document=old)
    new = select_documents(p, 'c', ['a.md'])[0]
    with p.registry.transaction() as repo:
        assert new.document_id != old.document_id
        assert repo._db.execute('SELECT count(*) FROM processing_revisions WHERE kb_id=? AND document_id=?',
                               ('c',new.document_id)).fetchone()[0] == 0
        assert repo._db.execute('SELECT count(*) FROM processing_revisions WHERE kb_id=? AND document_id=?',
                               ('c',old.document_id)).fetchone()[0] == 1
