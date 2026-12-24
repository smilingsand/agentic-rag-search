"""Local trusted application API. No user/tenant ACL, Search, or GC implementation.

The application selects the authorized KB before calling this API and supplies
a cryptographically random owner token (secrets.token_urlsafe(32)). Only its
hash is persisted. Possession alone cannot change the selected KB. Production
has no injectable clock/backend; the explicit codex-only test factory does.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import wraps
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from threading import RLock
from uuid import uuid4
from agentic_rag.query_timing import timed, stage

from agentic_rag.domain.contracts import KBScopeViolation, StaleQuerySession
from agentic_rag.publication import PublicationService, IndexNotVerified
from agentic_rag.publication.manifest import canonical
from agentic_rag.registry import migrations
from agentic_rag.registry.repositories import _ID, _validated
from agentic_rag.registry.sessions import SessionRepositories
from .contracts import PinnedQueryScope, SessionConflict, SessionSnapshot

MAX_LIFETIME_US = 24 * 3600 * 1_000_000


def _serialized_admission(fn):
    @wraps(fn)
    def wrapped(self, *args, **kwargs):
        with self._maintenance_lock:
            return fn(self, *args, **kwargs)
    return wrapped


@dataclass
class _QueryOperation:
    owner: object
    scope: object
    manifest: object
    token_hash: str
    backend_binding: tuple
    active: bool = True
    seen: int = 0  # latest clock value observed inside this operation


class SessionService:
    def __init__(self, registry, store):
        self.registry, self.store = registry, store
        self._publication = PublicationService(registry, store)
        self._clock = lambda: datetime.now(timezone.utc)
        self._query_context = ContextVar("session_query_operation", default=None)
        self._active_query_operations = {}
        self._maintenance_lock = RLock()
        self._maintenance_contexts = set()

    def begin_maintenance(self, kb_id, *, single_owner=False):
        """Close admission and revoke leases; False means local calls are draining.

        All query operations must use this service's tracked query_operation API.
        Other instances, processes and direct legacy tool calls are unsupported.
        """
        if single_owner is not True:
            raise ValueError('Explicit single-owner deployment required')
        kb_id = _ID.validate_python(kb_id)
        from agentic_rag.registry import session_maintenance
        with self._maintenance_lock:
            drained = not any(op.scope.kb_id == kb_id for op in self._active_query_operations.values())
            with self._transaction() as repo:
                repo.get_knowledge_base(kb_id)
                from agentic_rag.registry.maintenance_admission import refuse_legacy_maintenance
                refuse_legacy_maintenance(repo._db)
                session_maintenance.install(repo._db, self)
                session_maintenance.set_closed(repo._db, kb_id, True, ready=drained)
            return drained

    def end_maintenance(self, kb_id, *, single_owner=False):
        """Reopen only after this service's tracked operations have exited."""
        if single_owner is not True:
            raise ValueError('Explicit single-owner deployment required')
        kb_id = _ID.validate_python(kb_id)
        from agentic_rag.registry import session_maintenance
        with self._maintenance_lock:
            if kb_id in self._maintenance_contexts:
                raise SessionConflict('Maintenance context is still active')
            if any(op.scope.kb_id == kb_id for op in self._active_query_operations.values()):
                raise SessionConflict('Local operations have not drained')
            with self._transaction() as repo:
                repo.get_knowledge_base(kb_id)
                session_maintenance.install(repo._db, self)
                session_maintenance.set_closed(repo._db, kb_id, False)

    @contextmanager
    def maintenance(self, kb_id, *, single_owner=False):
        """Own a drained maintenance window; draining failures leave admission closed."""
        kb_id = _ID.validate_python(kb_id)
        with self._maintenance_lock:
            if kb_id in self._maintenance_contexts:
                raise SessionConflict('Maintenance context is still active')
            if not self.begin_maintenance(kb_id, single_owner=single_owner):
                raise SessionConflict('Local operations have not drained; admission remains closed')
            self._maintenance_contexts.add(kb_id)
        try:
            yield
        finally:
            with self._maintenance_lock:
                self._maintenance_contexts.remove(kb_id)
                self.end_maintenance(kb_id, single_owner=single_owner)

    @classmethod
    def for_offline_tests(cls, registry, store, backend, *, clock=None):
        obj = cls(registry, store)
        obj._publication = PublicationService.for_offline_tests(registry, store, backend)
        if clock is not None:
            obj._clock = clock
        return obj

    @classmethod
    def for_verified_publication(cls, registry, store, *, kb_id, publication_id,
                                 generation_id, namespace, url, cluster_uuid,
                                 index_uuid, manifest_sha256):
        """Bind one explicit production publication to the real readback verifier.

        Pins are trusted application configuration, not caller-provided query scope.
        A new service is required for another publication; old services retain
        their original verifier and can continue resolving their pinned sessions.
        """
        from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
        obj = cls(registry, store)
        backend = VerifiedOpenSearchBackend(service=obj._publication, kb_id=kb_id,
            publication_id=publication_id, generation_id=generation_id, namespace=namespace,
            url=url, cluster_uuid=cluster_uuid, index_uuid=index_uuid, manifest_sha256=manifest_sha256)
        obj._publication.bind_verified_opensearch(backend)
        return obj

    @contextmanager
    def _transaction(self):
        with self.registry.connection() as db:
            with stage('session_lock_ms'):
                db.execute('BEGIN IMMEDIATE')
            migrations.check_current(db)
            repo = SessionRepositories(db)
            self._publication._environment(repo)
            # A raw ACTIVE row is never sufficient for production authorization.
            if self._publication._mode != 'offline-test' and self._publication._backend is None:
                raise IndexNotVerified('Production Session admission requires a real trusted IndexBackend')
            yield repo
            db.commit()

    @staticmethod
    def _token(token):
        # Entropy is the trusted caller's responsibility; never log this value.
        if not isinstance(token, str) or not 32 <= len(token) <= 256 or not token.isascii():
            raise KBScopeViolation('A random opaque Lease owner token is required')
        return hashlib.sha256(token.encode('ascii')).hexdigest()

    @staticmethod
    def _ttl(ttl):
        if type(ttl) is not int or not 1 <= ttl <= 3600:
            raise ValueError('TTL must be an integer in 1..3600 seconds')
        return ttl * 1_000_000

    def _clock_us(self):
        dt = self._clock()
        if not isinstance(dt, datetime) or dt.tzinfo is None or dt.utcoffset() is None:
            raise ValueError('Trusted clock must return a timezone-aware datetime')
        delta = dt.astimezone(timezone.utc) - datetime(1970, 1, 1, tzinfo=timezone.utc)
        now = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
        if now < 0:
            raise ValueError('Clock before epoch')
        return now

    def _now(self, repo, seen=0):
        now = self._clock_us()
        last = max(seen, repo._db.execute('SELECT last_seen FROM session_clock WHERE singleton=1').fetchone()[0])
        # Persist observed expiry/rollback as terminal states, including sessions
        # other than the current request. A rollback revokes all active leases.
        rollback = now < last
        repo._db.execute('''UPDATE query_sessions SET state=?,revision=revision+1
            WHERE state='active' AND (? OR expires_at<=?)''',
            ('revoked' if rollback else 'expired', int(rollback), now))
        repo._db.execute('UPDATE session_clock SET last_seen=? WHERE singleton=1', (max(now, last),))
        return now, rollback

    def _observe(self, repo, kb_id, session_id, hashed, seen=0):
        repo.session(kb_id, session_id, hashed)  # authenticate before global state changes
        self._now(repo, seen)
        row = repo.session(kb_id, session_id, hashed)
        if repo.get_knowledge_base(kb_id).status != 'active' and row['state'] == 'active':
            repo.transition(row, 'revoked')
        return repo.session(kb_id, session_id, hashed)

    @staticmethod
    def _active(row):
        if row['state'] != 'active':
            raise StaleQuerySession('Session Lease is closed, expired, or revoked')

    @timed('session_auth_ms','session_auth_checks')
    def get_session(self, kb_id, session_id, *, token):
        """Authenticated current lifecycle status; never a query authorization."""
        return self._record_session(kb_id, session_id, self._token(token))

    def _record_session(self, kb_id, session_id, hashed, seen=0):
        with self._transaction() as repo:
            return repo.snapshot(self._observe(repo, kb_id, session_id, hashed, seen))

    @timed('session_auth_ms','session_auth_checks')
    def _live_session(self, kb_id, session_id, *, token):
        """The same live check as get_session, without writing for a healthy Lease.

        Every call still reads the Registry and the clock, so expiry, close,
        revocation or a disabled KB take effect at once. Anything but a healthy
        Lease goes through the recording path. Operation entry and exit always
        record, which keeps the persisted clock moving.
        """
        hashed, operation = self._token(token), self._query_context.get()
        seen = operation.seen if type(operation) is _QueryOperation else 0
        with self.registry.connection() as db:
            db.execute('BEGIN')
            repo = SessionRepositories(db)
            self._publication._environment(repo)
            if self._publication._mode != 'offline-test' and self._publication._backend is None:
                raise IndexNotVerified('Production Session admission requires a real trusted IndexBackend')
            row = repo.session(kb_id, session_id, hashed)
            last = max(seen, db.execute('SELECT last_seen FROM session_clock WHERE singleton=1').fetchone()[0])
            now = self._clock_us()
            healthy = (row['state'] == 'active' and last <= now < row['expires_at']
                       and repo.get_knowledge_base(kb_id).status == 'active')
            result = repo.snapshot(row)
        if not healthy:
            return self._record_session(kb_id, session_id, hashed, seen)
        if type(operation) is _QueryOperation:
            operation.seen = max(operation.seen, now)
        return result

    @_serialized_admission
    def create_session(self, kb_id, *, operation_id, token, ttl_seconds=60):
        kb_id, operation_id = _ID.validate_python(kb_id), _ID.validate_python(operation_id)
        ttl, hashed = self._ttl(ttl_seconds), self._token(token)
        payload = canonical(dict(kb_id=kb_id, ttl_seconds=ttl_seconds, token_sha256=hashed)).decode()
        for _ in range(8):
            with self._transaction() as repo:
                prior = repo._find('query_sessions', dict(create_operation_id=operation_id))
                if prior is not None:
                    if prior['create_request'] != payload:
                        raise SessionConflict('Create operation reused for different semantics')
                    # Replay returns the same Session, including its current terminal state.
                    result = repo.snapshot(self._observe(repo, kb_id, prior['session_id'], hashed))
                    head = None
                else:
                    from agentic_rag.registry.session_maintenance import require_open as require_maintenance_open
                    require_maintenance_open(repo._db, kb_id)
                    from agentic_rag.registry.maintenance_admission import require_open as require_admission_open
                    require_admission_open(repo._db, kb_id)
                    if self._publication._mode == 'offline-test':
                        from agentic_rag.registry.offline_drop_gate import require_open
                        require_open(repo._db, kb_id)
                    else:
                        from agentic_rag.registry.production_drop_gate import require_open
                        require_open(repo._db, kb_id)
                    if repo.get_knowledge_base(kb_id).status != 'active':
                        raise IndexNotVerified('KB is disabled')
                    head = repo.get_head(kb_id)
                    if head.active_publication_id is None:
                        raise IndexNotVerified('KB has no ACTIVE Publication')
            if head is None:
                return result
            manifest, env, _proof = self._publication.query_publication(kb_id, head.active_publication_id)
            error = None
            with self._transaction() as repo:
                # A concurrent retry may have committed while files were checked.
                if repo._find('query_sessions', dict(create_operation_id=operation_id)) is not None:
                    continue
                from agentic_rag.registry.session_maintenance import require_open as require_maintenance_open
                require_maintenance_open(repo._db, kb_id)
                from agentic_rag.registry.maintenance_admission import require_open as require_admission_open
                require_admission_open(repo._db, kb_id)
                if self._publication._mode == 'offline-test':
                    from agentic_rag.registry.offline_drop_gate import require_open
                    require_open(repo._db, kb_id)
                else:
                    from agentic_rag.registry.production_drop_gate import require_open
                    require_open(repo._db, kb_id)
                if repo.get_head(kb_id) != head:
                    continue
                if repo.get_knowledge_base(kb_id).status != 'active':
                    raise IndexNotVerified('KB is disabled')
                now, rollback = self._now(repo)
                if rollback:
                    error = StaleQuerySession('Clock rollback: active leases revoked; creation denied')
                else:
                    data = dict(session_id=uuid4().hex, lease_id=uuid4().hex,
                        create_operation_id=operation_id, create_request=payload, token_sha256=hashed,
                        kb_id=kb_id, publication_id=manifest.publication_id,
                        generation_id=manifest.generation.generation_id, manifest_sha256=manifest.sha256,
                        environment=env['mode'], namespace=env['namespace'], pinned_head_revision=head.revision,
                        created_at=now, expires_at=now+ttl, max_expires_at=now+MAX_LIFETIME_US,
                        revision=0, state='active')
                    repo._insert('query_sessions', dict(session_id=data['session_id']), data)
                    result = repo.snapshot(data)
            if error:
                raise error
            return result
        raise SessionConflict('Head/create operation changed repeatedly; retry the same operation')

    @timed('repository_validation_ms','scope_resolutions')
    @_serialized_admission
    def resolve_session(self, kb_id, session_id, *, token):
        hashed = self._token(token)
        current = self._live_session(kb_id, session_id, token=token)
        self._active(current.model_dump())
        manifest, env, proof = self._publication.query_publication(kb_id, current.publication_id)
        # Revalidate after file/backend IO: expiry or close during that IO wins.
        with self._transaction() as repo:
            row = self._observe(repo, kb_id, session_id, hashed)
            result = repo.snapshot(row)
            binding = (manifest.generation.generation_id, manifest.sha256, env['mode'], env['namespace'])
            if binding != (row['generation_id'], row['manifest_sha256'], row['environment'], row['namespace']):
                raise KBScopeViolation('Pinned Publication/Generation/environment mismatch')
        self._active(result.model_dump())
        return PinnedQueryScope(**{k: getattr(result, k) for k in (
            'kb_id','publication_id','generation_id','session_id','lease_id','manifest_sha256',
            'environment','namespace','pinned_head_revision')},
            physical_index_name=manifest.generation.physical_index_name,
            backend_id=proof.backend_id, backend_revision=proof.backend_revision)

    @timed('repository_validation_ms','scope_validation_calls')
    def validate_scope(self, kb_id, scope, *, token):
        """Validate pinned identity and live authorization; a scope grants no authority.

        Only internally admitted query operations may use _validate_search_scope.
        """
        scope = _validated(PinnedQueryScope, scope)
        actual = self.resolve_session(kb_id, scope.session_id, token=token)
        if actual != scope:
            raise KBScopeViolation('Scope differs from current trusted Session resolution')
        return actual

    def _backend_binding(self):
        backend = getattr(self._publication, '_backend', None)
        return (id(self._publication), id(backend), type(backend),
                *(getattr(backend, name, None) for name in (
                    'service', 'kb_id', 'publication_id', 'generation_id', 'namespace',
                    'url', 'cluster_uuid', 'index_uuid', 'manifest_sha256')))

    @contextmanager
    def _query_operation(self, kb_id, scope, *, token):
        from agentic_rag.registry.maintenance_admission import operation
        with operation(self._publication, kb_id, 'query'):
            with self._tracked_query_operation(kb_id, scope, token=token) as manifest:
                yield manifest

    @contextmanager
    def _tracked_query_operation(self, kb_id, scope, *, token):
        """Internal admission boundary: live authorization encloses one tool call.

        No supplied context/proof is accepted. The yielded manifest is data only;
        pinned Search finds its authority in this service's live ContextVar.
        """
        if self._query_context.get() is not None:
            raise KBScopeViolation('Nested query operations are not supported')
        with self._maintenance_lock:
            scope = deepcopy(self.validate_scope(kb_id, scope, token=token))
            manifest = self._publication._get_manifest_graph(kb_id, scope.publication_id)
            self._check_operation_manifest(scope, manifest)
            state = _QueryOperation(self, scope, manifest, self._token(token), self._backend_binding())
            self._active_query_operations[id(state)] = state
        marker = self._query_context.set(state)
        try:
            yield manifest
        finally:
            # Invalidate copied contexts and recheck authorization at handoff.
            self._query_context.reset(marker)
            try:
                self.validate_scope(kb_id, scope, token=token)
                if self._backend_binding() != state.backend_binding:
                    raise KBScopeViolation('Backend binding changed during query')
            finally:
                with self._maintenance_lock:
                    state.active = False
                    self._active_query_operations.pop(id(state), None)

    @staticmethod
    def _check_operation_manifest(scope, manifest):
        if (manifest.sha256 != scope.manifest_sha256
                or manifest.generation.generation_id != scope.generation_id
                or manifest.generation.physical_index_name != scope.physical_index_name):
            raise KBScopeViolation('Manifest differs from pinned scope')

    def _search_snapshot(self, kb_id, session_id, *, token):
        """Return a live authenticated operation snapshot, or no optimization.

        Outside a trusted operation the caller must retain full resolution.
        This is not a public token/context injection API.
        """
        state = self._query_context.get()
        if state is None:
            return None
        if (type(state) is not _QueryOperation
                or self._active_query_operations.get(id(state)) is not state
                or state.owner is not self or not state.active
                or self._token(token) != state.token_hash
                or (kb_id, session_id) != (state.scope.kb_id, state.scope.session_id)
                or self._backend_binding() != state.backend_binding):
            raise KBScopeViolation('Invalid query operation binding')
        snap = self._live_session(kb_id, session_id, token=token)
        if snap.state != 'active':
            raise StaleQuerySession('Session is no longer active')
        for field in ('kb_id', 'publication_id', 'generation_id', 'session_id', 'lease_id',
                      'manifest_sha256', 'environment', 'namespace', 'pinned_head_revision'):
            if getattr(snap, field) != getattr(state.scope, field):
                raise KBScopeViolation('Session binding changed during query')
        self._check_operation_manifest(state.scope, state.manifest)
        return state.scope, state.manifest

    def _validate_search_scope(self, kb_id, scope, *, token):
        snapshot = self._search_snapshot(kb_id, scope.session_id, token=token)
        if snapshot is None:
            return self.validate_scope(kb_id, scope, token=token)
        if snapshot[0] != scope:
            raise KBScopeViolation('Search scope differs from operation')
        return scope

    def renew_session(self, kb_id, session_id, *, token, operation_id, expected_revision, ttl_seconds=60):
        operation_id = _ID.validate_python(operation_id)
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValueError('Nonnegative integer Lease revision required')
        ttl, hashed = self._ttl(ttl_seconds), self._token(token)
        payload = canonical(dict(kb_id=kb_id, session_id=session_id,
            expected_revision=expected_revision, ttl_seconds=ttl_seconds)).decode()
        error = None
        with self._transaction() as repo:
            row = self._observe(repo, kb_id, session_id, hashed)
            prior = repo._find('session_operations', dict(operation_id=operation_id))
            if prior is not None and (prior['session_id'] != session_id or prior['request_json'] != payload):
                error = SessionConflict('Renew operation reused for different semantics')
            elif row['state'] != 'active':
                error = StaleQuerySession('Cannot renew a terminal Lease, including replay')
            elif prior is not None:
                # Historical receipt, NOT authorization. Does not extend again.
                result = SessionSnapshot.model_validate_json(prior['result_json'])
            elif row['revision'] != expected_revision:
                error = SessionConflict('Lease revision changed')
            else:
                if self._publication._mode == 'offline-test':
                    from agentic_rag.registry.offline_drop_gate import require_open
                    require_open(repo._db, kb_id)
                expiry = min(row['expires_at'] + ttl, row['max_expires_at'])
                if expiry == row['expires_at']:
                    error = SessionConflict('Maximum cumulative Lease lifetime reached')
                else:
                    result = repo.snapshot(repo.transition(row, 'active', expires_at=expiry))
                    repo._insert('session_operations', dict(operation_id=operation_id), dict(
                        operation_id=operation_id, session_id=session_id, request_json=payload,
                        result_json=result.model_dump_json()))
        if error:
            raise error
        return result

    def close_session(self, kb_id, session_id, *, token):
        hashed = self._token(token)
        with self._transaction() as repo:
            row = self._observe(repo, kb_id, session_id, hashed)
            if row['state'] == 'active':
                row = repo.transition(row, 'closed')
            result = repo.snapshot(row)
        return result
