"""Synthetic Prune review, never a physical-delete acceptance test."""
import hashlib
import json
import sqlite3

import pytest

from agentic_rag.prune_review import main, review_document_prune
from agentic_rag.registry import Registry
from agentic_rag.registry.repositories import RegistryNotFound
from test_effective_collection import collection, deleted
from test_kb_workflow_m2 import platform


@pytest.fixture(autouse=True)
def isolated_only(monkeypatch, tmp_path_factory):
    import socket
    def forbidden(*a, **kw):
        raise AssertionError('Real network forbidden')
    monkeypatch.setattr(socket.socket, 'connect', forbidden)
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    original = Registry._check_path
    root = tmp_path_factory.getbasetemp()
    def checked(registry):
        assert registry.path.is_relative_to(root), 'Real Registry forbidden'
        original(registry)
    monkeypatch.setattr(Registry, '_check_path', checked)


def snapshot(p):
    return {str(f.relative_to(p.registry.path.parent)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in p.registry.path.parent.rglob('*') if f.is_file()}


def review(s, document_id='a', kb_id='c'):
    return review_document_prune(s.p.registry, s.p.store, kb_id=kb_id, document_id=document_id)


def test_legacy_deleted_review_is_repeatable_and_read_only(deleted, monkeypatch):
    s = deleted
    before = snapshot(s.p)
    result = review(s)
    assert result == review(s)
    assert result['collection_deleted'] and not result['current_head_reference']
    assert result['status'] == 'blocked' and not result['executable']
    assert not result['physical_deleted'] and not result['external_references_assessed']
    assert result['counts']['candidate_deletions'] == 1
    assert result['counts']['publication_memberships'] == 1
    assert result['counts']['document_versions'] == 1
    assert result['retained_publications_and_generations'][0]['publication_id'] == 'p1'
    assert 'publication_history_reference' in result['blockers']
    assert snapshot(s.p) == before
    from agentic_rag.assets import AssetStore
    with pytest.raises(ValueError, match='binding'):
        review_document_prune(s.p.registry, AssetStore(s.p.store.root / 'wrong'),
                              kb_id='c', document_id='a')
    # V5 cannot legally remove this published history. Synthetic SQL attempts
    # prove the blocker; they never disable FK or immutable guards.
    with s.p.registry.connection() as db:
        db.execute('BEGIN')
        for table in ('document_versions', 'processing_revisions', 'derived_assets',
                      'retrieval_units', 'publication_entries', 'candidate_deletions'):
            with pytest.raises(sqlite3.IntegrityError, match='immutable'):
                db.execute(f'DELETE FROM {table} WHERE kb_id=? AND document_id=?', ('c', 'a'))
        db.rollback()
    assert snapshot(s.p) == before
    from agentic_rag.ingestion.c_admin import ingest_one
    source = s.p.registry.path.parent / 'a.md'
    source.write_bytes(b'# a v1')
    row = ingest_one(s.p, kb_id='c', path=source, action='insert', include_identity=True)
    assert row['_document_id'] != 'a'
    again = review(s)
    assert again['document_id'] == 'a' and again['collection_deleted']
    assert 'shared_asset_reference' in again['blockers']
    new = review(s, row['_document_id'])
    assert not new['collection_deleted']
    assert 'committed_collection_delete_required' in new['blockers']
    other = review(s, kb_id='other')
    assert not other['collection_deleted'] and not other['retained_publications_and_generations']
    with pytest.raises(RegistryNotFound):
        review(s, kb_id='missing')
    with pytest.raises(RegistryNotFound):
        review(s, document_id='wrong-id')
    monkeypatch.setattr(s.p.store, 'read_asset', lambda *a: pytest.fail('content read'))
    assert review(s) == again


def test_current_pending_rollback_and_multiversion_sharing(collection):
    s = collection
    assert review(s)['current_head_reference']
    manifest, head = s.prepare('a')
    pending = review(s)
    assert not pending['collection_deleted']
    assert pending['counts']['candidate_deletions'] == 1
    s.ready(manifest)
    from agentic_rag.domain.contracts import ActivationRequest
    request = ActivationRequest(kb_id='c', candidate_publication_id=manifest.publication_id,
        operation_id='rollback-review', expected_publication_id=head.active_publication_id,
        expected_revision=head.revision)
    def fault(stage):
        if stage == 'after_head':
            raise RuntimeError('Synthetic interruption')
    with pytest.raises(RuntimeError):
        s.service.activate(request, require_full_kb=True, _fault=fault)
    assert review(s) == pending
    from agentic_rag.domain.contracts import Document
    s.p.register_document_source(Document(kb_id='c', document_id='a', source_locator='a.md'),
        'v2', b'# a v1', previous_version_id='v1')
    s.p.register_document_source(Document(kb_id='c', document_id='shared', source_locator='shared.md'),
        'v1', b'# a v1')
    report = review(s)
    asset = next(a for a in report['retained_assets'] if a['source_version_references'])
    assert asset['source_version_references'] == 3 and asset['other_identity_references'] == 1
    assert report['counts']['document_versions'] == 2
    assert report['counts']['derived_assets'] == 1


def test_old_sessions_remain_blockers_after_close(collection):
    from agentic_rag.sessions.service import SessionService
    s = collection
    sessions = SessionService.for_offline_tests(s.p.registry, s.p.store, s.backend)
    token = 's' * 40
    old = sessions.create_session('c', operation_id='old-review', token=token)
    s.publish('a')
    active = review(s)
    assert active['sessions_by_recorded_state'] == {'active': 1}
    assert 'active_state_session_records' in active['blockers']
    sessions.close_session('c', old.session_id, token=token)
    closed = review(s)
    assert closed['sessions_by_recorded_state'] == {'closed': 1}
    assert 'session_history_reference' in closed['blockers']
    assert 'active_state_session_records' not in closed['blockers']
    assert 'publication_history_reference' in closed['blockers']
    assert s.service.get_manifest('c', 'p1') == s.initial


def test_cli_one_json_blocked_exit_and_actual_ro_connection(deleted, monkeypatch, capsys):
    import agentic_rag.kb_storage as storage
    import agentic_rag.prune_review as module
    s = deleted
    monkeypatch.setattr(storage, '_bootstrap_targets', lambda root: (s.p.registry, s.p.store))
    original = module.sqlite3.connect
    uris = []
    def connect(database, **kwargs):
        uris.append(database)
        assert database.endswith('?mode=ro') and kwargs['uri'] is True
        db = original(database, **kwargs)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("INSERT INTO documents VALUES ('c','illegal','illegal.md',NULL)")
        return db
    monkeypatch.setattr(module.sqlite3, 'connect', connect)
    before = snapshot(s.p)
    assert main(['--kb','c','--document-id','a','--dry-run']) == 1
    out = capsys.readouterr()
    assert not out.err
    assert json.loads(out.out)['summary']['outcome'] == 'blocked'
    assert len(uris) == 1 and snapshot(s.p) == before


@pytest.mark.parametrize('args', [[], ['--kb','c','--document-id','a'],
    ['--kb','c','--name','a.md','--dry-run'],
    ['--kb','c','--document-id','a','--dry-run','--apply']])
def test_cli_rejects_apply_or_ambiguous_identity(args, monkeypatch):
    import agentic_rag.kb_storage as storage
    monkeypatch.setattr(storage, '_bootstrap_targets', lambda *a: pytest.fail('must reject before storage'))
    with pytest.raises(SystemExit) as exc:
        main(args)
    assert exc.value.code == 2


def test_missing_registry_is_not_created(tmp_path):
    from agentic_rag.assets import AssetStore
    registry = Registry(tmp_path / 'registry.sqlite3')
    store = AssetStore(tmp_path)
    with pytest.raises(sqlite3.OperationalError):
        review_document_prune(registry, store, kb_id='c', document_id='a')
    assert not list(tmp_path.iterdir())
