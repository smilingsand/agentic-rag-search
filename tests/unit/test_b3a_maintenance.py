"""Isolated single-owner maintenance and publication integration."""
import pytest
from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from tests.support.legacy_kb_admin import main
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.query import QueryApplication
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.registry import session_maintenance
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from agentic_rag.sessions.contracts import SessionConflict
from test_b3_atomic_v2 import stage
from test_b3_candidate_links import ready
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


def test_single_owner_drain_publish_and_reopen(wf, tmp_path, capsys, monkeypatch):
    other = tmp_path / 'other.md'
    other.write_text('# other', encoding='utf-8')
    assert main(['insert', '--kb', 'other', '--file', str(other)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    flow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, target = stage(flow.prep, 'c', tmp_path / 'site')
    pin = flow.prepare('c', cs, build_candidate_spec(flow.prep, 'c', cs))
    flow.build(pin)
    assert flow.publish(pin).status == 'activated'
    sessions = SessionService.for_offline_tests(flow.pub.registry, flow.pub.store, flow.backend)
    token = 'x' * 40
    session = sessions.create_session('c', operation_id='original', token=token)
    other_session = sessions.create_session('other', operation_id='other-session', token=token)
    scope = sessions.resolve_session('c', session.session_id, token=token)
    with pytest.raises(ValueError, match='single-owner'):
        sessions.begin_maintenance('c')
    with pytest.raises(StaleQuerySession):
        with sessions._query_operation('c', scope, token=token):
            assert sessions.begin_maintenance('c', single_owner=True) is False
            with pytest.raises(SessionConflict, match='drained'):
                sessions.end_maintenance('c', single_owner=True)
            with pytest.raises(RegistrySchemaError, match='maintenance'):
                sessions.create_session('c', operation_id='blocked', token=token)
            with pytest.raises(RegistrySchemaError, match='draining'):
                with flow.prep.pending._writer('c', 'not-ready'):
                    pass
            assert sessions.resolve_session('other', other_session.session_id, token=token).kb_id == 'other'
    other_doc = current_snapshot(flow.pub, 'other').documents[0]['document_id']
    other_query = QueryApplication(sessions, kb_id='other', session_id=other_session.session_id, token=token)
    assert '# other' in other_query.execute({'action': 'read', 'document_id': other_doc}).text
    assert sessions.begin_maintenance('c', single_owner=True) is True
    old = current_snapshot(flow.pub, 'c')
    row = next(r for r in old.documents if r['source_locator'] == 'target.md')
    target.write_text('# maintained', encoding='utf-8')
    cs2 = flow.prep.pending.register('c', expected_head=old.head, source_root=target.parent, changes=[{
        'action':'update', 'name':target.name, 'source_sha256':digest(target.read_bytes()),
        'processing_profile':'markdown', 'expected':{'version':{'kb_id':'c','document_id':row['document_id'],
        'version_id':row['version_id']}, 'revision_id':row['revision_id']}}])
    flow.prep.enable('c', cs2)
    ready(flow.prep, cs2, target.name, target)
    pin2 = flow.prepare('c', cs2, build_candidate_spec(flow.prep, 'c', cs2))
    flow.build(pin2)
    assert flow.publish(pin2).status == 'activated'
    with pytest.raises(RegistrySchemaError, match='maintenance'):
        sessions.create_session('c', operation_id='still-blocked', token=token)
    sessions.end_maintenance('c', single_owner=True)
    sessions.end_maintenance('c', single_owner=True)
    assert sessions.create_session('c', operation_id='after', token=token).state == 'active'
    assert sessions.get_session('c', session.session_id, token=token).state == 'revoked'
    with pytest.raises(RuntimeError, match='synthetic failure'):
        with sessions.maintenance('c', single_owner=True):
            raise RuntimeError('synthetic failure')
    assert sessions.create_session('c', operation_id='after-error', token=token).state == 'active'
    with flow.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DROP TRIGGER b3_maintenance_delete')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            session_maintenance.require_open(db, 'c')
        db.rollback()
        session_maintenance.verify(db)
    assert sessions.begin_maintenance('c', single_owner=True) is True
    del sessions
    resumed = SessionService.for_offline_tests(flow.pub.registry, flow.pub.store, flow.backend)
    with pytest.raises(RegistrySchemaError, match='maintenance'):
        resumed.create_session('c', operation_id='after-restart', token=token)
    original_owner = session_maintenance._PROCESS_OWNER
    monkeypatch.setattr(session_maintenance, '_PROCESS_OWNER', 'synthetic-restarted-process')
    with pytest.raises(RegistrySchemaError, match='draining'):
        with flow.prep.pending._writer('c', 'restart-not-ready'):
            pass
    with pytest.raises(RegistrySchemaError, match='another process'):
        resumed.begin_maintenance('c', single_owner=True)
    with pytest.raises(RegistrySchemaError, match='another process'):
        resumed.end_maintenance('c', single_owner=True)
    monkeypatch.setattr(session_maintenance, '_PROCESS_OWNER', original_owner)
    resumed.end_maintenance('c', single_owner=True)
    assert resumed.create_session('c', operation_id='reopened', token=token).state == 'active'


def test_maintenance_context_v2_insert_update_delete_and_query(wf, tmp_path, capsys):
    other = tmp_path / 'other.md'
    other.write_text('# independent', encoding='utf-8')
    assert main(['insert', '--kb', 'other', '--file', str(other)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    flow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, source, target = stage(flow.prep, 'c', tmp_path / 'site')
    first = flow.prepare('c', cs, build_candidate_spec(flow.prep, 'c', cs))
    flow.build(first)
    assert flow.publish(first).status == 'activated'
    old_manifest = flow.pub.get_manifest('c', first.target.publication_id)
    sessions = SessionService.for_offline_tests(flow.pub.registry, flow.pub.store, flow.backend)
    old_query = QueryApplication.open(sessions, kb_id='c')
    other_query = QueryApplication.open(sessions, kb_id='other')
    other_id = current_snapshot(flow.pub, 'other').documents[0]['document_id']

    def publish(change, path=None):
        head = flow.pub.get_head('c')
        batch = flow.prep.pending.register('c', expected_head=head,
                                           source_root=source.parent if path is not None else None,
                                           changes=[change])
        flow.prep.enable('c', batch)
        item = flow.prep.work_item('c', batch, change['name'])
        if path is not None:
            item = flow.prep.capture_source(item, path)
        flow.prep.parse_item(item)
        pin = flow.prepare('c', batch, build_candidate_spec(flow.prep, 'c', batch))
        manifest = flow.pub.get_manifest('c', pin.target.publication_id)
        assert manifest.format == 'arp-publication-v2'
        assert flow.pub.get_head('c') == head
        flow.build(pin)
        assert flow.pub.get_head('c') == head
        assert flow.publish(pin).status == 'activated'
        return manifest

    with sessions.maintenance('c', single_owner=True):
        with pytest.raises(SessionConflict, match='context is still active'):
            sessions.end_maintenance('c', single_owner=True)
        with pytest.raises(SessionConflict, match='context is still active'):
            with sessions.maintenance('c', single_owner=True):
                pass
        assert old_query.status().state == 'revoked'
        with pytest.raises(RegistrySchemaError, match='maintenance'):
            QueryApplication.open(sessions, kb_id='c')
        assert '# independent' in other_query.execute({'action':'read','document_id':other_id}).text
        nested = source.parent / 'nested'
        nested.mkdir()
        leaf = nested / 'leaf.md'
        leaf.write_text('# leaf', encoding='utf-8')
        publish({'action':'insert', 'name':'nested/leaf.md', 'source_sha256':digest(leaf.read_bytes()),
                 'processing_profile':'markdown'}, leaf)
        row = next(r for r in current_snapshot(flow.pub, 'c').documents if r['source_locator'] == 'target.md')
        target.write_text('# changed target', encoding='utf-8')
        expected = {'version': {'kb_id':'c', 'document_id':row['document_id'], 'version_id':row['version_id']},
                    'revision_id':row['revision_id']}
        updated = publish({'action':'update', 'name':'target.md', 'source_sha256':digest(target.read_bytes()),
                           'processing_profile':'markdown', 'expected':expected}, target)
        assert next(r for r in updated.relations if r.href == 'target.md').target_source_sha256 == digest(target.read_bytes())
        row = next(r for r in current_snapshot(flow.pub, 'c').documents if r['source_locator'] == 'target.md')
        expected = {'version': {'kb_id':'c', 'document_id':row['document_id'], 'version_id':row['version_id']},
                    'revision_id':row['revision_id']}
        deleted = publish({'action':'delete', 'name':'target.md', 'expected':expected})
        assert next(r for r in deleted.relations if r.href == 'target.md').status == 'missing'
        assert flow.pub.get_manifest('c', old_manifest.publication_id) == old_manifest
    new_query = QueryApplication.open(sessions, kb_id='c')
    source_id = next(r for r in current_snapshot(flow.pub, 'c').documents if r['source_locator'] == 'index.md')['document_id']
    assert '[target](target.md)' in new_query.execute({'action':'read','document_id':source_id}).text
    assert old_query.status().state == 'revoked'
    new_query.close()
    other_query.close()
