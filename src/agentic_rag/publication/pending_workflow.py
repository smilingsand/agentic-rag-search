"""Offline full-generation Pending publication. No production factory or network client."""
from contextlib import contextmanager
import time

from agentic_rag.domain.contracts import ActivationResult, Id, IndexDefinition, IndexGeneration, KBHead, Model, Sha256
from agentic_rag.indexing.generation_documents import INDEX_SCHEMA, _materialize, index_spec
from agentic_rag.indexing.offline_generation import IndexTarget, OfflineGenerationVerifier
from agentic_rag.indexing.pending_candidate import CandidateSpec, assemble_batch
from agentic_rag.publication.manifest import PublicationManifest, canonical, digest
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.pending_publication_schema import install
from agentic_rag.registry.pending_preparation_schema import preparation_enabled
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.registry.repositories import _validated
from .service import IdempotencyConflict, physical_index_name


def _json(value):
    return canonical(value.model_dump(mode='json')).decode()


class PublicationPin(Model):
    change_set_id: Id
    operation_id: Id
    request_sha256: Sha256
    spec_sha256: Sha256
    frozen_revision: int
    base: KBHead
    target: IndexTarget


class PendingPublicationWorkflow:
    def __init__(self, preparation, *, experimental_relations=False, production_relations=False):
        self.prep = preparation
        self.pub = preparation.pub
        preparation.pending._check_offline_paths()
        self.backend = self.pub._backend
        if type(experimental_relations) is not bool or type(production_relations) is not bool:
            raise ValueError('Relation workflow flags must be boolean')
        if production_relations and (self.pub._mode != 'production' or experimental_relations):
            raise RegistryConflict('Production relations require the production workflow')
        self._production_relations = production_relations
        self.experimental_relations = experimental_relations or production_relations
        if self.pub._mode == 'production':
            from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
            if (type(self.backend) is not ProductionPendingBackend or self.backend.preparation is not preparation
                    or self.backend.service is not self.pub or self.backend.store is not self.pub.store):
                raise RegistryConflict('A scoped production full-generation verifier is required')
            if experimental_relations:
                import httpx
                if type(self.backend.transport) is not httpx.MockTransport:
                    raise RegistryConflict('Experimental relation publication requires HTTP MockTransport')
        elif type(self.backend) is not OfflineGenerationVerifier or self.backend.store is not self.pub.store:
            raise RegistryConflict('A store-bound offline full-generation verifier is required')
        if self.experimental_relations:
            self.prep.pending._b3_version_roots = True

    @contextmanager
    def _read(self):
        self.prep.pending._check_offline_paths()
        self._check_experiment_scope()
        if self.pub._backend is not self.backend:
            raise RegistryConflict('Offline verifier was rebound')
        with self.pub.registry.connection() as db:
            db.execute('BEGIN')
            repo = PublicationRepositories(db)
            self.pub._environment(repo)
            if not preparation_enabled(db):
                raise RegistryConflict('Preparation extension is required')
            yield repo

    @staticmethod
    def _header(repo, kb_id, change_set_id):
        header = repo._db.execute('SELECT * FROM change_sets WHERE kb_id=? AND change_set_id=?', (kb_id, change_set_id)).fetchone()
        if header is None or repo.get_knowledge_base(kb_id).status != 'active':
            raise RegistryConflict('Unknown batch or disabled KB')
        return header

    @contextmanager
    def _write(self, kb_id, change_set_id):
        self._check_experiment_scope()
        with self.prep.pending._writer(kb_id, change_set_id) as (db, repo):
            if not preparation_enabled(db) or self.pub._backend is not self.backend:
                raise RegistryConflict('Offline extension or backend changed')
            header = self._header(repo, kb_id, change_set_id)
            db.create_function('pending_writer', 2, lambda k, c: 3 if (k, c) == (kb_id, change_set_id) and
                               header['created_at_us'] <= time.time_ns() // 1000 < header['expires_at_us'] else 0)
            yield repo
            self._open_time(repo, header, replay=header['state'] in ('committed', 'conflict'), advance=True)

    def _check_experiment_scope(self):
        if self.experimental_relations and self.pub._mode == 'production':
            if self._production_relations:
                from agentic_rag.registry.pending_production_schema import check_scope
                check_scope(self.pub, self.backend.namespace, self.backend.cluster_uuid)
            else:
                import httpx
                if type(self.backend.transport) is not httpx.MockTransport:
                    raise RegistryConflict('Experimental relation publication requires HTTP MockTransport')

    @staticmethod
    def _open_time(repo, header, *, replay=False, advance=False):
        now = time.time_ns() // 1000
        clock = repo._db.execute('SELECT last_seen FROM session_clock WHERE singleton=1').fetchone()
        if clock is None or now < clock[0]:
            raise RegistryConflict('Registry clock is below its durable watermark')
        deadline = header['replay_until_us'] if replay else header['expires_at_us']
        if not header['created_at_us'] <= now < deadline:
            raise RegistryConflict('Batch execution or replay window expired')
        if advance:
            repo._db.execute('UPDATE session_clock SET last_seen=? WHERE singleton=1', (now,))
        return now

    def _bound(self, repo, pin, *, replay=False):
        kb_id, change_set_id = pin.target.kb_id, pin.change_set_id
        header = self._header(repo, kb_id, change_set_id)
        self._open_time(repo, header, replay=replay)
        workflow = repo._db.execute('SELECT * FROM pending_publications WHERE kb_id=? AND change_set_id=?', (kb_id, change_set_id)).fetchone()
        if (workflow is None or workflow['pin_json'] != _json(pin) or pin.base.kb_id != kb_id
                or header['operation_id'] != pin.operation_id or header['request_sha256'] != pin.request_sha256
                or digest(header['request_json'].encode()) != pin.request_sha256
                or header['candidate_publication_id'] != pin.target.publication_id or header['workflow_id'] != change_set_id
                or (header['base_publication_id'], header['base_revision']) != (pin.base.active_publication_id, pin.base.revision)
                or self.pub._environment(repo)['namespace'] != pin.target.namespace):
            raise IdempotencyConflict('Publication pin differs from registered request')
        terminal = header['state'] in ('committed', 'conflict')
        if not (header['state'] == 'frozen' or replay and terminal) or header['revision'] != pin.frozen_revision + int(terminal):
            raise RegistryConflict('Batch is not at the pinned frozen revision')
        if header['state'] == 'frozen':
            self._require_relation_safe_pending(repo, header)
        return header, workflow

    def _baseline(self, repo, head):
        if head.active_publication_id:
            return self.pub._load(repo, head.kb_id, head.active_publication_id, verify_files=False)
        return None

    def _spec(self, repo, header, base, state):
        kb_id, change_set_id = header['kb_id'], header['change_set_id']
        batch = self.prep._batch(repo, kb_id, change_set_id, state=state)
        if batch.head.active_publication_id is not None:
            if base is None or base.publication_id != batch.head.active_publication_id or base.kb_id != kb_id:
                raise RegistryConflict('Missing exact baseline')
            if repo.candidate(kb_id, base.publication_id)['manifest_sha256'] != base.sha256:
                raise RegistryConflict('Baseline manifest changed')
            repo.check_selection(base)
            base.verify(repo, None)
        spec = assemble_batch(repo, batch, base)
        if state == 'frozen':
            spec = spec.model_copy(update={'header_revision': header['revision']-1})
        return spec

    def _relation_selection(self, repo, header, spec, state):
        from agentic_rag.registry.candidate_links import candidate_relations_locked
        from agentic_rag.publication.manifest_v2 import RelationSelection
        batch = self.prep._batch(repo, header['kb_id'], header['change_set_id'], state=state)
        root, rows = candidate_relations_locked(self.prep, repo, batch, spec)
        if self._production_relations and root is None:
            raise RegistryConflict('Production B publication requires a verified root')
        if self._production_relations:
            from agentic_rag.publication.manifest_v2 import PublicationManifestV2
            baseline = self._baseline(repo, spec.base)
            if baseline is not None and not isinstance(baseline, PublicationManifestV2):
                raise RegistryConflict('Legacy v1 root requires a separately verified migration')
            import json
            requested_root = json.loads(header['request_json']).get('source_root_id')
            if requested_root is not None:
                from agentic_rag.registry import version_roots
                from agentic_rag.domain.contracts import VersionRef
                if requested_root != root or not version_roots.enabled(repo._db):
                    raise RegistryConflict('Candidate root ownership proof is unavailable')
                request = json.loads(header['request_json'])
                unscoped = request.get('unscoped_names', [])
                for document_id, item in batch.items.items():
                    if item.change.action in ('insert', 'update'):
                        version_id = item.row['new_version_id']
                        expected_root = None if item.change.name in unscoped else root
                        if version_id is None or version_roots.lookup(repo._db, VersionRef(
                                kb_id=header['kb_id'], document_id=document_id, version_id=version_id), verified=True) != expected_root:
                            raise RegistryConflict('Candidate version root ownership is unproven')
        return root, tuple(sorted((RelationSelection.model_validate(row) for row in rows),
                                  key=lambda row: (row.source_document_id, row.ordinal)))

    def _require_relation_safe_pending(self, repo, header):
        if not self.experimental_relations:
            from .rooted_publication_guard import require_relation_safe_pending
            require_relation_safe_pending(self.pub, repo, header)

    def _check_relations(self, repo, header, spec, manifest, state):
        from agentic_rag.publication.manifest_v2 import PublicationManifestV2
        is_v2 = isinstance(manifest, PublicationManifestV2)
        if is_v2 and not self.experimental_relations:
            raise RegistryConflict('Experimental relation publication must be explicitly enabled')
        if self.experimental_relations:
            root, rows = self._relation_selection(repo, header, spec, state)
            if (is_v2 and (root is None or (root, rows) != (manifest.source_root_id, manifest.relations))
                    or not is_v2 and root is not None):
                raise RegistryConflict('Candidate relation selection changed')
            import json
            scope = json.loads(header['request_json']).get('compact_source')
            if scope is not None:
                from agentic_rag.publication.manifest_v2 import relation_signature
                source = self.pub._load(repo, scope['kb_id'], scope['publication_id'], verify_files=False)
                if not is_v2 or relation_signature(source) != relation_signature(manifest):
                    raise RegistryConflict('Compact relation semantics differ from pinned source')

    def prepare(self, kb_id, change_set_id, spec):
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, kb_id, 'publish'):
            return self._prepare_admitted(kb_id, change_set_id, spec)

    def _prepare_admitted(self, kb_id, change_set_id, spec):
        """Store generation, manifest selection and frozen binding in one transaction."""
        spec = _validated(CandidateSpec, spec)
        spec_hash = digest(_json(spec).encode())
        with self._read() as repo:
            header = self._header(repo, kb_id, change_set_id)
            self._open_time(repo, header)
            if header['state'] in ('frozen', 'committed', 'conflict'):
                workflow = repo._db.execute('SELECT pin_json FROM pending_publications WHERE kb_id=? AND change_set_id=?',
                                     (kb_id, change_set_id)).fetchone()
                pin = PublicationPin.model_validate_json(workflow[0])
                header, workflow = self._bound(repo, pin, replay=True)
                if pin.spec_sha256 != spec_hash:
                    raise IdempotencyConflict('Different specification for existing publication')
                if self._replay(repo, pin, header, workflow):
                    return pin
                baseline = self._baseline(repo, pin.base)
                persisted = self._manifest(repo, pin)
                if (self._spec(repo, header, baseline, 'frozen') != spec
                        or persisted.entries != spec.entries):
                    raise RegistryConflict('Frozen candidate input or HEAD differs')
                return pin
            self._require_relation_safe_pending(repo, header)
            base = self._baseline(repo, repo.get_head(kb_id))
            from agentic_rag.publication.manifest_v2 import PublicationManifestV2
            if isinstance(base, PublicationManifestV2) and not self.experimental_relations:
                raise RegistryConflict('A v2 baseline requires experimental relation publication')
            if self._spec(repo, header, base, 'open') != spec:
                raise RegistryConflict('Candidate differs from complete baseline plus batch')
            namespace = self.pub._environment(repo)['namespace']
            operation = header['operation_id']
            key = digest(canonical([namespace, kb_id, change_set_id, operation, spec_hash]))
            definition = IndexDefinition(kb_id=kb_id, backend='opensearch', strategy='bm25', schema_version=INDEX_SCHEMA,
                                         # Definitions are immutable, so each mapping version has its own identity.
                                         index_definition_id=f'pending-bm25-{INDEX_SCHEMA}-' + namespace)
            number = int(key[:15], 16) + 1
            generation = IndexGeneration(kb_id=kb_id, generation_id='g-' + key, index_definition_id=definition.index_definition_id,
                generation_number=number, schema_version=INDEX_SCHEMA, physical_index_name=physical_index_name(definition, number))
            fields = dict(kb_id=kb_id, publication_id='p-' + key, base_revision=spec.base.revision,
                base_publication_id=spec.base.active_publication_id, entries=spec.entries, definition=definition, generation=generation)
            root, relations = self._relation_selection(repo, header, spec, 'open') if self.experimental_relations else (None, ())
            if isinstance(base, PublicationManifestV2) and root is None:
                raise RegistryConflict('A v2 baseline requires an intact source root')
            manifest = (PublicationManifestV2(**fields, source_root_id=root, relations=relations)
                        if root is not None else PublicationManifest(**fields))
            manifest.verify(repo, self.pub.store)
            pin = PublicationPin(change_set_id=change_set_id, operation_id=operation, request_sha256=spec.request_sha256,
                spec_sha256=spec_hash, frozen_revision=spec.header_revision + 1, base=spec.base, target=self.backend.target(manifest, namespace))
        ref = self.pub.store.put_derived(kb_id, 'manifest-' + digest(manifest.publication_id.encode()),
                                         'publication_manifest', manifest.to_bytes())
        with self._write(kb_id, change_set_id) as repo:
            db = repo._db
            install(db)
            header = self._header(repo, kb_id, change_set_id)
            if header['state'] in ('frozen', 'committed', 'conflict'):
                header, workflow = self._bound(repo, pin, replay=True)
                if self._replay(repo, pin, header, workflow):
                    return pin
                if repo.get_head(kb_id) != spec.base:
                    raise RegistryConflict('Frozen base changed')
                return pin
            self._require_relation_safe_pending(repo, header)
            if self._spec(repo, header, base, 'open') != spec:
                raise RegistryConflict('Candidate changed before freeze')
            self._check_relations(repo, header, spec, manifest, 'open')
            if repo.operation(pin.operation_id) is not None:
                raise IdempotencyConflict('Operation identity already has a receipt')
            claimed = db.execute("""SELECT 1 FROM index_generations WHERE physical_index_name=?
                OR (kb_id=? AND generation_id=?) UNION ALL SELECT 1 FROM publications
                WHERE kb_id=? AND publication_id=? LIMIT 1""",
                (generation.physical_index_name, kb_id, generation.generation_id, kb_id, manifest.publication_id))
            if claimed.fetchone() is not None:
                raise RegistryConflict('Unbound candidate or physical generation identity is already claimed')
            repo.create_index_definition(definition)
            repo.create_index_generation(generation)
            repo.store_candidate(manifest, ref)
            db.execute("INSERT INTO pending_publications VALUES(?,?,?,?,?,'prepared',NULL)",
                       (kb_id, change_set_id, manifest.publication_id, manifest.sha256, _json(pin)))
            db.execute("""UPDATE change_sets SET state='frozen',revision=revision+1,candidate_publication_id=?,workflow_id=?
                        WHERE kb_id=? AND change_set_id=?""", (manifest.publication_id, change_set_id, kb_id, change_set_id))
        return pin

    @staticmethod
    def _stage(repo, pin, stage, *, uuid=None):
        args = (stage, uuid, pin.target.kb_id, pin.change_set_id)
        repo._db.execute('UPDATE pending_publications SET stage=?,index_uuid=COALESCE(?,index_uuid) '
                         'WHERE kb_id=? AND change_set_id=?', args)

    def _manifest(self, repo, pin):
        manifest = self.pub._load(repo, pin.target.kb_id, pin.target.publication_id)
        from agentic_rag.publication.manifest_v2 import PublicationManifestV2
        if isinstance(manifest, PublicationManifestV2) and not self.experimental_relations:
            raise RegistryConflict('Experimental relation publication must be explicitly enabled')
        if self.backend.target(manifest, pin.target.namespace) != pin.target:
            raise RegistryConflict('Index target differs from frozen manifest')
        return manifest

    def build(self, pin):
        return self._build(pin, recover_uncreated=False)

    def recover_uncreated_build(self, pin):
        """Retry an exclusive create after a build stopped before UUID was saved.

        This never adopts or removes an existing index. The backend's create
        contract is exclusive: an existing physical name must fail closed.
        Already-created or partially-written indexes require separate recovery.
        """
        return self._build(pin, recover_uncreated=True)

    def recover_sealed_build(self, pin):
        pin = _validated(PublicationPin, pin)
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.target.kb_id, 'publish'):
            return self._recover_sealed_build_admitted(pin)

    def _recover_sealed_build_admitted(self, pin):
        """Revalidate a sealed, UUID-pinned index and finish READY without writes to it.

        An unsealed, partial, missing or different index is never adopted or
        modified. A completed operation replays its original receipt.
        """
        pin = _validated(PublicationPin, pin)
        kb_id, change_set_id = pin.target.kb_id, pin.change_set_id
        with self._read() as repo:
            if self._header(repo, kb_id, change_set_id)['state'] in ('committed', 'conflict'):
                header, workflow = self._bound(repo, pin, replay=True)
                return self._replay(repo, pin, header, workflow)
            header, workflow = self._bound(repo, pin)
            manifest = self._manifest(repo, pin)
            if repo.get_head(kb_id) != pin.base:
                raise RegistryConflict('Build base changed')
            if self.experimental_relations:
                self._check_relations(repo, header, self._spec(repo, header, self._baseline(repo, pin.base), 'frozen'), manifest, 'frozen')
            if workflow['stage'] not in ('ready', 'created') or not workflow['index_uuid']:
                raise RegistryConflict('Sealed recovery requires created stage and pinned index UUID')
            uuid = workflow['index_uuid']
            sealed = repo.evidence(kb_id, manifest.publication_id)
        if workflow['stage'] == 'ready':
            self._audit(pin, workflow, manifest, sealed)
            return
        proof = self.backend.inspect(manifest, pin.target, sealed=True, uuid=uuid)
        with self._write(kb_id, change_set_id) as repo:
            header, workflow = self._bound(repo, pin)
            if repo.get_head(kb_id) != pin.base or workflow['index_uuid'] != uuid:
                raise RegistryConflict('Build base or index UUID changed during recovery')
            if workflow['stage'] == 'ready':
                sealed = repo.evidence(kb_id, pin.target.publication_id)
                if (sealed is None or sealed['evidence_json'] != _json(proof)
                        or sealed['namespace'] != pin.target.namespace):
                    raise RegistryConflict('Concurrent READY proof differs')
                return
            if workflow['stage'] != 'created':
                raise RegistryConflict('Build stage changed during sealed recovery')
            if repo.candidate(kb_id, manifest.publication_id)['manifest_sha256'] != manifest.sha256:
                raise RegistryConflict('Candidate manifest changed during recovery')
            spec = self._spec(repo, header, self._baseline(repo, pin.base), 'frozen')
            if digest(_json(spec).encode()) != pin.spec_sha256 or spec.entries != manifest.entries:
                raise RegistryConflict('Complete selected graph differs during recovery')
            if self.experimental_relations:
                self._check_relations(repo, header, spec, manifest, 'frozen')
            manifest.verify(repo, None)
            repo.check_selection(manifest)
            self._stage(repo, pin, 'sealing')
            repo._insert('publication_validations', dict(kb_id=kb_id, publication_id=manifest.publication_id),
                dict(kb_id=kb_id, publication_id=manifest.publication_id, generation_id=pin.target.generation_id,
                     manifest_sha256=manifest.sha256, environment=self.pub._mode, namespace=pin.target.namespace,
                     evidence_json=_json(proof)))
            self._stage(repo, pin, 'ready')

    def _build(self, pin, *, recover_uncreated):
        pin = _validated(PublicationPin, pin)
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.target.kb_id, 'publish'):
            return self._build_admitted(pin, recover_uncreated=recover_uncreated)

    def _build_admitted(self, pin, *, recover_uncreated):
        pin = _validated(PublicationPin, pin)
        kb_id, change_set_id, target = pin.target.kb_id, pin.change_set_id, pin.target
        with self._read() as repo:
            if recover_uncreated and self._header(repo, kb_id, change_set_id)['state'] in ('committed', 'conflict'):
                header, workflow = self._bound(repo, pin, replay=True)
                return self._replay(repo, pin, header, workflow)
            header, workflow = self._bound(repo, pin)
            manifest = self._manifest(repo, pin)
            if repo.get_head(kb_id) != pin.base:
                raise RegistryConflict('Build base changed')
            if self.experimental_relations:
                self._check_relations(repo, header, self._spec(repo, header, self._baseline(repo, pin.base), 'frozen'), manifest, 'frozen')
            sealed = repo.evidence(kb_id, manifest.publication_id)
        if workflow['stage'] == 'ready':
            self._audit(pin, workflow, manifest, sealed)
            return
        with self._write(kb_id, change_set_id) as repo:
            _, workflow = self._bound(repo, pin)
            required_stage = 'building' if recover_uncreated else 'prepared'
            if (repo.get_head(kb_id) != pin.base or workflow['stage'] != required_stage
                    or workflow['index_uuid'] is not None):
                raise RegistryConflict('Build already attempted or stale; inspect exact target')
            if not recover_uncreated:
                self._stage(repo, pin, 'building')
        io = self.backend.io
        uuid = io.create(target, index_spec(manifest.definition.schema_version))
        if not isinstance(uuid, str) or not uuid.strip() or uuid in ('*', '_na_'):
            raise RegistryConflict('Invalid physical index UUID')
        with self._write(kb_id, change_set_id) as repo:
            _, workflow = self._bound(repo, pin)
            if (repo.get_head(kb_id) != pin.base or workflow['stage'] != 'building'
                    or workflow['index_uuid'] is not None):
                raise RegistryConflict('Build base or stage changed after physical creation')
            self._stage(repo, pin, 'created', uuid=uuid)
        io.write(target, uuid, _materialize(manifest, self.pub.store))
        self.backend.inspect(manifest, target, sealed=False, uuid=uuid)
        with self._read() as repo:
            self._bound(repo, pin)
            if repo.get_head(kb_id) != pin.base:
                raise RegistryConflict('Build base changed before sealing')
        io.seal(target, uuid)
        proof = self.backend.inspect(manifest, target, sealed=True, uuid=uuid)
        with self._write(kb_id, change_set_id) as repo:
            header, _ = self._bound(repo, pin)
            if repo.get_head(kb_id) != pin.base:
                raise RegistryConflict('Build base changed before READY')
            if self.experimental_relations:
                self._check_relations(repo, header, self._spec(repo, header, self._baseline(repo, pin.base), 'frozen'), manifest, 'frozen')
            manifest.verify(repo, None)
            repo.check_selection(manifest)
            self._stage(repo, pin, 'sealing')
            repo._insert('publication_validations', dict(kb_id=kb_id, publication_id=manifest.publication_id),
                dict(kb_id=kb_id, publication_id=manifest.publication_id, generation_id=target.generation_id, manifest_sha256=manifest.sha256,
                     environment=self.pub._mode, namespace=target.namespace, evidence_json=_json(proof)))
            self._stage(repo, pin, 'ready')

    def _audit(self, pin, workflow, manifest, sealed):
        """Read the whole index and its files again; compare with the recorded evidence.

        Call it after the read transaction has ended: this can take seconds, and
        an open reader stops every other process from committing.
        """
        proof = self.backend.inspect(manifest, pin.target, sealed=True, uuid=workflow['index_uuid'])
        if sealed is None or sealed['evidence_json'] != _json(proof) or sealed['namespace'] != pin.target.namespace:
            raise RegistryConflict('Fresh verification differs from READY')
        return _json(proof)

    def _replay(self, repo, pin, header, workflow):
        if header['state'] in ('committed', 'conflict'):
            row = repo.operation(pin.operation_id)
            if (row is None or row['request_json'] != _json(pin) or row['request_sha256'] != digest(_json(pin).encode())
                    or workflow['stage'] != row['result_status'] or _json(repo.result(row)) != header['result_json']):
                raise IdempotencyConflict('Stored receipt differs from request')
            return repo.result(row)

    def publish(self, pin, *, _fault=None, source_guard=None):
        pin = _validated(PublicationPin, pin)
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self.pub, pin.target.kb_id, 'publish'):
            return self._publish_admitted(pin, _fault=_fault, source_guard=source_guard)

    def _publish_admitted(self, pin, *, _fault=None, source_guard=None):
        pin = _validated(PublicationPin, pin)
        if source_guard is not None:
            source_guard = _validated(KBHead, source_guard)
            if source_guard.kb_id == pin.target.kb_id:
                raise RegistryConflict('Compact source and target must differ')
        kb_id, change_set_id, target = pin.target.kb_id, pin.change_set_id, pin.target
        with self._read() as repo:
            header, workflow = self._bound(repo, pin, replay=True)
            prior = self._replay(repo, pin, header, workflow)
            if prior:
                return prior
            if workflow['stage'] != 'ready':
                raise RegistryConflict('Formal READY required')
            manifest = self._manifest(repo, pin)
            base = self._baseline(repo, pin.base)
            sealed = repo.evidence(kb_id, manifest.publication_id)
        proof = self._audit(pin, workflow, manifest, sealed)
        with self._write(kb_id, change_set_id) as repo:
            db = repo._db
            header, workflow = self._bound(repo, pin, replay=True)
            prior = self._replay(repo, pin, header, workflow)
            if prior:
                return prior
            self._open_time(repo, header)
            self._require_relation_safe_pending(repo, header)
            sealed = repo.evidence(kb_id, target.publication_id)
            if (workflow['stage'] != 'ready' or sealed is None or sealed['evidence_json'] != proof
                    or workflow['manifest_sha256'] != manifest.sha256 or repo.candidate(kb_id, manifest.publication_id)['manifest_sha256'] != manifest.sha256):
                raise RegistryConflict('Candidate or READY changed before CAS')
            life = db.execute('SELECT retention_state FROM publication_lifecycle WHERE kb_id=? AND publication_id=?',
                              (kb_id, manifest.publication_id)).fetchone()
            if not life or life[0] != 'live':
                raise RegistryConflict('Candidate lifecycle is not live')
            self._stage(repo, pin, 'publishing')
            head = repo.get_head(kb_id)
            status = 'conflict'
            if head == pin.base:
                if source_guard is not None:
                    if self.pub._mode == 'production':
                        from agentic_rag.registry.production_drop_gate import require_open
                    else:
                        from agentic_rag.registry.offline_drop_gate import require_open
                    require_open(db, source_guard.kb_id)
                if source_guard is not None and (repo.get_head(source_guard.kb_id) != source_guard
                        or repo.get_knowledge_base(source_guard.kb_id).status != 'active'):
                    raise RegistryConflict('Compact source HEAD changed or KB disabled before publication')
                spec = self._spec(repo, header, base, 'frozen')
                if digest(_json(spec).encode()) != pin.spec_sha256 or manifest.entries != spec.entries:
                    raise RegistryConflict('Complete selected graph differs before CAS')
                self._check_relations(repo, header, spec, manifest, 'frozen')
                repo.check_selection(manifest)
                manifest.verify(repo, None)
                changed = db.execute("""UPDATE kb_heads SET active_publication_id=?,revision=revision+1
                             WHERE kb_id=? AND revision=? AND active_publication_id IS ?""",
                             (target.publication_id, kb_id, head.revision, head.active_publication_id))
                if changed.rowcount != 1:
                    raise RegistryConflict('Unexpected locked HEAD transition')
                status = 'activated'
            head = repo.get_head(kb_id)
            result = ActivationResult(status=status, head=head)
            repo._insert('activation_operations', dict(operation_id=pin.operation_id), dict(operation_id=pin.operation_id,
                kb_id=kb_id, candidate_publication_id=target.publication_id, expected_publication_id=pin.base.active_publication_id,
                expected_revision=pin.base.revision, request_json=_json(pin), request_sha256=digest(_json(pin).encode()),
                result_status=status, resulting_publication_id=head.active_publication_id, resulting_revision=head.revision))
            if status == 'activated':
                now = self._open_time(repo, header, advance=True)
                db.execute('UPDATE publication_lifecycle SET activated_at_us=? WHERE kb_id=? AND publication_id=?',
                           (now, kb_id, target.publication_id))
                if pin.base.active_publication_id is not None:
                    db.execute('UPDATE publication_lifecycle SET superseded_at_us=? WHERE kb_id=? AND publication_id=?',
                               (now, kb_id, pin.base.active_publication_id))
            self._stage(repo, pin, status)
            db.execute('UPDATE change_sets SET state=?,result_json=?,revision=revision+1 WHERE kb_id=? AND change_set_id=?',
                       ('committed' if status == 'activated' else status, _json(result), kb_id, change_set_id))
            if _fault:
                _fault('before_commit')
        if _fault:
            _fault('after_commit')
        return result
