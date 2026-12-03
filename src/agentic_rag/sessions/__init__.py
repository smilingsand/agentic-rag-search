"""Pinned Session lifecycle; no real search/query capability yet."""
from .contracts import PinnedQueryScope, SessionConflict, SessionSnapshot

__all__ = ['PinnedQueryScope', 'SessionConflict', 'SessionSnapshot', 'SessionService']


def __getattr__(name):
    # Avoid repository/service import cycles when metadata helpers are used alone.
    if name == 'SessionService':
        from .service import SessionService
        return SessionService
    raise AttributeError(name)
