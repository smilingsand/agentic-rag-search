"""Pinned mixed Compact scope; validates exact source ownership at every stage."""
from pathlib import Path
from agentic_rag.publication.manifest_v2 import PublicationManifestV2
from agentic_rag.publication.manifest import digest
from agentic_rag.registry import version_roots
from agentic_rag.registry.repositories import RegistryConflict


def validate(pub, repo, target_kb, request, *, contents=True):
    """Without ``contents`` only the pinned source HEAD is rechecked, for per-file steps."""
    scope = request.get('compact_source')
    if not isinstance(scope, dict):
        raise RegistryConflict('Invalid mixed Compact source scope')
    production = scope.get('mode') == 'production-shared-root-v1'
    expected_keys = {'kb_id','publication_id','revision','manifest_sha256'} | ({'mode'} if production else set())
    if set(scope) != expected_keys:
        raise RegistryConflict('Invalid mixed Compact source scope')
    if production:
        from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
        from agentic_rag.registry.pending_production_schema import check_scope
        backend = pub._backend
        if pub._mode != 'production' or type(backend) is not ProductionPendingBackend or backend.service is not pub:
            raise RegistryConflict('Production Compact requires a bound verified backend')
        check_scope(pub, backend.namespace, backend.cluster_uuid, db=repo._db)
    source_kb = scope['kb_id']
    if not isinstance(source_kb, str) or source_kb == target_kb:
        raise RegistryConflict('Mixed Compact requires distinct KBs')
    head = repo.get_head(source_kb)
    if (head.active_publication_id != scope['publication_id'] or head.revision != scope['revision']
            or repo.get_knowledge_base(source_kb).status != 'active'):
        raise RegistryConflict('Mixed Compact source HEAD changed')
    if not contents:
        return
    manifest = pub._load(repo, source_kb, head.active_publication_id, verify_files=False)
    if (not isinstance(manifest, PublicationManifestV2) or manifest.sha256 != scope['manifest_sha256']
            or manifest.source_root_id is None or manifest.source_root_id == request.get('source_root_id')):
        raise RegistryConflict('Mixed Compact source Manifest or root differs')
    from agentic_rag.registry.source_roots import bound_root
    target_root = bound_root(repo._db, target_kb, request.get('source_root_id'))
    if not production:
        expected_root = pub.store._safe(pub.store.root / pub.store._kb(target_kb) / 'compact_source')
        if target_root.resolve() != expected_root.resolve():
            raise RegistryConflict('Mixed Compact target root is not target-owned')
    source_row = repo._db.execute('SELECT root_path,root_device,root_inode FROM b1_source_roots WHERE kb_id=?', (source_kb,)).fetchone()
    target_row = repo._db.execute('SELECT root_path,root_device,root_inode FROM b1_source_roots WHERE kb_id=?', (target_kb,)).fetchone()
    if source_row is None or target_row is None:
        raise RegistryConflict('Mixed Compact source and target roots are not distinct')
    source_path, target_path = Path(source_row['root_path']), Path(target_row['root_path'])
    if production:
        from agentic_rag.registry.source_roots import bound_root
        if (bound_root(repo._db, source_kb, manifest.source_root_id) != target_root
                or tuple(source_row) != tuple(target_row)):
            raise RegistryConflict('Production Compact root physical identity differs')
        from agentic_rag.publication.index_validation import ProductionIndexEvidence, check_evidence
        from types import SimpleNamespace
        evidence = repo._db.execute('SELECT evidence_json,environment,namespace FROM publication_validations WHERE kb_id=? AND publication_id=?',
                                    (source_kb, manifest.publication_id)).fetchone()
        if evidence is None or evidence['environment'] != 'production' or evidence['namespace'] != backend.namespace:
            raise RegistryConflict('Production Compact source evidence is unavailable')
        proof = ProductionIndexEvidence.model_validate_json(evidence['evidence_json'])
        check_evidence(manifest, backend.namespace, proof, environment='production',
                       backend=SimpleNamespace(cluster_uuid=backend.cluster_uuid, index_uuid=proof.index_uuid))
    elif ((source_row['root_device'], source_row['root_inode']) == (target_row['root_device'], target_row['root_inode'])
            or target_path.is_relative_to(source_path) or source_path.is_relative_to(target_path)):
        raise RegistryConflict('Mixed Compact source and target roots overlap')
    if not version_roots.enabled(repo._db):
        raise RegistryConflict('Mixed Compact source root provenance is unavailable')
    expected, unscoped = {}, []
    for entry in manifest.entries:
        name = entry.document.source_locator
        suffix = Path(name).suffix.lower()
        if (entry.document.kb_id != source_kb or entry.document.source_base is not None or name in expected
                or suffix not in (('.md', '.html', '.pdf', '.docx') if production else ('.md', '.html'))):
            raise RegistryConflict('Mixed Compact source identity is unsupported')
        raw, kind = pub.store.read_asset_with_kind(source_kb, entry.version.source_asset)
        if kind != 'source' or digest(raw) != entry.version.source_sha256:
            raise RegistryConflict('Mixed Compact source bytes differ')
        owner = version_roots.lookup(repo._db, entry.version.ref, verified=True)
        if owner not in (None, manifest.source_root_id):
            raise RegistryConflict('Mixed Compact source root differs')
        if owner is None:
            unscoped.append(name)
        expected[name] = (entry.version.source_sha256, {'.html':'html-text', '.md':'markdown', '.pdf':'docling', '.docx':'docx-fallback'}[suffix])
    items = request.get('items')
    if not isinstance(items, list) or any(not isinstance(item, dict) or item.get('action') != 'insert' for item in items):
        raise RegistryConflict('Mixed Compact selection must be insert-only')
    actual = {item.get('name'):(item.get('source_sha256'), item.get('processing_profile')) for item in items}
    if (len(actual) != len(items) or actual != expected or len(unscoped) == len(expected)
            or sorted(unscoped) != request.get('unscoped_names')):
        raise RegistryConflict('Mixed Compact unscoped selection differs from source')