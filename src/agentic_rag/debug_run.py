"""Invocation-local diagnostic identity; no filesystem or service side effects."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from datetime import datetime, timezone
import hashlib
import os
import re
import subprocess
import threading
import uuid

DEBUG_ROOT = 'output/debug'
_current = ContextVar('agentic_rag_debug_run', default=None)


class DebugRun:
    def __init__(self):
        self.run_id = 'run_' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S') + '_' + uuid.uuid4().hex
        self.diagnostic_id = 'a52-' + uuid.uuid4().hex
        self.writers = {}
        self.lock = threading.RLock()
        self._user_directory = None

    @property
    def user_directory(self):
        if self._user_directory is None:
            if os.name == 'nt':
                identity = subprocess.check_output(['whoami','/user','/fo','csv','/nh'],text=True,timeout=10)
                identity = re.search(r'S-1-5-(?:\d+-)*\d+',identity).group(0)
            else:
                identity = str(os.getuid())
            self._user_directory = 'user_' + hashlib.sha256(identity.encode()).hexdigest()[:20]
        return self._user_directory


def current_run():
    return _current.get()


@contextmanager
def run_scope(run=None):
    token = _current.set(run or DebugRun())
    try:
        yield _current.get()
    finally:
        _current.reset(token)


def diagnostic_run(*, fresh=False):
    def decorate(operation):
        @wraps(operation)
        def wrapped(*args, **kwargs):
            if not fresh and current_run() is not None:
                return operation(*args, **kwargs)
            with run_scope():
                return operation(*args, **kwargs)
        return wrapped
    return decorate
