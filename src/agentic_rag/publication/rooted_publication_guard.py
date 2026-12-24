"""B3 publication gate; callers must invoke it under their publication lock."""
import json
import time

from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry import RegistryConflict


def require_unverified_root_disabled(pub, db, kb_id, source_root=None):
    """Refuse production B writes until a verified v2 workflow is available."""
    if pub._mode != 'production':
        return
    has_root_extension = db.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'b1_root_*' OR name='b1_source_roots' LIMIT 1").fetchone()
    root = None
    if has_root_extension:
        from agentic_rag.registry.source_roots import verify
        verify(db)
        root = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
    if source_root is not None or root is not None:
        raise RegistryConflict('B3 relation publication is not verified; production B KB publication is temporarily unavailable')


def require_relation_safe_pending(pub, repo, header):
    """Reject production publication for KBs bound to a B source root.

    This temporary gate is conservative and is not a v2 verification mechanism.
    """
    if pub._mode != 'production':
        return
    raw = header['request_json'].encode('utf-8')
    request = json.loads(raw)
    if canonical(request) != raw or digest(raw) != header['request_sha256']:
        raise RegistryConflict('Pending request fingerprint differs')
    require_unverified_root_disabled(pub, repo._db, header['kb_id'], request.get('source_root_id'))


def _require_abandoned_first_batches(db, kb_id, root_id):
    """Nothing was ever published: only failed first imports of this root may exist."""
    now = time.time_ns() // 1000
    for batch in db.execute('SELECT state,expires_at_us,request_json FROM change_sets WHERE kb_id=?', (kb_id,)):
        if json.loads(batch['request_json']).get('source_root_id') != root_id:
            raise RegistryConflict('Root-bound KB holds changes outside its source root; use a new KB')
        if batch['state'] in ('open', 'frozen') and batch['expires_at_us'] > now:
            raise RegistryConflict('The first import is unfinished; if no import is running, '
                                   'run kb_admin cancel for this KB')
        if batch['state'] not in ('open', 'frozen', 'cancelled', 'expired'):
            raise RegistryConflict('Root-bound KB without a v2 HEAD requires manual recovery')


def choose_production_relations(pub, kb_id, source_root):
    """Choose v2 only for a fresh rooted KB, a retry of its failed first import,
    or an already rooted v2 HEAD.

    Existing v1 Root KBs require an explicit separately verified migration.
    This decision does not authorize publishing: Pending revalidates the
    complete candidate, per-version ownership, backend evidence and HEAD CAS.
    """
    if pub._mode != 'production':
        raise RegistryConflict('Production relation selection requires production binding')
    from agentic_rag.registry.publications import PublicationRepositories
    from agentic_rag.publication.manifest_v2 import PublicationManifestV2
    with pub.registry.connection() as db:
        db.execute('BEGIN')
        repo = PublicationRepositories(db)
        pub._environment(repo)
        head = repo.get_head(kb_id)
        from agentic_rag.registry import source_roots
        has_root = bool(source_roots._definitions(db))
        if has_root:
            source_roots.verify(db)
        row = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone() if has_root else None
        if row is None:
            if source_root is None:
                return False
            if (head.active_publication_id is not None
                    or db.execute('SELECT 1 FROM documents WHERE kb_id=? LIMIT 1', (kb_id,)).fetchone()
                    or db.execute('SELECT 1 FROM change_sets WHERE kb_id=? LIMIT 1', (kb_id,)).fetchone()
                    or db.execute('SELECT 1 FROM publications WHERE kb_id=? LIMIT 1', (kb_id,)).fetchone()):
                raise RegistryConflict('Only a fresh KB may establish production v2 root ownership')
            return True
        if head.active_publication_id is None:
            _require_abandoned_first_batches(db, kb_id, row['root_id'])
            if source_root is None:
                raise RegistryConflict('This KB is bound to a source root; use insert with --source-root')
            return True  # registration still requires exactly the bound directory
        manifest = pub._load(repo, kb_id, head.active_publication_id, verify_files=False)
        if not isinstance(manifest, PublicationManifestV2) or manifest.source_root_id != row['root_id']:
            raise RegistryConflict('Legacy v1 root requires a separately verified migration')
        from agentic_rag.registry import version_roots
        if not version_roots.enabled(db):
            raise RegistryConflict('Version root ownership proof is unavailable')
        from agentic_rag.registry.source_roots import bound_root
        bound_root(db, kb_id, row['root_id'])
        return True
