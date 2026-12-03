"""Index admission boundary. No production IndexBackend is implemented in M2-A.

Offline evidence is deliberately a different environment, never production READY.
Only the explicit codex-restricted test service accepts an offline backend.
"""
from typing import Literal, Protocol

from agentic_rag.domain.contracts import ContractError, Id, Model, Sha256
from .manifest import canonical, digest


class IndexNotVerified(ContractError):
    """No current, trusted proof for the exact candidate index."""


def verify_index_for_ready(audit, *, environment):
    """Production has no trusted backend; diagnostics cannot grant READY."""
    raise IndexNotVerified('No trusted production IndexBackend is implemented; diagnostic audit is not READY evidence')


class IndexEvidence(Model):
    environment: Literal['offline-test']
    namespace: Id
    backend_id: Id
    backend_revision: Id
    kb_id: Id
    publication_id: Id
    generation_id: Id
    physical_index_name: Id
    manifest_sha256: Sha256
    generation_sha256: Sha256
    unit_set_sha256: Sha256


class OfflineIndexBackend(Protocol):
    """Test implementations live outside src; validation must check exact content.

    A bool, a fake READY flag, or count-only validation is never accepted.
    The backend must reject missing/unsealed/mutated target data on every call.
    """
    def validate(self, manifest, namespace: str) -> IndexEvidence: ...


def check_evidence(manifest, namespace, evidence, *, environment='offline-test', backend=None):
    expected_type = IndexEvidence if environment == 'offline-test' else ProductionIndexEvidence
    if environment not in ('offline-test', 'production') or type(evidence) is not expected_type:
        raise IndexNotVerified('Typed index evidence required; bool READY is not proof')
    evidence = expected_type.model_validate(evidence.model_dump())
    expected = dict(environment=environment, namespace=namespace,
        kb_id=manifest.kb_id, publication_id=manifest.publication_id,
        generation_id=manifest.generation.generation_id,
        physical_index_name=manifest.generation.physical_index_name,
        manifest_sha256=manifest.sha256,
        generation_sha256=digest(canonical(dict(definition=manifest.definition.model_dump(),
                                               generation=manifest.generation.model_dump()))),
        unit_set_sha256=manifest.unit_set_sha256)
    if any(getattr(evidence, key) != value for key, value in expected.items()):
        raise IndexNotVerified('Index evidence is not bound to this exact candidate')
    if environment == 'production':
        if backend is None or (evidence.cluster_uuid, evidence.index_uuid) != (backend.cluster_uuid, backend.index_uuid):
            raise IndexNotVerified('Index UUID or cluster UUID differs from trusted pin')
        if evidence.document_count != len(manifest.units_view().units) or evidence.document_count < 1:
            raise IndexNotVerified('Evidence document count differs from candidate')
        revision = digest(canonical({'cluster_uuid': evidence.cluster_uuid, 'index_uuid': evidence.index_uuid,
            'manifest_sha256': evidence.manifest_sha256,
            'mapping_settings_sha256': evidence.observed_mapping_settings_sha256,
            'documents_sha256': evidence.observed_documents_sha256}))
        if evidence.backend_revision != revision:
            raise IndexNotVerified('Evidence observed digest mismatch')
    return evidence


class ProductionIndexEvidence(Model):
    """Pinned server readback; only a trusted service may consume this value.

    A model instance or serialized JSON is not an authorization capability.
    PublicationService must obtain fresh evidence from its bound verifier.
    """
    environment: Literal['production']
    namespace: Id
    backend_id: Literal['opensearch-verified']
    backend_revision: Id
    kb_id: Id
    publication_id: Id
    generation_id: Id
    physical_index_name: Id
    manifest_sha256: Sha256
    generation_sha256: Sha256
    unit_set_sha256: Sha256
    cluster_uuid: Id
    index_uuid: Id
    observed_mapping_settings_sha256: Sha256
    observed_documents_sha256: Sha256
    document_count: int
