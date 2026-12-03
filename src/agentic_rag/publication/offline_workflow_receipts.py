"""Explicit isolated offline workflow receipts; M2 remains authoritative."""
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from agentic_rag.config import checked_local_path
from agentic_rag.publication import PublicationService
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry.db import PROJECT_ROOT
from agentic_rag.indexing.full_kb_candidate import assert_candidate_current

APP_ID = 0x41525731
VERSION = 1


class OfflineReceiptError(ValueError):
    pass


class OfflineWorkflowReceipts:
    """Explicit codex-only receipt DB; it cannot issue READY evidence."""
    def __init__(self, path):
        self.path = Path(path)
        if not self.path.is_absolute() or self.path.name != 'workflow.sqlite3':
            raise OfflineReceiptError('Expected absolute isolated workflow.sqlite3')
        self._check_path()

    def _check_path(self):
        codex = PROJECT_ROOT / 'codex'
        for path in (self.path, *(Path(str(self.path) + suffix) for suffix in ('-journal', '-wal', '-shm'))):
            checked_local_path(codex, path)
            if any(path.is_relative_to(codex / name) for name in ('m3k', 'm3_a')):
                raise OfflineReceiptError('Protected existing data path')
            if path.exists() and path.stat().st_nlink != 1:
                raise OfflineReceiptError('Hard-linked receipt database is forbidden')

    def initialize_new(self):
        self._check_path()
        if not self.path.parent.is_dir():
            raise OfflineReceiptError('Isolated parent directory must exist')
        with self.path.open('xb'):
            pass
        with closing(self._connect(initializing=True)) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""CREATE TABLE workflow_receipts (
                workflow_id TEXT PRIMARY KEY, kb_id TEXT NOT NULL,
                action TEXT NOT NULL CHECK(action IN ('insert','update')),
                publication_id TEXT NOT NULL, generation_id TEXT NOT NULL, physical_index_name TEXT NOT NULL,
                manifest_sha256 TEXT NOT NULL, definition_sha256 TEXT NOT NULL, namespace TEXT NOT NULL,
                expected_publication_id TEXT, expected_revision INTEGER NOT NULL CHECK(expected_revision>=0),
                operation_id TEXT NOT NULL UNIQUE, stage TEXT NOT NULL CHECK(stage IN ('prepared','ready','published')),
                revision INTEGER NOT NULL CHECK(revision>=0), created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
                UNIQUE(kb_id,publication_id), UNIQUE(kb_id,generation_id))""")
            db.execute(f'PRAGMA application_id={APP_ID}')
            db.execute(f'PRAGMA user_version={VERSION}')
            db.commit()

    def _connect(self, *, initializing=False):
        self._check_path()
        db = sqlite3.connect(self.path.as_uri() + '?mode=rw', uri=True, timeout=3, isolation_level=None)
        db.row_factory = sqlite3.Row
        if not initializing and (db.execute('PRAGMA application_id').fetchone()[0] != APP_ID
                                 or db.execute('PRAGMA user_version').fetchone()[0] != VERSION):
            db.close()
            raise OfflineReceiptError('Unrecognized receipt database')
        return db

    @staticmethod
    def _offline(service):
        if type(service) is not PublicationService or service._mode != 'offline-test':
            raise OfflineReceiptError('Offline-test service required')

    def create(self, service, *, kb_id, publication_id, action):
        self._offline(service)
        if action not in ('insert', 'update'):
            raise OfflineReceiptError('Unsupported action')
        manifest = service.get_manifest(kb_id, publication_id)
        assert_candidate_current(service, manifest)
        head = service.get_head(kb_id)
        if (head.active_publication_id, head.revision) != (manifest.base_publication_id, manifest.base_revision):
            raise OfflineReceiptError('Candidate Head is stale')
        with service.registry.connection() as db:
            env = db.execute('SELECT mode, namespace FROM publication_environment WHERE singleton=1').fetchone()
        if env is None or env['mode'] != 'offline-test':
            raise OfflineReceiptError('Invalid test namespace')
        token = 'wr-' + uuid4().hex
        operation = 'wf-' + digest(canonical({'kb_id': kb_id, 'workflow_id': token}))
        values = (token, kb_id, action, publication_id, manifest.generation.generation_id,
                  manifest.generation.physical_index_name, manifest.sha256,
                  digest(canonical(manifest.definition.model_dump())), env['namespace'],
                  head.active_publication_id, head.revision, operation)
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""INSERT INTO workflow_receipts VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'prepared',0,
                       CAST(strftime('%s','now') AS INTEGER),CAST(strftime('%s','now') AS INTEGER))""", values)
            db.commit()
        return token

    def get(self, *, kb_id, workflow_id):
        with closing(self._connect()) as db:
            row = db.execute('SELECT * FROM workflow_receipts WHERE workflow_id=? AND kb_id=?',
                             (workflow_id, kb_id)).fetchone()
            if row is None:
                raise OfflineReceiptError('No matching scoped workflow')
            return dict(row)

    def _candidate(self, service, row):
        self._offline(service)
        manifest = service.get_manifest(row['kb_id'], row['publication_id'])
        with service.registry.connection() as db:
            env = db.execute('SELECT mode, namespace FROM publication_environment WHERE singleton=1').fetchone()
        if (env is None or env['mode'] != 'offline-test' or env['namespace'] != row['namespace']
                or manifest.generation.generation_id != row['generation_id']
                or manifest.generation.physical_index_name != row['physical_index_name']
                or manifest.sha256 != row['manifest_sha256']
                or digest(canonical(manifest.definition.model_dump())) != row['definition_sha256']
                or manifest.base_publication_id != row['expected_publication_id']
                or manifest.base_revision != row['expected_revision']):
            raise OfflineReceiptError('Pinned M2 candidate identity mismatch')
        return manifest

    def mark_ready(self, service, *, kb_id, workflow_id, expected_revision):
        row = self.get(kb_id=kb_id, workflow_id=workflow_id)
        if row['stage'] != 'prepared' or row['revision'] != expected_revision:
            raise OfflineReceiptError('Stale workflow stage or revision')
        manifest = self._candidate(service, row)
        service.verify_query_publication(kb_id, row['publication_id'])
        assert_candidate_current(service, manifest)
        head = service.get_head(kb_id)
        if (head.active_publication_id, head.revision) != (row['expected_publication_id'], row['expected_revision']):
            raise OfflineReceiptError('Candidate Head changed')
        self._transition(row, 'ready')
        return self.get(kb_id=kb_id, workflow_id=workflow_id)

    def _transition(self, row, stage):
        with closing(self._connect()) as db:
            db.execute('BEGIN IMMEDIATE')
            changed = db.execute("""UPDATE workflow_receipts SET stage=?, revision=revision+1,
                updated_at=CAST(strftime('%s','now') AS INTEGER) WHERE workflow_id=? AND kb_id=? AND stage=? AND revision=?""",
                (stage, row['workflow_id'], row['kb_id'], row['stage'], row['revision']))
            if changed.rowcount != 1:
                raise OfflineReceiptError('Workflow compare-and-swap conflict')
            db.commit()

    def publish(self, service, *, kb_id, workflow_id):
        from agentic_rag.kb_workflow import publish_offline, read_offline_activation_receipt
        from agentic_rag.domain.contracts import KBHead
        row = self.get(kb_id=kb_id, workflow_id=workflow_id)
        self._candidate(service, row)
        if row['stage'] == 'published' or service.get_operation(row['operation_id']) is not None:
            result = read_offline_activation_receipt(service, kb_id=kb_id,
                       publication_id=row['publication_id'], operation_id=row['operation_id'])
        else:
            if row['stage'] != 'ready':
                raise OfflineReceiptError('Workflow is not ready')
            head = KBHead(kb_id=kb_id, active_publication_id=row['expected_publication_id'],
                          revision=row['expected_revision'])
            result = publish_offline(service, kb_id=kb_id, publication_id=row['publication_id'],
                                     operation_id=row['operation_id'], expected_head=head)
        if result.status != 'activated':
            raise OfflineReceiptError('M2 Head CAS conflict')
        if row['stage'] == 'ready':
            self._transition(row, 'published')
        return result
