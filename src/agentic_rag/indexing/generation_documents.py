"""Pure M3-A BM25 index materialization; no network or READY authority.

The caller must obtain a verified M2 manifest. This module deliberately does
not open an HTTP connection or assert production readiness.
"""
from agentic_rag.publication.manifest import PublicationManifest, canonical, digest
from agentic_rag.publication.service import PublicationService, physical_index_name


class IndexMaterializationError(ValueError):
    pass


def index_spec():
    return {
        'settings': {'number_of_shards': 1, 'number_of_replicas': 0},
        'mappings': {'dynamic': 'strict', 'properties': {
            'kb_id': {'type': 'keyword'}, 'publication_id': {'type': 'keyword'},
            'generation_id': {'type': 'keyword'}, 'document_id': {'type': 'keyword'},
            'version_id': {'type': 'keyword'}, 'revision_id': {'type': 'keyword'},
            'unit_id': {'type': 'keyword'}, 'asset_sha256': {'type': 'keyword'},
            'text': {'type': 'text', 'analyzer': 'standard', 'similarity': 'BM25'},
        }},
    }


def materialize(service, *, kb_id, publication_id, generation_id):
    """Load the exact candidate through the M2 Registry and verify its assets.

    A materialized candidate is not index evidence or a query permit. The
    caller must build an immutable generation and separately verify it.
    """
    if type(service) is not PublicationService:
        raise IndexMaterializationError('A formal PublicationService is required')
    manifest = service.get_manifest(kb_id, publication_id)
    if manifest.generation.generation_id != generation_id:
        raise IndexMaterializationError('Generation does not match the registered candidate')
    documents = _materialize(manifest, service.store)
    if service.get_manifest(kb_id, publication_id) != manifest:
        raise IndexMaterializationError('Candidate changed during materialization')
    return documents


def _materialize(manifest, store):
    """Produce deterministic full-source documents for one exact manifest.

    Only whole-document units are supported: interpreting a section as the
    entire asset would break source/hash alignment. No writes are performed.
    """
    from agentic_rag.publication.manifest_v2 import PublicationManifestV2
    if type(manifest) not in (PublicationManifest, PublicationManifestV2):
        raise IndexMaterializationError('Unknown manifest type')
    m = type(manifest).model_validate(manifest.model_dump())
    if m.generation.physical_index_name != physical_index_name(m.definition, m.generation.generation_number):
        raise IndexMaterializationError('Untrusted physical generation name')
    if m.definition.backend != 'opensearch' or m.definition.strategy != 'bm25':
        raise IndexMaterializationError('Expected OpenSearch BM25 definition')
    documents = {}
    for entry in m.entries:
        for unit in entry.units:
            if unit.kind != 'whole_document' or unit.locator != 'whole':
                raise IndexMaterializationError('Only whole-document units supported')
            ref = unit.ref
            content = store.read_asset(m.kb_id, ref.content_asset)
            if digest(content) != ref.content_asset.sha256:
                raise IndexMaterializationError('Unit content hash mismatch')
            try:
                text = content.decode('utf-8')
            except UnicodeDecodeError as exc:
                raise IndexMaterializationError('Unit content is not UTF-8') from exc
            if not text.strip():
                raise IndexMaterializationError('Empty unit')
            identifier = 'u-' + digest(canonical(ref.model_dump(mode='json')))
            if identifier in documents:
                raise IndexMaterializationError('Duplicate unit identity')
            documents[identifier] = {
                'kb_id': m.kb_id, 'publication_id': m.publication_id,
                'generation_id': m.generation.generation_id,
                'document_id': ref.version.document_id, 'version_id': ref.version.version_id,
                'revision_id': ref.content_revision_id, 'unit_id': ref.unit_id,
                'asset_sha256': ref.content_asset.sha256, 'text': text,
            }
    return dict(sorted(documents.items()))


def compare_documents(expected, observed):
    """Exact set and payload equality, not a production READY proof."""
    if type(observed) is not dict or observed != expected:
        raise IndexMaterializationError('Index content differs from candidate')
