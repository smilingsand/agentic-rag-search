"""Evidence for the existing session-revocation and drain boundary."""
import pytest

from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from tests.support.legacy_kb_admin import main
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.sessions import SessionService
from test_b3_atomic_v2 import stage
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


def test_revocation_does_not_prove_cross_instance_operations_drained(wf, tmp_path, capsys):
    other = tmp_path / 'other.md'
    other.write_text('# other KB', encoding='utf-8')
    assert main(['insert', '--kb', 'other', '--file', str(other)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'
    owner = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    observer = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    token = 'x' * 40
    first = owner.create_session('c', operation_id='scope-c', token=token)
    second = observer.create_session('other', operation_id='scope-other', token=token)
    scope = owner.resolve_session('c', first.session_id, token=token)
    with pytest.raises(StaleQuerySession):
        with owner._query_operation('c', scope, token=token):
            assert len(owner._active_query_operations) == 1
            assert not observer._active_query_operations
            with workflow.pub.registry.connection() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute("UPDATE query_sessions SET state='revoked',revision=revision+1 WHERE kb_id=? AND session_id=? AND state='active'", ('c', first.session_id))
                db.commit()
            assert len(owner._active_query_operations) == 1
            assert observer.resolve_session('other', second.session_id, token=token).kb_id == 'other'
    assert not owner._active_query_operations