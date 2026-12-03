"""Session metadata on the official Registry; transactions belong to the service."""
import hmac

from agentic_rag.domain.contracts import KBScopeViolation
from agentic_rag.sessions.contracts import SessionSnapshot, SessionConflict
from .publications import PublicationRepositories


class SessionRepositories(PublicationRepositories):
    _TABLES = PublicationRepositories._TABLES | frozenset({'query_sessions', 'session_operations'})

    def session(self, kb_id, session_id, token_sha256):
        row = self._find('query_sessions', dict(session_id=session_id))
        if row is None or row['kb_id'] != kb_id or not hmac.compare_digest(row['token_sha256'], token_sha256):
            raise KBScopeViolation('Unknown Session or invalid KB/Lease credential')
        return row

    @staticmethod
    def snapshot(row):
        return SessionSnapshot(**{k: row[k] for k in SessionSnapshot.model_fields})

    def transition(self, row, state, *, expires_at=None):
        changed = self._db.execute('UPDATE query_sessions SET state=?,expires_at=?,revision=revision+1 '
                         'WHERE session_id=? AND revision=?',
                         (state, row['expires_at'] if expires_at is None else expires_at,
                          row['session_id'], row['revision']))
        if changed.rowcount != 1:
            raise SessionConflict('Lease revision changed during transaction')
        return self._get('query_sessions', dict(session_id=row['session_id']))
