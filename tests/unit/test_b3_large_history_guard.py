"""Real Registry guard against fabricating committed historical changes."""
import sqlite3

import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.query import QueryApplication
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from test_b3_atomic_v2 import stage
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


def test_committed_history_cannot_be_bulk_cloned_through_pending_writer(wf, tmp_path):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, _ = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'
    head = workflow.pub.get_head('c')
    source = next(row for row in current_snapshot(workflow.pub, 'c').documents if row['source_locator'] == 'index.md')
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    query = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    try:
        assert '[target](target.md)' in query.read_tool.read(source['document_id']).text
    finally:
        query.close()
    with workflow.prep.pending._writer('c', 'synthetic-copy') as (db, repo):
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='c' AND state='committed'").fetchone()[0] == 1
        columns = [row['name'] for row in db.execute('PRAGMA table_info(change_sets)')]
        expressions = ["'synthetic-copy'" if col == 'change_set_id' else
                       "'synthetic-copy-operation'" if col == 'operation_id' else
                       '?' if col in ('base_publication_id', 'base_revision') else col for col in columns]
        with pytest.raises(sqlite3.IntegrityError, match='invalid pending registration'):
            db.execute('INSERT INTO change_sets (' + ','.join(columns) + ') SELECT '
                       + ','.join(expressions) + ' FROM change_sets WHERE kb_id=? AND change_set_id=?',
                       (head.active_publication_id, head.revision, 'c', cs))
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='c' AND state='committed'").fetchone()[0] == 1
        assert repo.get_head('c') == head
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
