"""Full-KB M2 candidate preparation, without index or READY authority."""
from agentic_rag.domain.contracts import VersionRef
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.version_chain import latest_version
from agentic_rag.publication import PublicationService, Selection
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.repositories import CoreRepositories


class CandidateSelectionError(ValueError):
    pass


def _read_graph(registry, kb_id, excluded=()):
    """Capture the complete graph in a single SQLite read snapshot."""
    with registry.connection() as db:
        db.execute('BEGIN')
        return read_graph_in_transaction(db, kb_id, excluded)


def read_graph_in_transaction(db, kb_id, excluded=()):
    """Read full graph under the caller's existing SQLite transaction."""
    if not db.in_transaction:
        raise RuntimeError('Full-KB graph check requires an existing transaction')
    repo = CoreRepositories(db)
    kb = repo.get_knowledge_base(kb_id)
    if kb.status != 'active':
        raise CandidateSelectionError('KB is disabled')
    documents = tuple(d for d in repo.list_effective_documents(kb_id) if d.document_id not in excluded)
    if not documents:
        raise CandidateSelectionError('An empty KB cannot form a candidate')
    graph = []
    for document in documents:
        last = latest_version(db, kb_id, document.document_id)
        if last is None:
            raise CandidateSelectionError('Document has no Source Version')
        ref = VersionRef(kb_id=kb_id, document_id=document.document_id, version_id=last['version_id'])
        version = repo.get_document_version(ref)
        revisions = repo.list_processing_revisions(ref)
        assets = repo.list_derived_assets(ref)
        units = repo.list_retrieval_units(ref)
        if len(revisions) != 1:
            raise CandidateSelectionError('Current Version needs exactly one unambiguous Processing Revision')
        revision = revisions[0]
        if len(units) != 1 or units[0].kind != 'whole_document' or units[0].locator != 'whole':
            raise CandidateSelectionError('Current Version needs exactly one Whole Document Unit')
        unit = units[0]
        selected = tuple(a for a in assets if a.processing_revision_id == revision.revision_id)
        if (unit.ref.content_revision_id != revision.revision_id or not selected
                or sum(a.kind == 'markdown' and a.ref == unit.ref.content_asset for a in selected) != 1):
            raise CandidateSelectionError('Unit and Revision content do not match')
        selection = Selection(version=ref, revision_id=revision.revision_id,
                              units=(unit.ref,), derived_assets=tuple(a.ref for a in selected))
        graph.append((document, version, revision, selected, unit, selection))
    return tuple(graph)


def collect_full_kb(service, kb_id, excluded=()):
    """Verify registered Source/Derived bytes and return exact M2 Selections.

    This snapshot does not prevent later updates and is not READY evidence.
    Multiple processing revisions are rejected until an authoritative selection
    policy exists; no latest-by-ID guess is made.
    """
    if type(service) is not PublicationService:
        raise CandidateSelectionError('A formal PublicationService is required')
    graph = _read_graph(service.registry, kb_id, excluded)
    persistence = DocumentPersistence(service.registry, service.store)
    for _document, version, _revision, assets, _unit, _selection in graph:
        persistence.read_registered_source(version.ref)
        for asset in assets:
            persistence.read_registered_derived(version.ref, asset.ref.asset_id)
    if _read_graph(service.registry, kb_id, excluded) != graph:
        raise RegistryConflict('KB changed while verifying its snapshot')
    return tuple(item[-1] for item in graph)


def prepare_full_kb_candidate(service, *, definition, generation, publication_id, expected_head, delete_document_id=None):
    """Persist an M2 PREPARING candidate; this never validates or activates it."""
    if definition.kb_id != generation.kb_id or expected_head.kb_id != definition.kb_id:
        raise CandidateSelectionError('KB scope mismatch')
    excluded = (delete_document_id,) if delete_document_id else ()
    if delete_document_id:
        from agentic_rag.registry.withdrawals import validate_delete_target
        with service.registry.connection() as db:
            validate_delete_target(db, definition.kb_id, delete_document_id, expected_head)
    before = collect_full_kb(service, definition.kb_id, excluded)
    service.register_index(definition, generation)
    service.prepare(kb_id=definition.kb_id, publication_id=publication_id,
                    generation_id=generation.generation_id, expected_head=expected_head, selections=before, delete_document_id=delete_document_id)
    manifest = service.get_manifest(definition.kb_id, publication_id)
    if collect_full_kb(service, definition.kb_id, excluded) != before:
        raise RegistryConflict('KB changed while preparing candidate; candidate must not be used')
    return manifest


def assert_graph_matches_manifest(db, manifest):
    """Compare metadata under the same write transaction as an eventual CAS."""
    from agentic_rag.registry.withdrawals import candidate_deletions
    excluded = candidate_deletions(db, manifest.kb_id, manifest.publication_id)
    current = tuple(item[:5] for item in read_graph_in_transaction(db, manifest.kb_id, excluded))
    selected = tuple((e.document, e.version, e.revision, e.derived_assets, e.units[0])
                     for e in manifest.entries if len(e.units) == 1)
    if current != selected:
        raise RegistryConflict('Candidate no longer matches the complete current KB')


def assert_candidate_current(service, manifest):
    """Fail closed if a saved manifest no longer covers the current full KB."""
    manifest = service.get_manifest(manifest.kb_id, manifest.publication_id)
    from agentic_rag.registry.withdrawals import candidate_deletions
    with service.registry.connection() as db:
        excluded = candidate_deletions(db, manifest.kb_id, manifest.publication_id)
    collect_full_kb(service, manifest.kb_id, excluded)
    with service.registry.connection() as db:
        db.execute('BEGIN')
        assert_graph_matches_manifest(db, manifest)
    return manifest
