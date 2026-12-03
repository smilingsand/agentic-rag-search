"""Persistent snapshots, never stand-alone query permits. Times are UTC microseconds."""
from typing import Literal
from pydantic import Field
from agentic_rag.domain.contracts import Model, Id, Sha256, QueryScope, ContractError


class SessionConflict(ContractError):
    """Operation reuse or stale Lease revision."""


class PinnedQueryScope(QueryScope):
    manifest_sha256: Sha256
    environment: Literal['production', 'offline-test']
    namespace: Id
    pinned_head_revision: int = Field(gt=0)
    physical_index_name: Id
    backend_id: Id
    backend_revision: Id


class SessionSnapshot(Model):
    session_id: Id
    lease_id: Id
    kb_id: Id
    publication_id: Id
    generation_id: Id
    manifest_sha256: Sha256
    environment: Literal['production', 'offline-test']
    namespace: Id
    pinned_head_revision: int = Field(gt=0)
    created_at: int = Field(ge=0)
    expires_at: int = Field(gt=0)
    max_expires_at: int = Field(gt=0)
    revision: int = Field(ge=0)
    state: Literal['active', 'closed', 'expired', 'revoked']
