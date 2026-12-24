"""One search writes only at its boundaries, yet expiry, close and revocation bite at once."""
import pytest

from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.publication.manifest import InvalidManifest, PublicationManifest
from agentic_rag.sessions.service import SessionService
from agentic_rag.tools.errors import SearchToolError
from test_failure_recovery import kb  # noqa: F401
from test_index_schema_upgrade import query_uses_the_same_fake_cluster  # noqa: F401
from test_default_production_cli import default_cli  # noqa: F401
from test_m2_a_publication import forbid_network  # noqa: F401
from test_r2a8_production_pending import http_state  # noqa: F401
from test_r2a8_production_registry import production  # noqa: F401


@pytest.fixture
def app(kb):  # noqa: F811
    paths = [kb.write(f'{n}.md', f'# alpha{" beta" if n else ""} {n}') for n in range(4)]
    assert kb.insert(*paths)['status'] == 'activated'
    app = kb.open()
    yield app
    app.close()


def test_writes_do_not_grow_with_hits(app, monkeypatch):
    writes, original = [], SessionService._transaction
    monkeypatch.setattr(SessionService, '_transaction', lambda self: (writes.append(1), original(self))[1])
    counts = []
    for query, hits in (('gamma', 0), ('beta', 3), ('alpha', 4)):
        writes.clear()
        found = app.execute({'action': 'search', 'query': query, 'top_k': 5})
        assert len(found.results) == hits
        counts.append(len(writes))
    assert counts == [2, 2, 2]  # entry and exit


def row(kb, app):  # noqa: F811
    with kb.pub.registry.connection() as db:
        return dict(db.execute('SELECT * FROM query_sessions WHERE session_id=?', (app._session_id,)).fetchone())


@pytest.mark.parametrize('change', ['expire', 'close', 'rollback', 'disable'])
def test_lease_change_during_an_operation_is_seen_by_the_next_check(kb, app, change):  # noqa: F811
    sessions, clock = app.repository._sessions, app.repository._sessions._clock
    from datetime import timedelta
    with pytest.raises(StaleQuerySession):
        with app.repository.query_operation():
            app.repository.validate_access()
            if change == 'expire':
                sessions._clock = lambda: clock() + timedelta(hours=2)
            elif change == 'rollback':
                sessions._clock = lambda: clock() - timedelta(seconds=30)
            elif change == 'close':
                other = SessionService(kb.pub.registry, kb.pub.store)
                other._publication = sessions._publication
                other.close_session('demo', app._session_id, token=app.repository._token)
            else:
                with kb.pub.registry.connection() as db:
                    db.execute("UPDATE knowledge_bases SET status='disabled' WHERE kb_id='demo'")
            with pytest.raises(Exception):
                app.repository.validate_access()
            state = row(kb, app)['state']
            assert state == {'expire': 'expired', 'close': 'closed', 'rollback': 'revoked', 'disable': 'revoked'}[change]
    sessions._clock = clock


def test_rollback_after_an_unrecorded_check_is_still_a_rollback(kb, app):  # noqa: F811
    """A read-only check remembers the clock it saw, although it did not store it."""
    from datetime import timedelta
    sessions, clock = app.repository._sessions, app.repository._sessions._clock
    with pytest.raises(StaleQuerySession):
        with app.repository.query_operation():
            sessions._clock = lambda: clock() + timedelta(seconds=60)
            app.repository.validate_access()
            sessions._clock = clock
            with pytest.raises(Exception):
                app.repository.validate_access()
            assert row(kb, app)['state'] == 'revoked'


def test_manifest_digest_is_reused_only_for_the_same_object(kb, app, monkeypatch):  # noqa: F811
    manifest = app.repository._sessions._publication._get_manifest_graph('demo', app.repository._scope.publication_id)
    expected = manifest.sha256
    calls, original = [], PublicationManifest.to_bytes
    monkeypatch.setattr(PublicationManifest, 'to_bytes', lambda self: (calls.append(1), original(self))[1])
    assert manifest.sha256 == expected and not calls
    changed = manifest.model_copy(update={'publication_id': 'other'})
    assert changed.sha256 != expected and calls
    calls.clear()
    assert manifest.model_copy().sha256 == expected and calls and manifest == manifest.model_copy()
    with pytest.raises(InvalidManifest):
        manifest.model_copy(update={'entries': manifest.entries + manifest.entries}).sha256
