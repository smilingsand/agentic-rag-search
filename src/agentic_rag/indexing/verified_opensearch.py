"""OpenSearch-backed production evidence calculation for a pinned candidate.

This component performs read-only HTTP verification. PublicationService may
bind it explicitly; constructing its result alone cannot grant READY.
The caller must protect the pin and use a trusted local cluster and operator;
write blocks are operational safeguards, not protection against administrators.
"""
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.publication.index_validation import ProductionIndexEvidence, IndexNotVerified
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.publication.service import PublicationService


class VerifiedOpenSearchBackend:
    """Reverify one explicitly pinned, sealed M2 generation on each call.

    No HTTP transport can be supplied through this production interface. It
    performs no write, and does not infer the target UUID from a live index.
    """
    def __init__(self, *, service, kb_id, publication_id, generation_id, namespace,
                 url, cluster_uuid, index_uuid, manifest_sha256):
        if type(service) is not PublicationService or service._mode != 'production':
            raise IndexNotVerified('Production PublicationService required')
        self.service = service
        self.kb_id = kb_id
        self.publication_id = publication_id
        self.generation_id = generation_id
        self.namespace = namespace
        self.url = url
        self.cluster_uuid = cluster_uuid
        self.index_uuid = index_uuid
        self.manifest_sha256 = manifest_sha256

    def validate(self, manifest, namespace):
        return self._validate(manifest, namespace, require_current=True)

    def validate_published(self, manifest, namespace):
        """Verify immutable pinned bytes; do not substitute the latest KB graph."""
        return self._validate(manifest, namespace, require_current=False)

    def _validate(self, manifest, namespace, *, require_current):
        if (namespace != self.namespace or manifest.kb_id != self.kb_id
                or manifest.publication_id != self.publication_id
                or manifest.generation.generation_id != self.generation_id
                or manifest.sha256 != self.manifest_sha256):
            raise IndexNotVerified('Backend pin does not match candidate')
        client = M3AOpenSearch.reopen_sealed(
            service=self.service, kb_id=self.kb_id, publication_id=self.publication_id,
            generation_id=self.generation_id, environment='production', namespace=self.namespace,
            url=self.url, cluster_uuid=self.cluster_uuid,
            expected_manifest_sha256=self.manifest_sha256, expected_index_uuid=self.index_uuid)
        try:
            observed = client.revalidate_sealed(self.index_uuid, require_current=require_current)
        finally:
            client.close()
        generation_hash = digest(canonical(dict(definition=manifest.definition.model_dump(),
                                                generation=manifest.generation.model_dump())))
        return ProductionIndexEvidence(
            environment='production', namespace=namespace, backend_id='opensearch-verified',
            backend_revision=digest(canonical({'cluster_uuid': observed.cluster_uuid,
                'index_uuid': observed.index_uuid, 'manifest_sha256': observed.manifest_sha256,
                'mapping_settings_sha256': observed.observed_mapping_settings_sha256,
                'documents_sha256': observed.observed_documents_sha256})),
            kb_id=manifest.kb_id, publication_id=manifest.publication_id,
            generation_id=manifest.generation.generation_id,
            physical_index_name=manifest.generation.physical_index_name,
            manifest_sha256=manifest.sha256, generation_sha256=generation_hash,
            unit_set_sha256=manifest.unit_set_sha256, cluster_uuid=observed.cluster_uuid,
            index_uuid=observed.index_uuid,
            observed_mapping_settings_sha256=observed.observed_mapping_settings_sha256,
            observed_documents_sha256=observed.observed_documents_sha256,
            document_count=observed.document_count)
