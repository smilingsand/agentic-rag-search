"""Trusted administrative publication API; no query authorization or live index IO.

prepare() is not READY. validate() requires a real implementation in production;
A production verifier must be explicitly bound; offline tests remain isolated.
"""
from contextlib import contextmanager
from uuid import uuid4

from agentic_rag.config import checked_local_path
from agentic_rag.domain.contracts import (
    ActivationRequest, ActivationResult, IndexDefinition, IndexGeneration,
    Publication, PublicationConflict,
)
from agentic_rag.registry import migrations
from agentic_rag.registry.db import PROJECT_ROOT, Registry
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.registry.repositories import RegistryConflict, _validated
from .index_validation import IndexEvidence, IndexNotVerified, check_evidence
from .manifest import PublicationManifest, build_manifest, canonical, digest


class IdempotencyConflict(PublicationConflict):
    """An operation_id was already committed for different request semantics."""


def physical_index_name(definition: IndexDefinition, number: int) -> str:
    definition = _validated(IndexDefinition, definition)
    if type(number) is not int or number < 1:
        raise ValueError('Positive Generation number required')
    token = digest(canonical(definition.model_dump()))[:24]
    return f'arp-dev-{token}-g{number:06d}'


class PublicationService:
    def __init__(self, registry: Registry, store):
        self.registry, self.store = registry, store
        self._mode, self._backend = 'production', None

    def bind_verified_opensearch(self, backend):
        """Bind a pinned production verifier; the service initiates every readback."""
        from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
        if (self._mode != 'production' or type(backend) is not VerifiedOpenSearchBackend
                or backend.service is not self or self._backend is not None):
            raise IndexNotVerified('Exact, unbound production verifier for this service required')
        self._backend = backend

    @classmethod
    def for_offline_tests(cls, registry, store, backend):
        """Explicit test-only capability, never available for production data roots.

        The immutable Registry environment additionally prevents later production
        acceptance, even after reopening/copying a DB or replaying an operation.
        Test backend implementations are supplied by tests, not shipped in src.
        """
        checked_local_path(PROJECT_ROOT / 'codex', registry.path)
        checked_local_path(PROJECT_ROOT / 'codex', store.root)
        obj = cls(registry, store)
        obj._mode, obj._backend = 'offline-test', backend
        with obj._transaction() as repo:
            obj._bind_environment(repo)
            from agentic_rag.registry.offline_drop_gate import install
            install(repo._db)
        return obj

    @contextmanager
    def _transaction(self):
        with self.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            migrations.check_current(db)
            yield PublicationRepositories(db)
            db.commit()

    def _bind_environment(self, repo):
        row = repo._find('publication_environment', dict(singleton=1))
        if row is None:
            repo._insert('publication_environment', dict(singleton=1), dict(singleton=1,
                mode=self._mode, namespace=uuid4().hex, store_root=str(self.store.root)))
        return self._environment(repo)

    def _environment(self, repo):
        if self._mode == 'offline-test':
            checked_local_path(PROJECT_ROOT / 'codex', self.registry.path)
            checked_local_path(PROJECT_ROOT / 'codex', self.store.root)
        row = repo._get('publication_environment', dict(singleton=1))
        if row['mode'] != self._mode or row['store_root'] != str(self.store.root):
            raise IndexNotVerified('Registry environment/Asset Store binding mismatch')
        return row

    def register_index(self, definition, generation):
        definition, generation = _validated(IndexDefinition, definition), _validated(IndexGeneration, generation)
        if (generation.kb_id != definition.kb_id
                or generation.index_definition_id != definition.index_definition_id
                or generation.schema_version != definition.schema_version
                or generation.physical_index_name != physical_index_name(definition, generation.generation_number)):
            raise RegistryConflict('Generation does not match trusted IndexDefinition/physical target')
        with self._transaction() as repo:
            self._bind_environment(repo)
            repo.get_knowledge_base(definition.kb_id)
            repo.create_index_definition(definition)
            repo.create_index_generation(generation)
        return generation

    def get_head(self, kb_id):
        with self.registry.connection() as db:
            return PublicationRepositories(db).get_head(kb_id)

    def prepare(self, *, kb_id, publication_id, generation_id, expected_head, selections, delete_document_id=None):
        """Build/verify exact immutable files outside the write transaction."""
        from agentic_rag.domain.contracts import KBHead
        expected_head = _validated(KBHead, expected_head)
        if expected_head.kb_id != kb_id:
            raise RegistryConflict('Expected Head belongs to another KB')
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            self._environment(repo)
            generation = repo.get_index_generation(kb_id, generation_id)
            definition = repo.get_index_definition(kb_id, generation.index_definition_id)
            manifest = build_manifest(repo, kb_id=kb_id, publication_id=publication_id,
                definition=definition, generation=generation,
                base_publication_id=expected_head.active_publication_id, base_revision=expected_head.revision,
                selections=selections)
            manifest.verify(repo, self.store)
        # Hash-based identity avoids publication IDs becoming arbitrary paths.
        ref = self.store.put_derived(kb_id, 'manifest-' + digest(publication_id.encode()),
                                     'publication_manifest', manifest.to_bytes())
        with self._transaction() as repo:
            self._environment(repo)
            if repo.get_index_generation(kb_id, generation_id) != generation:
                raise RegistryConflict('Generation changed during preparation')
            manifest.verify(repo, None)
            if delete_document_id is not None:
                from agentic_rag.registry.withdrawals import validate_delete_target
                validate_delete_target(repo._db, kb_id, delete_document_id, expected_head)
            repo.store_candidate(manifest, ref)
            if delete_document_id is not None:
                repo._db.execute('INSERT INTO candidate_deletions VALUES (?,?,?)',
                                 (kb_id, publication_id, delete_document_id))
        return self.get_publication(kb_id, publication_id)

    def _load(self, repo, kb_id, publication_id, *, verify_files=True):
        row = repo.candidate(kb_id, publication_id)
        ref = repo.get_asset(kb_id, row['manifest_asset_id'])
        if ref.sha256 != row['manifest_sha256']:
            raise RegistryConflict('Manifest hash mismatch')
        data, kind = self.store.read_asset_with_kind(kb_id, ref)
        if kind != 'publication_manifest':
            raise RegistryConflict('Manifest is not stored with its own kind')
        import json
        from .manifest_v2 import PublicationManifestV2
        format_name = json.loads(data).get('format')
        manifest = (PublicationManifestV2.from_bytes(data) if format_name == 'arp-publication-v2'
                    else PublicationManifest.from_bytes(data))
        if ((manifest.kb_id, manifest.publication_id, manifest.generation.generation_id,
                manifest.base_publication_id, manifest.base_revision, manifest.sha256) !=
                (kb_id, publication_id, row['generation_id'], row['base_publication_id'],
                 row['base_revision'], row['manifest_sha256'])):
            raise RegistryConflict('Manifest identity differs from Publication')
        if (repo.get_index_generation(kb_id, row['generation_id']) != manifest.generation
                or repo.get_index_definition(kb_id, manifest.definition.index_definition_id) != manifest.definition):
            raise RegistryConflict('Manifest Index identity differs from Registry')
        repo.check_selection(manifest)
        manifest.verify(repo, self.store if verify_files else None)
        return manifest

    def get_manifest(self, kb_id, publication_id):
        """Administrative verified snapshot, NOT a QuerySession or read permit."""
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            self._environment(repo)
            return self._load(repo, kb_id, publication_id)

    def _get_manifest_graph(self, kb_id, publication_id):
        """Re-read the manifest and registry graph; not a file audit or permit."""
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            self._environment(repo)
            return self._load(repo, kb_id, publication_id, verify_files=False)

    def _same_candidate(self, manifest):
        """Cheap recheck that the Registry still binds this already verified manifest."""
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            self._environment(repo)
            row = repo.candidate(manifest.kb_id, manifest.publication_id)
            return ((row['generation_id'], row['base_publication_id'], row['base_revision'], row['manifest_sha256'])
                    == (manifest.generation.generation_id, manifest.base_publication_id,
                        manifest.base_revision, manifest.sha256))

    def get_publication(self, kb_id, publication_id):
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            self._environment(repo)
            row = repo.candidate(kb_id, publication_id)
            return Publication(kb_id=kb_id, publication_id=publication_id, generation_id=row['generation_id'],
                manifest=repo.get_asset(kb_id, row['manifest_asset_id']),
                status='ready' if repo.evidence(kb_id, publication_id) else 'preparing')

    def _proof(self, manifest, namespace, *, historical=False):
        if self._backend is None:
            raise IndexNotVerified('A trusted IndexBackend is required')
        if self._mode == 'production':
            from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
            if type(self._backend) is not VerifiedOpenSearchBackend or self._backend.service is not self:
                raise IndexNotVerified('Production requires its bound OpenSearch verifier')
        evidence = (self._backend.validate_published(manifest, namespace)
                    if historical and self._mode == 'production'
                    else self._backend.validate(manifest, namespace))
        return check_evidence(manifest, namespace, evidence,
                              environment=self._mode, backend=self._backend)

    def verify_query_publication(self, kb_id, publication_id):
        """Recheck a fixed publication, NOT the Head and NOT a durable permit.

        Shared Session admission boundary. File/backend work happens outside
        SQLite write transactions. Production requires an explicitly bound
        verifier and protected configuration.
        """
        with self.registry.connection() as db:
            db.execute('BEGIN')
            repo = PublicationRepositories(db)
            env = dict(self._environment(repo))
            if repo.get_knowledge_base(kb_id).status != 'active':
                raise IndexNotVerified('KB is disabled')
            manifest = self._load(repo, kb_id, publication_id)
            evidence = repo.evidence(kb_id, publication_id)
            if evidence is None:
                raise IndexNotVerified('Publication has no validated Index evidence')
            sealed = dict(evidence)
        proof = self._proof(manifest, env['namespace'], historical=True)
        if (sealed['environment'] != env['mode'] or sealed['namespace'] != env['namespace']
                or sealed['evidence_json'] != canonical(proof.model_dump()).decode()):
            raise IndexNotVerified('Publication Index evidence no longer matches')
        return manifest, env, proof

    def query_publication(self, kb_id, publication_id):
        """Authenticate published metadata and sealed evidence without a file/index sweep.

        This trusts the controlled publication workflow, not caller-supplied proof.
        verify_query_publication remains the explicit full maintenance audit.
        """
        from .index_validation import ProductionIndexEvidence
        with self.registry.connection() as db:
            db.execute('BEGIN')
            repo = PublicationRepositories(db)
            env = dict(self._environment(repo))
            if repo.get_knowledge_base(kb_id).status != 'active':
                raise IndexNotVerified('KB is disabled')
            manifest = self._load(repo, kb_id, publication_id, verify_files=False)
            sealed = repo.evidence(kb_id, publication_id)
            if sealed is None or sealed['environment'] != env['mode'] or sealed['namespace'] != env['namespace']:
                raise IndexNotVerified('Publication has no matching sealed evidence')
            model = IndexEvidence if self._mode == 'offline-test' else ProductionIndexEvidence
            proof = model.model_validate_json(sealed['evidence_json'])
            proof = check_evidence(manifest, env['namespace'], proof,
                                   environment=self._mode, backend=self._backend)
            if self._mode == 'production':
                backend = self._backend
                from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
                if (type(backend) is not VerifiedOpenSearchBackend or backend.service is not self
                    or (backend.kb_id, backend.publication_id, backend.generation_id,
                        backend.namespace, backend.manifest_sha256) !=
                       (kb_id, publication_id, manifest.generation.generation_id,
                        env['namespace'], manifest.sha256)):
                    raise IndexNotVerified('Backend pin differs from publication')
        return manifest, env, proof

    def validate(self, kb_id, publication_id):
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            env = self._environment(repo)
            manifest = self._load(repo, kb_id, publication_id)
        proof = self._proof(manifest, env['namespace'])
        with self._transaction() as repo:
            self._environment(repo)
            repo.check_selection(manifest)
            repo._insert('publication_validations', dict(kb_id=kb_id, publication_id=publication_id), dict(
                kb_id=kb_id, publication_id=publication_id, generation_id=manifest.generation.generation_id,
                manifest_sha256=manifest.sha256, environment=self._mode, namespace=env['namespace'],
                evidence_json=canonical(proof.model_dump()).decode()))
        return self.get_publication(kb_id, publication_id)

    def get_operation(self, operation_id):
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            self._environment(repo)
            row = repo.operation(operation_id)
            return repo.result(row) if row else None

    def activate(self, request, *, require_full_kb=False, _fault=None):
        """BEGIN IMMEDIATE CAS + durable receipt, with no external IO under lock.

        A committed replay returns the original snapshot, even after Head moves.
        It is a historical receipt, not a renewed claim of index availability.
        """
        request = _validated(ActivationRequest, request)
        if type(require_full_kb) is not bool:
            raise ValueError('require_full_kb must be boolean')
        request_payload = request.model_dump()
        if require_full_kb:
            request_payload = {**request_payload, 'full_kb_guard': True}
        payload = canonical(request_payload).decode()
        fingerprint = digest(payload.encode())
        with self.registry.connection() as db:
            repo = PublicationRepositories(db)
            env = self._environment(repo)
            # Production cannot accept/replay offline-test receipts.
            if self._mode == 'production' and (self._backend is None or not require_full_kb):
                raise IndexNotVerified('Production requires a verifier and full-KB activation guard')
            prior = repo.operation(request.operation_id)
            if prior:
                return self._replay(repo, prior, payload, fingerprint)
            from .rooted_publication_guard import require_unverified_root_disabled
            require_unverified_root_disabled(self, db, request.kb_id)
            manifest = self._load(repo, request.kb_id, request.candidate_publication_id)
            from .manifest_v2 import PublicationManifestV2
            if isinstance(manifest, PublicationManifestV2):
                raise RegistryConflict('V2 candidates require the Pending publication workflow')
            evidence = repo.evidence(request.kb_id, request.candidate_publication_id)
            if evidence is None:
                raise IndexNotVerified('Candidate has no validated Index evidence')
            proof = self._proof(manifest, env['namespace'])
            evidence_json = canonical(proof.model_dump()).decode()
            if (evidence['environment'] != self._mode or evidence['namespace'] != env['namespace']
                    or evidence['evidence_json'] != evidence_json):
                raise IndexNotVerified('Index evidence was invalidated; build a new Generation')
        if _fault:
            _fault('before_transaction')
        with self._transaction() as repo:
            self._environment(repo)
            prior = repo.operation(request.operation_id)
            if prior:
                return self._replay(repo, prior, payload, fingerprint)
            from .rooted_publication_guard import require_unverified_root_disabled
            require_unverified_root_disabled(self, repo._db, request.kb_id)
            candidate = repo.candidate(request.kb_id, request.candidate_publication_id)
            sealed = repo.evidence(request.kb_id, request.candidate_publication_id)
            repo.check_selection(manifest)
            from agentic_rag.registry.withdrawals import candidate_deletions
            if candidate_deletions(repo._db, manifest.kb_id, manifest.publication_id) and not require_full_kb:
                raise RegistryConflict('Delete requires full-KB activation guard')
            if require_full_kb:
                from agentic_rag.indexing.full_kb_candidate import assert_graph_matches_manifest
                assert_graph_matches_manifest(repo._db, manifest)
            if (candidate['manifest_sha256'] != manifest.sha256 or sealed is None
                    or sealed['evidence_json'] != evidence_json):
                raise IndexNotVerified('Candidate/proof changed before CAS')
            if repo.get_knowledge_base(request.kb_id).status != 'active':
                raise IndexNotVerified('KB is disabled')
            head = repo.get_head(request.kb_id)
            used = repo._db.execute("SELECT 1 FROM activation_operations WHERE kb_id=? "
                "AND candidate_publication_id=? AND result_status='activated'",
                (request.kb_id, request.candidate_publication_id)).fetchone()
            status = 'conflict'
            if (not used and candidate['base_publication_id'] == request.expected_publication_id
                    and candidate['base_revision'] == request.expected_revision):
                changed = repo._db.execute('''UPDATE kb_heads SET active_publication_id=?, revision=revision+1
                    WHERE kb_id=? AND active_publication_id IS ? AND revision=?''',
                    (request.candidate_publication_id, request.kb_id,
                     request.expected_publication_id, request.expected_revision))
                if changed.rowcount == 1:
                    status = 'activated'
                elif changed.rowcount != 0:
                    raise RuntimeError('Unexpected CAS row count')
            if _fault:
                _fault('after_head')
            head = repo.get_head(request.kb_id)
            repo._insert('activation_operations', dict(operation_id=request.operation_id), dict(
                operation_id=request.operation_id, kb_id=request.kb_id,
                candidate_publication_id=request.candidate_publication_id,
                expected_publication_id=request.expected_publication_id, expected_revision=request.expected_revision,
                request_json=payload, request_sha256=fingerprint, result_status=status,
                resulting_publication_id=head.active_publication_id, resulting_revision=head.revision))
            if _fault:
                _fault('after_operation')
            result = ActivationResult(status=status, head=head)
        if _fault:
            _fault('after_commit')
        return result

    @staticmethod
    def _replay(repo, row, payload, fingerprint):
        if row['request_json'] != payload or row['request_sha256'] != fingerprint:
            raise IdempotencyConflict('operation_id already committed with a different request')
        return repo.result(row)
