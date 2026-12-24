"""Explicit Registry creation and short, composable SQLite transactions."""
from contextlib import contextmanager
from pathlib import Path
import sqlite3

from agentic_rag.config import ConfigurationError, checked_local_path, lstat_or_none
from agentic_rag.storage_paths import PROJECT_ROOT, DEFAULT_ROOT, LEGACY_ROOT
from . import migrations

DEFAULT_PATH = DEFAULT_ROOT / 'registry.sqlite3'
LEGACY_PATH = LEGACY_ROOT / 'registry.sqlite3'


class Registry:
    def __init__(self, path: Path | None = None, *, busy_timeout_ms: int = 3000):
        self.path = DEFAULT_PATH if path is None else Path(path)
        if not self.path.is_absolute():
            self.path = PROJECT_ROOT / self.path
        self._check_path()
        if type(busy_timeout_ms) is not int or not 1 <= busy_timeout_ms <= 10000:
            raise ValueError('Registry busy timeout must be 1..10000 integer milliseconds')
        self.busy_timeout_ms = busy_timeout_ms

    def _check_path(self):
        checked_local_path(PROJECT_ROOT, self.path,
                           None if self.path in (DEFAULT_PATH, LEGACY_PATH) else PROJECT_ROOT / 'codex')
        if self.path.name != 'registry.sqlite3':
            raise ConfigurationError('Registry filename must be registry.sqlite3')
        for candidate in (self.path, *(Path(str(self.path) + suffix) for suffix in ('-journal', '-wal', '-shm'))):
            info = lstat_or_none(candidate)  # the shared parent directories were checked above
            if info is None:
                continue
            if getattr(info, 'st_file_attributes', 0) & 0x400:
                raise ConfigurationError('Project path cannot contain links')
            if info.st_nlink != 1:
                raise ConfigurationError('Registry files must not be hard-linked')

    @contextmanager
    def connection(self, *, _initializing: bool = False):
        """Low-level access to an existing file, never implicit initialization."""
        self._check_path()
        from .instance_lock import require
        require(self.path.parent)
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True,
                             isolation_level=None, timeout=self.busy_timeout_ms / 1000)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute(f'PRAGMA busy_timeout={self.busy_timeout_ms}')
            if db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
                raise RuntimeError('SQLite foreign keys could not be enabled')
            if db.execute('PRAGMA busy_timeout').fetchone()[0] != self.busy_timeout_ms:
                raise RuntimeError('SQLite busy timeout could not be enabled')
            if not _initializing:
                migrations.check_current(db)
            yield db
        finally:
            try:
                if db.in_transaction:
                    db.rollback()
            finally:
                db.close()

    def initialize(self):
        """Explicitly create/migrate Registry. Production-path use needs authorization.

        A failed first migration leaves a new empty file; retry is safe. Existing
        databases are never deleted, truncated or automatically rebuilt.
        """
        self._check_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self.path.open('xb'):
                pass
        except FileExistsError:
            pass
        with self.connection(_initializing=True) as db:
            migrations.migrate(db)

    @contextmanager
    def transaction(self):
        """All repository calls share one commit/rollback boundary for M1-C.

        Returned models inside the context are pending until the context exits.
        Do not manually commit or perform file/network processing in this block.
        """
        from .repositories import CoreRepositories
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            migrations.check_current(db)  # recheck after locking against concurrent migration
            yield CoreRepositories(db)
            db.commit()
