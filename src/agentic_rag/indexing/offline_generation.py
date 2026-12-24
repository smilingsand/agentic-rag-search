"""Full-generation readback for the isolated Pending publisher. No HTTP adapter."""
from typing import Protocol

from agentic_rag.domain.contracts import Id, Model, Sha256
from agentic_rag.publication.index_validation import IndexEvidence, IndexNotVerified
from agentic_rag.publication.manifest import canonical, digest
from .generation_documents import _materialize, compare_documents, index_spec


class IndexTarget(Model):
    namespace: Id
    cluster_uuid: Id
    kb_id: Id
    publication_id: Id
    generation_id: Id
    physical_index_name: Id
    manifest_sha256: Sha256


class OfflineIndexIO(Protocol):
    """Injected synthetic IO. Creation is exclusive; all mutations compare target and UUID."""
    cluster_uuid: str

    def create(self, target: IndexTarget, mapping: dict) -> str: ...
    def write(self, target: IndexTarget, uuid: str, documents: dict) -> None: ...
    def seal(self, target: IndexTarget, uuid: str) -> None: ...
    def read(self, target: IndexTarget) -> dict: ...


class OfflineGenerationVerifier:
    def __init__(self, store, io: OfflineIndexIO):
        self.store = store
        self.io = io

    def target(self, manifest, namespace):
        return IndexTarget(namespace=namespace, cluster_uuid=self.io.cluster_uuid, kb_id=manifest.kb_id,
                           publication_id=manifest.publication_id, generation_id=manifest.generation.generation_id,
                           physical_index_name=manifest.generation.physical_index_name, manifest_sha256=manifest.sha256)

    def inspect(self, manifest, target, *, sealed, uuid=None):
        if target != self.target(manifest, target.namespace):
            raise IndexNotVerified('Cluster or target identity changed')
        data = self.io.read(target)
        fields = {'target', 'uuid', 'sealed', 'mapping', 'documents', 'errors'}
        if (type(data) is not dict or set(data) != fields or data['errors'] != []
                or data['target'] != target.model_dump() or not isinstance(data['uuid'], str)
                or not data['uuid'].strip() or data['uuid'] in ('_na_', '*')
                or (uuid is not None and data['uuid'] != uuid)
                or data['sealed'] is not sealed or canonical(data['mapping']) != canonical(index_spec(manifest.definition.schema_version))):
            raise IndexNotVerified('Readback identity, mapping or seal differs')
        compare_documents(_materialize(manifest, self.store), data['documents'])
        definition = dict(definition=manifest.definition.model_dump(), generation=manifest.generation.model_dump())
        return IndexEvidence(environment='offline-test', namespace=target.namespace, backend_id='offline-full-generation',
                             backend_revision=digest(canonical(data)), kb_id=manifest.kb_id,
                             publication_id=manifest.publication_id, generation_id=target.generation_id,
                             physical_index_name=target.physical_index_name, manifest_sha256=manifest.sha256,
                             generation_sha256=digest(canonical(definition)), unit_set_sha256=manifest.unit_set_sha256)

    def validate(self, manifest, namespace):
        """Session audits use the same readback; sealed evidence also pins the physical UUID."""
        return self.inspect(manifest, self.target(manifest, namespace), sealed=True)
