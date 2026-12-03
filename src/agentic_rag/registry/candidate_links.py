"""Offline candidate link preview; this is not publication or read authority."""
import json

from agentic_rag.indexing.pending_candidate import assemble_batch, build_candidate_spec
from agentic_rag.ingestion.source_links import extract
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry.link_snapshots import _root_owned_versions, _scope
from agentic_rag.registry.migrations import RegistrySchemaError


def preview_candidate(preparation, kb_id, change_set_id):
    """Compute a deterministic preview; never persist or publish relations."""
    pub = preparation.pub
    _scope(pub)
    spec = build_candidate_spec(preparation, kb_id, change_set_id)
    root_id, owned = _root_owned_versions(pub, kb_id)
    with preparation.read_batch(kb_id, change_set_id) as (repo, batch):
        base = (pub._load(repo, kb_id, batch.head.active_publication_id, verify_files=False)
                if batch.head.active_publication_id is not None else None)
        if assemble_batch(repo, batch, base) != spec:
            raise RegistrySchemaError('Candidate changed before link preview')
        pending_root = json.loads(batch.header['request_json']).get('source_root_id')
        if pending_root is not None:
            if root_id != pending_root:
                raise RegistrySchemaError('Candidate source root ownership changed')
            for document_id, item in batch.items.items():
                if item.change.action in ('insert', 'update'):
                    if item.row['item_state'] != 'ready' or item.row['new_version_id'] is None:
                        raise RegistrySchemaError('Candidate source version is not ready')
                    owned.add((document_id, item.row['new_version_id']))
    by_locator = {}
    for entry in spec.entries:
        if entry.document.kb_id != kb_id:
            raise RegistrySchemaError('Candidate contains unsupported source scope')
        locator = entry.document.source_locator
        if locator in by_locator:
            raise RegistrySchemaError('Ambiguous candidate locator')
        by_locator[locator] = entry
    links = []
    for locator, entry in sorted(by_locator.items()):
        ext = locator.rsplit('.', 1)[-1].lower() if '.' in locator else ''
        if ext not in ('md', 'html'):
            continue
        raw, kind = pub.store.read_asset_with_kind(kb_id, entry.version.source_asset)
        if kind != 'source' or digest(raw) != entry.version.source_sha256:
            raise RegistrySchemaError('Candidate source asset hash differs')
        for link in extract(raw, ext, locator):
            target = by_locator.get(link['target_locator']) if link['status'] == 'local_candidate' else None
            status = link['status']
            if status == 'local_candidate':
                if (root_id is None or entry.document.source_base is not None
                        or (entry.document.document_id, entry.version.ref.version_id) not in owned):
                    status, target = 'unscoped', None
                elif target is not None and (target.document.source_base is not None
                        or (target.document.document_id, target.version.ref.version_id) not in owned):
                    status, target = 'unscoped_target', None
                else:
                    status = 'resolved' if target else 'missing'
            links.append({**link, 'status': status, 'source_locator': locator,
                          'source_document_id': entry.document.document_id,
                          'source_version_id': entry.version.ref.version_id,
                          'source_sha256': entry.version.source_sha256,
                          'target_document_id': target.document.document_id if target else None,
                          'target_version_id': target.version.ref.version_id if target else None,
                          'target_source_sha256': target.version.source_sha256 if target else None})
            if len(links) > 10000:
                raise ValueError('Candidate link count exceeds limit')
    if build_candidate_spec(preparation, kb_id, change_set_id) != spec:
        raise RegistrySchemaError('Candidate changed during link preview')
    payload = canonical({'revision': 1, 'kb_id': kb_id, 'change_set_id': change_set_id,
                         'candidate_sha256': digest(canonical(spec.model_dump(mode='json'))),
                         'root_id': root_id, 'links': links})
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError('Candidate link preview exceeds limit')
    return json.loads(payload)


def candidate_relations_locked(preparation, repo, batch, spec):
    """Recompute a candidate relation set using the caller's SQLite snapshot.

    This helper provides no activation authorization. The caller must hold the
    publication writer lock before relying on it for freeze or CAS.
    """
    db = repo._db
    kb_id = spec.base.kb_id
    has_roots = db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'b1_root_*' OR name='b1_source_roots' LIMIT 1").fetchone()
    if not has_roots:
        return None, ()
    from agentic_rag.registry.source_roots import verify as verify_roots
    verify_roots(db)
    root = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
    if root is None:
        return None, ()
    root_id = root['root_id']
    pending_root = json.loads(batch.header['request_json']).get('source_root_id')
    if pending_root is not None and pending_root != root_id:
        raise RegistrySchemaError('Candidate source root differs')
    from agentic_rag.registry import version_roots
    has_version_roots = version_roots.enabled(db)
    owned = set()
    if has_version_roots:
        for entry in spec.entries:
            if version_roots.lookup(db, entry.version.ref, verified=True) == root_id:
                owned.add((entry.document.document_id, entry.version.ref.version_id))
    by_locator = {}
    for entry in spec.entries:
        if entry.document.kb_id != kb_id:
            raise RegistrySchemaError('Candidate contains unsupported source scope')
        locator = entry.document.source_locator
        if locator in by_locator:
            raise RegistrySchemaError('Ambiguous candidate locator')
        by_locator[locator] = entry
    links = []
    for locator, entry in sorted(by_locator.items()):
        ext = locator.rsplit('.', 1)[-1].lower() if '.' in locator else ''
        if ext not in ('md', 'html'):
            continue
        raw, kind = preparation.store.read_asset_with_kind(kb_id, entry.version.source_asset)
        if kind != 'source' or digest(raw) != entry.version.source_sha256:
            raise RegistrySchemaError('Candidate source asset hash differs')
        for link in extract(raw, ext, locator):
            target = by_locator.get(link['target_locator']) if link['status'] == 'local_candidate' else None
            status = link['status']
            if status == 'local_candidate':
                if (entry.document.source_base is not None
                        or (entry.document.document_id, entry.version.ref.version_id) not in owned):
                    status, target = 'unscoped', None
                elif target is not None and (target.document.source_base is not None
                        or (target.document.document_id, target.version.ref.version_id) not in owned):
                    status, target = 'unscoped_target', None
                else:
                    status = 'resolved' if target else 'missing'
            links.append({**link, 'status': status, 'source_locator': locator,
                          'source_document_id': entry.document.document_id,
                          'source_version_id': entry.version.ref.version_id,
                          'source_sha256': entry.version.source_sha256,
                          'target_document_id': target.document.document_id if target else None,
                          'target_version_id': target.version.ref.version_id if target else None,
                          'target_source_sha256': target.version.source_sha256 if target else None})
            if len(links) > 10000:
                raise ValueError('Candidate link count exceeds limit')
    if len(canonical(links)) > 8 * 1024 * 1024:
        raise ValueError('Candidate relation selection exceeds limit')
    return root_id, tuple(links)
