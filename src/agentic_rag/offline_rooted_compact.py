"""Rooted and mixed B/C Compact for the isolated offline workflow."""
from pathlib import Path, PurePosixPath

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.compact_validation import _new_target
from agentic_rag.kb_lifecycle import _display_name, _id, create_kb
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.manifest_v2 import PublicationManifestV2, relation_signature
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry import version_roots
from agentic_rag.registry.pending import _validate_change, current_snapshot
from agentic_rag.registry.repositories import _source_locator_key


def compact_rooted_b(w, source_kb, target_kb, *, source_verifier=None, target_name=None, require_mixed=False):
    """Copy a v2 source to a new KB preserving per-document provenance.

    Caller explicitly selects an experimental workflow. No path removes, changes,
    renames, or replaces the source KB. A failed target requires inspection.
    """
    if type(w) is not PendingPublicationWorkflow or not w.experimental_relations:
        raise ValueError('Explicit experimental relation workflow is required')
    w.prep.pending._check_offline_paths()
    w._check_experiment_scope()
    _id(source_kb)
    _id(target_kb)
    if source_kb.casefold() == target_kb.casefold():
        raise ValueError('Compact source and target must differ')
    target_name = _display_name(target_kb if target_name is None else target_name)
    if w.pub._mode == 'offline-test':
        from agentic_rag.registry.maintenance_admission import require_open as require_admission_open
        with w.pub.registry.connection() as db:
            require_admission_open(db, source_kb)
    head = current_snapshot(w.pub, source_kb).head
    if head.active_publication_id is None:
        raise ValueError('Compact source has no ACTIVE publication')
    verifier = source_verifier or w.pub.verify_query_publication
    manifest, _, _ = verifier(source_kb, head.active_publication_id)
    if (not isinstance(manifest, PublicationManifestV2) or manifest.kb_id != source_kb
            or manifest.publication_id != head.active_publication_id or manifest.source_root_id is None):
        raise ValueError('An exact v2 source publication is required')
    stored = w.pub.get_manifest(source_kb, head.active_publication_id)
    if stored.sha256 != manifest.sha256:
        raise ValueError('Compact source Manifest differs from the pinned publication')
    if not 1 <= len(manifest.entries) <= 9999:
        raise ValueError('Compact requires 1..9999 source documents')
    names = set()
    unscoped = []
    with w.pub.registry.connection() as db:
        db.execute('BEGIN')
        _new_target(db, w.pub.store, target_kb)
        if w.pub._mode == 'offline-test':
            from agentic_rag.registry.offline_drop_gate import require_open
        else:
            from agentic_rag.registry.production_drop_gate import require_open
        require_open(db, source_kb)
        if w.pub._mode == 'offline-test':
            from agentic_rag.registry.maintenance_admission import require_open as require_admission_open
            require_admission_open(db, source_kb)
        if db.execute('SELECT 1 FROM document_relations WHERE kb_id=? LIMIT 1', (source_kb,)).fetchone():
            raise ValueError('Compact cannot copy legacy document relations')
        if not version_roots.enabled(db):
            raise ValueError('Compact source root provenance is unavailable')
        source_row = db.execute('SELECT root_path FROM b1_source_roots WHERE kb_id=?', (source_kb,)).fetchone()
        if source_row is None:
            raise ValueError('Compact source root provenance is unavailable')
        source_root = Path(source_row['root_path'])
        target_root = w.pub.store._safe(w.pub.store.root / w.pub.store._kb(target_kb) / 'compact_source')
        if target_root.is_relative_to(source_root) or source_root.is_relative_to(target_root):
            raise ValueError('Compact source and target roots overlap')
        for entry in manifest.entries:
            name = entry.document.source_locator
            _validate_change({'action':'insert', 'name':name, 'source_sha256':entry.version.source_sha256,
                              'processing_profile':'html-text' if name.lower().endswith('.html') else 'markdown'},
                             target_kb, allow_nested=True, allow_html=True)
            key = _source_locator_key(name)
            owner = version_roots.lookup(db, entry.version.ref, verified=True)
            if (entry.document.kb_id != source_kb or entry.document.source_base is not None
                    or PurePosixPath(name).suffix.lower() not in ('.md', '.html')
                    or key in names or owner not in (None, manifest.source_root_id)):
                raise ValueError('Compact source scope or provenance differs')
            if owner is None:
                unscoped.append(name)
            names.add(key)
        if len(unscoped) == len(manifest.entries):
            raise ValueError('Compact requires at least one proven rooted document')
        if require_mixed and not unscoped:
            raise ValueError('This Compact receipt supports mixed source only')
    if current_snapshot(w.pub, source_kb).head != head:
        raise ValueError('Compact source HEAD changed before target creation')
    create_kb(w.pub.registry, w.pub.store, kb_id=target_kb, require_new=True,
              mode=w.pub._mode, name=target_name)
    result = {'status':'failed', 'stage':'preparation', 'source_kb':source_kb, 'target_kb':target_kb}
    try:
        root = w.pub.store.root / w.pub.store._kb(target_kb) / 'compact_source'
        w.pub.store._directory(root)
        paths = []
        changes = []
        for entry in manifest.entries:
            name = entry.document.source_locator
            data = w.pub.store.read_asset(source_kb, entry.version.source_asset)
            if digest(data) != entry.version.source_sha256:
                raise ValueError('Compact source asset hash changed')
            path = w.pub.store._safe(root.joinpath(*PurePosixPath(name).parts))
            w.pub.store._directory(path.parent)
            with path.open('xb') as stream:
                stream.write(data)
            paths.append((name, path))
            changes.append({'action':'insert','name':name, 'source_sha256':entry.version.source_sha256,
                            'processing_profile':'html-text' if name.lower().endswith('.html') else 'markdown'})
        cs = w.prep.pending._register_mixed_compact(target_kb, expected_head=w.pub.get_head(target_kb),
            changes=changes, source_root=root, unscoped_names=sorted(unscoped), source_head=head,
            manifest_sha256=manifest.sha256)
        result['change_set_id'] = cs
        w.prep.enable(target_kb, cs)
        for name, path in paths:
            ticket = w.prep.work_item(target_kb, cs, name)
            w.prep.parse_item(w.prep.capture_compact_source(ticket))
        pin = w.prepare(target_kb, cs, build_candidate_spec(w.prep, target_kb, cs))
        candidate = w.pub.get_manifest(target_kb, pin.target.publication_id)
        old = {e.document.source_locator:(e.version.source_sha256, e.document.document_id) for e in manifest.entries}
        new = {e.document.source_locator:(e.version.source_sha256, e.document.document_id) for e in candidate.entries}
        with w.pub.registry.connection() as db:
            db.execute('BEGIN')
            target_owned = version_roots.enabled(db) and all(
                version_roots.lookup(db, e.version.ref, verified=True)
                == (None if e.document.source_locator in unscoped else getattr(candidate, 'source_root_id', None))
                for e in candidate.entries)
        if (not target_owned or not isinstance(candidate, PublicationManifestV2) or candidate.source_root_id is None
                or candidate.source_root_id == manifest.source_root_id
                or any(e.document.kb_id != target_kb for e in candidate.entries)
                or set(old) != set(new) or {v[1] for v in old.values()} & {v[1] for v in new.values()}
                or any(old[k][0] != new[k][0] for k in old)
                or relation_signature(candidate) != relation_signature(manifest)):
            raise ValueError('Compact target candidate differs from pinned source relations')
        result.update(stage='build', publication_id=pin.target.publication_id,
                      source_root_id=manifest.source_root_id, target_root_id=candidate.source_root_id)
        w.build(pin)
        result['stage'] = 'publish'
        receipt = w.publish(pin, source_guard=head)
        result.update(status=receipt.status, stage='published' if receipt.status == 'activated' else 'conflict')
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    return result
