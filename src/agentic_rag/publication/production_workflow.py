"""Production M2 workflow pins in the Registry; never authorize network writes."""
from uuid import uuid4

from agentic_rag.domain.contracts import ActivationRequest
from agentic_rag.indexing.full_kb_candidate import assert_candidate_current, assert_graph_matches_manifest
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.publication.service import PublicationService


class WorkflowError(ValueError):
    pass


class ProductionWorkflow:
    """Exact token recovery; M2 remains the authority for READY and CAS.

    A 'building' or 'uncertain' record cannot be retried automatically. The
    caller must separately authorize live writes before invoking build_index.
    """
    def __init__(self, service):
        if type(service) is not PublicationService or service._mode != 'production':
            raise WorkflowError('Production PublicationService required')
        self.service = service

    def get(self, *, kb_id, workflow_id):
        with self.service.registry.connection() as db:
            row = db.execute('SELECT * FROM production_workflows WHERE kb_id=? AND workflow_id=?',
                             (kb_id, workflow_id)).fetchone()
            if row is None:
                raise WorkflowError('No workflow for this KB and token')
            return dict(row)

    def create(self, *, kb_id, publication_id, action, cluster_uuid, workflow_id=None):
        if action not in ('insert', 'update', 'delete') or not isinstance(cluster_uuid, str) or cluster_uuid in ('', '_na_', '*'):
            raise WorkflowError('Action and explicit cluster UUID required')
        manifest = self.service.get_manifest(kb_id, publication_id)
        from agentic_rag.registry.withdrawals import candidate_deletions
        with self.service.registry.connection() as db:
            deleting = bool(candidate_deletions(db, kb_id, publication_id))
        if deleting != (action == 'delete'):
            raise WorkflowError('Workflow action does not match candidate deletion')
        assert_candidate_current(self.service, manifest)
        token = workflow_id or 'wr-' + uuid4().hex
        operation = 'wo-' + uuid4().hex
        with self.service._transaction() as repo:
            env = self.service._environment(repo)
            head = repo.get_head(kb_id)
            if (head.active_publication_id, head.revision) != (manifest.base_publication_id, manifest.base_revision):
                raise WorkflowError('Candidate Head changed')
            assert_graph_matches_manifest(repo._db, manifest)
            repo._db.execute('''INSERT INTO production_workflows
                (workflow_id,kb_id,action,publication_id,generation_id,definition_id,physical_index_name,
                 manifest_sha256,namespace,expected_publication_id,expected_revision,cluster_uuid,operation_id,stage)
                 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,'prepared')''',
                (token,kb_id,action,publication_id,manifest.generation.generation_id,
                 manifest.definition.index_definition_id,manifest.generation.physical_index_name,manifest.sha256,
                 env['namespace'],head.active_publication_id,head.revision,cluster_uuid,operation))
        return token

    def create_parsed(self, *, kb_id, publication_id, action):
        """Persist a local candidate receipt without any backend identity or IO.

        The independently versioned receipt table is retained across Registry
        migrations; opening a Registry never migrates it automatically. No receipt is announced
        until its candidate and complete graph have been checked transactionally.
        """
        if action not in ('insert', 'update', 'delete'):
            raise WorkflowError('Unsupported action')
        manifest = self.service.get_manifest(kb_id, publication_id)
        from agentic_rag.registry.withdrawals import candidate_deletions
        with self.service.registry.connection() as db:
            deleting = bool(candidate_deletions(db, kb_id, publication_id))
        if deleting != (action == 'delete'):
            raise WorkflowError('Workflow action does not match candidate deletion')
        assert_candidate_current(self.service, manifest)
        token = 'wr-' + uuid4().hex
        with self.service._transaction() as repo:
            env = self.service._environment(repo)
            head = repo.get_head(kb_id)
            if (head.active_publication_id, head.revision) != (manifest.base_publication_id, manifest.base_revision):
                raise WorkflowError('Candidate Head changed')
            assert_graph_matches_manifest(repo._db, manifest)
            repo._db.execute("""CREATE TABLE IF NOT EXISTS parsed_workflow_receipts_v1 (
                workflow_id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, action TEXT NOT NULL,
                publication_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL, namespace TEXT NOT NULL,
                FOREIGN KEY(kb_id, publication_id) REFERENCES publications(kb_id, publication_id))""")
            repo._db.execute("""CREATE TRIGGER IF NOT EXISTS parsed_workflow_v1_no_update
                BEFORE UPDATE ON parsed_workflow_receipts_v1
                BEGIN SELECT RAISE(ABORT,'parsed workflow receipt is immutable'); END""")
            repo._db.execute("""CREATE TRIGGER IF NOT EXISTS parsed_workflow_v1_no_delete
                BEFORE DELETE ON parsed_workflow_receipts_v1
                BEGIN SELECT RAISE(ABORT,'parsed workflow receipt is immutable'); END""")
            repo._db.execute('INSERT INTO parsed_workflow_receipts_v1 VALUES (?,?,?,?,?,?)',
                (token, kb_id, action, publication_id, manifest.sha256, env['namespace']))
        return token

    def get_parsed(self, *, kb_id, workflow_id):
        with self.service.registry.connection() as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parsed_workflow_receipts_v1'").fetchone():
                raise WorkflowError('No workflow for this KB and token')
            row = db.execute('SELECT * FROM parsed_workflow_receipts_v1 WHERE kb_id=? AND workflow_id=?',
                             (kb_id, workflow_id)).fetchone()
            if row is None:
                raise WorkflowError('No workflow for this KB and token')
            return dict(row)

    def bind_parsed(self, *, kb_id, workflow_id, action, cluster_uuid):
        import sqlite3
        row = self.get_parsed(kb_id=kb_id, workflow_id=workflow_id)
        manifest = self.service.get_manifest(kb_id, row['publication_id'])
        if row['action'] != action or manifest.sha256 != row['manifest_sha256']:
            raise WorkflowError('Parsed workflow identity mismatch')
        with self.service.registry.connection() as db:
            from agentic_rag.registry.publications import PublicationRepositories
            if self.service._environment(PublicationRepositories(db))['namespace'] != row['namespace']:
                raise WorkflowError('Parsed workflow namespace mismatch')
        try:
            self.create(kb_id=kb_id, publication_id=row['publication_id'], action=action,
                        cluster_uuid=cluster_uuid, workflow_id=workflow_id)
        except sqlite3.IntegrityError:
            # Concurrent bind may have won. Never accept different semantics.
            current = self.get(kb_id=kb_id, workflow_id=workflow_id)
            if (current['action'], current['publication_id'], current['manifest_sha256'],
                    current['namespace'], current['cluster_uuid']) != (action, row['publication_id'],
                    row['manifest_sha256'], row['namespace'], cluster_uuid):
                raise WorkflowError('Concurrent workflow binding mismatch') from None
        return self.get(kb_id=kb_id, workflow_id=workflow_id)

    def _candidate(self, row):
        manifest = self.service.get_manifest(row['kb_id'], row['publication_id'])
        if (manifest.sha256 != row['manifest_sha256'] or manifest.generation.generation_id != row['generation_id']
                or manifest.definition.index_definition_id != row['definition_id']
                or manifest.generation.physical_index_name != row['physical_index_name']
                or (manifest.base_publication_id, manifest.base_revision) !=
                   (row['expected_publication_id'], row['expected_revision'])):
            raise WorkflowError('Pinned candidate changed')
        return manifest

    def _transition(self, row, stage, *, index_uuid=None, error=None):
        with self.service._transaction() as repo:
            self.service._environment(repo)
            result = repo._db.execute('''UPDATE production_workflows SET stage=?,index_uuid=?,error=?,revision=revision+1
                WHERE kb_id=? AND workflow_id=? AND stage=? AND revision=?''',
                (stage,index_uuid,error,row['kb_id'],row['workflow_id'],row['stage'],row['revision']))
            if result.rowcount != 1:
                raise WorkflowError('Workflow compare-and-swap conflict')
        return self.get(kb_id=row['kb_id'], workflow_id=row['workflow_id'])

    def build_index(self, *, kb_id, workflow_id, url, write_authorized=False):
        if write_authorized is not True:
            raise WorkflowError('Explicit external write authorization required')
        row = self.get(kb_id=kb_id, workflow_id=workflow_id)
        if row['stage'] != 'prepared' or self.service._backend is not None:
            raise WorkflowError('Only an unbound prepared workflow can start a build')
        manifest = self._candidate(row)
        assert_candidate_current(self.service, manifest)
        row = self._transition(row, 'building')
        try:
            client = M3AOpenSearch(service=self.service, kb_id=kb_id, publication_id=row['publication_id'],
                generation_id=row['generation_id'], environment='production', namespace=row['namespace'],
                url=url, cluster_uuid=row['cluster_uuid'])
            try:
                audit = client.build_and_audit()
            finally:
                client.close()
            backend = VerifiedOpenSearchBackend(service=self.service, kb_id=kb_id,
                publication_id=row['publication_id'], generation_id=row['generation_id'], namespace=row['namespace'],
                url=url, cluster_uuid=row['cluster_uuid'], index_uuid=audit.index_uuid,
                manifest_sha256=row['manifest_sha256'])
            self.service.bind_verified_opensearch(backend)
            self.service.validate(kb_id, row['publication_id'])
            # validate() just obtained fresh formal evidence. Re-read the
            # persisted graph/evidence binding without repeating that HTTP sweep.
            # Independent publish still obtains its own fresh full validation.
            self.service.query_publication(kb_id, row['publication_id'])
            return self._transition(row, 'ready', index_uuid=audit.index_uuid)
        except Exception as exc:
            self._transition(row, 'uncertain', error=type(exc).__name__)
            raise

    def publish(self, *, kb_id, workflow_id, url):
        row = self.get(kb_id=kb_id, workflow_id=workflow_id)
        if row['stage'] not in ('ready', 'published'):
            raise WorkflowError('Workflow is not ready; no implicit index retry')
        self._candidate(row)
        if self.service._backend is None:
            self.service.bind_verified_opensearch(VerifiedOpenSearchBackend(service=self.service,
                kb_id=kb_id, publication_id=row['publication_id'], generation_id=row['generation_id'],
                namespace=row['namespace'], url=url, cluster_uuid=row['cluster_uuid'],
                index_uuid=row['index_uuid'], manifest_sha256=row['manifest_sha256']))
        request = ActivationRequest(kb_id=kb_id, candidate_publication_id=row['publication_id'],
            operation_id=row['operation_id'], expected_publication_id=row['expected_publication_id'],
            expected_revision=row['expected_revision'])
        result = self.service.activate(request, require_full_kb=True)
        if result.status != 'activated':
            raise WorkflowError('M2 Head CAS conflict')
        if row['stage'] == 'ready':
            self._transition(row, 'published', index_uuid=row['index_uuid'])
        return result
