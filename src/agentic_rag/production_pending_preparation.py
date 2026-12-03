"""Explicit R2a-8 isolated production preparation, without publication."""
from agentic_rag.ingestion.c_admin import capture
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.kb_storage import _production_targets
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry.pending import PendingService


def open_preparation(root, *, namespace, cluster_uuid):
    registry, store = _production_targets(root)
    pub = PublicationService(registry, store)
    pending = PendingService.for_isolated_production(pub, ttl_us=3_600_000_000,
        namespace=namespace, cluster_uuid=cluster_uuid, enabled=True)
    return PendingCPreparation(pending)


def prepare_insert(prep, *, kb_id, paths):
    """Capture a whole batch and return prepared state, never READY or HEAD."""
    head = prep.pub.get_head(kb_id)
    changes = []
    for path in paths:
        profile = {'.md':'markdown', '.docx':'docx-fallback', '.pdf':'docling'}.get(path.suffix.lower())
        if profile is None:
            raise ValueError('Unsupported independent file format')
        changes.append(dict(action='insert', name=path.name, source_sha256=digest(capture(path)), processing_profile=profile))
    cs = prep.pending.register(kb_id, expected_head=head, changes=changes)
    result = {'kb_id':kb_id, 'change_set_id':cs, 'status':'failed', 'stage':'preparation', 'published':False, 'items':[]}
    try:
        prep.enable(kb_id, cs)
        for path in paths:
            try:
                ticket = prep.work_item(kb_id, cs, path.name)
                prep.parse_item(prep.capture_source(ticket, path))
                result['items'].append({'name':path.name, 'status':'ready'})
            except Exception as exc:
                result['items'].append({'name':path.name, 'status':'failed', 'error':f'{type(exc).__name__}: {exc}'})
        if all(item['status']=='ready' for item in result['items']):
            spec = build_candidate_spec(prep, kb_id, cs)
            result.update(status='prepared', base_revision=spec.base.revision, selected_documents=len(spec.entries))
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    return result


def query_published(prep, *, kb_id, text, namespace, cluster_uuid, url):
    """Search an ACTIVE production publication using the pinned Session backend."""
    from agentic_rag.publication.index_validation import ProductionIndexEvidence
    from agentic_rag.query import QueryApplication
    from agentic_rag.registry.publications import PublicationRepositories
    from agentic_rag.sessions import SessionService
    with prep.pub.registry.connection() as db:
        db.execute('BEGIN')
        repo = PublicationRepositories(db)
        env = prep.pub._environment(repo)
        head = repo.get_head(kb_id)
        if head.active_publication_id is None:
            raise ValueError('KB has no ACTIVE publication')
        manifest = prep.pub._load(repo, kb_id, head.active_publication_id, verify_files=False)
        row = repo.evidence(kb_id, manifest.publication_id)
        if row is None or row['environment'] != 'production' or row['namespace'] != namespace or env['namespace'] != namespace:
            raise ValueError('Published production evidence is missing')
        proof = ProductionIndexEvidence.model_validate_json(row['evidence_json'])
        if proof.cluster_uuid != cluster_uuid:
            raise ValueError('Published cluster UUID differs')
    sessions = SessionService.for_verified_publication(prep.pub.registry, prep.store, kb_id=kb_id,
        publication_id=manifest.publication_id, generation_id=manifest.generation.generation_id,
        namespace=namespace, url=url, cluster_uuid=cluster_uuid, index_uuid=proof.index_uuid,
        manifest_sha256=manifest.sha256)
    app = QueryApplication.open(sessions, kb_id=kb_id, ttl_seconds=600)
    try:
        result = app.search_tool.search(text).model_dump(mode='json')
        return {'mode':'isolated-production-pending', 'publication_id':manifest.publication_id,
                'generation_id':manifest.generation.generation_id, 'search':result}
    finally:
        app.close()


def verify_source_publication(prep, *, kb_id, publication_id, namespace, cluster_uuid, url):
    """Fully re-read the exact sealed production source before Compact."""
    from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
    from agentic_rag.publication.index_validation import ProductionIndexEvidence
    from agentic_rag.publication.service import PublicationService
    from agentic_rag.registry.publications import PublicationRepositories
    with prep.pub.registry.connection() as db:
        db.execute('BEGIN')
        repo = PublicationRepositories(db)
        env = prep.pub._environment(repo)
        manifest = prep.pub._load(repo, kb_id, publication_id, verify_files=False)
        row = repo.evidence(kb_id, publication_id)
        if row is None or row['environment'] != 'production' or row['namespace'] != namespace or env['namespace'] != namespace:
            raise ValueError('Source production evidence is missing or mismatched')
        proof = ProductionIndexEvidence.model_validate_json(row['evidence_json'])
        if proof.cluster_uuid != cluster_uuid:
            raise ValueError('Source cluster UUID differs')
    service = PublicationService(prep.pub.registry, prep.store)
    backend = VerifiedOpenSearchBackend(service=service, kb_id=kb_id, publication_id=publication_id,
        generation_id=manifest.generation.generation_id, namespace=namespace, url=url,
        cluster_uuid=cluster_uuid, index_uuid=proof.index_uuid, manifest_sha256=manifest.sha256)
    service.bind_verified_opensearch(backend)
    return service.verify_query_publication(kb_id, publication_id)
