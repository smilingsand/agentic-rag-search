"""Shared ChangeSet Compact for a verified ACTIVE standalone-file snapshot."""
from uuid import uuid4


def compact_workflow(w, source_kb, target_kb, *, dry_run=False, source_verifier=None, target_name=None, experimental_mixed=False):
    """Copy the pinned standalone-file snapshot through one ChangeSet."""
    if type(experimental_mixed) is not bool:
        raise ValueError('experimental_mixed must be boolean')
    if experimental_mixed:
        if dry_run:
            raise ValueError('Experimental mixed Compact dry-run is not supported')
        from agentic_rag.offline_rooted_compact import compact_rooted_b
        return compact_rooted_b(w, source_kb, target_kb, source_verifier=source_verifier,
                                target_name=target_name, require_mixed=False)
    from agentic_rag.compact_validation import _filename, _new_target, _require_c_manifest
    from agentic_rag.kb_lifecycle import _id, _display_name, create_kb
    from agentic_rag.pending_cli_workflow import execute_batch
    from agentic_rag.publication.manifest import digest
    from agentic_rag.registry.pending import current_snapshot
    from agentic_rag.registry.repositories import _source_locator_key

    _id(source_kb)
    _id(target_kb)
    target_name = _display_name(target_kb if target_name is None else target_name)
    if source_kb.casefold() == target_kb.casefold():
        raise ValueError('Compact source and target must be different KB IDs')
    snapshot = current_snapshot(w.pub, source_kb)
    head = snapshot.head
    if head.active_publication_id is None:
        raise ValueError('Compact source has no ACTIVE publication')
    verifier = source_verifier or w.pub.verify_query_publication
    manifest, _, _ = verifier(source_kb, head.active_publication_id)
    with w.pub.registry.connection() as db:
        db.execute('BEGIN')
        if w.pub._mode == 'production':
            from agentic_rag.registry.production_drop_gate import require_open
            require_open(db, source_kb)
        _new_target(db, w.pub.store, target_kb)
        source_name = db.execute('SELECT name FROM knowledge_bases WHERE kb_id=?', (source_kb,)).fetchone()[0]
        if db.execute('SELECT 1 FROM document_relations WHERE kb_id=? LIMIT 1', (source_kb,)).fetchone():
            raise ValueError('Compact does not support document relations')
        from agentic_rag.registry.source_roots import _definitions as root_definitions, verify as verify_roots
        root = None
        if root_definitions(db):
            verify_roots(db)
            root = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (source_kb,)).fetchone()
        if manifest.format != 'arp-publication-v1':
            if w.pub._mode != 'production':
                _require_c_manifest(manifest)
            from agentic_rag.rooted_compact_preview import preview
            result = preview(w, db, manifest, head, source_kb, target_kb, source_name, target_name)
            source_root = db.execute('SELECT root_path FROM b1_source_roots WHERE kb_id=?', (source_kb,)).fetchone()[0]
        elif root is not None:
            raise ValueError('Compact refuses a root-bound v1 publication without proven relationships')
    if manifest.format != 'arp-publication-v1':
        if dry_run:
            return result
        from agentic_rag.production_rooted_compact import compact_verified
        return compact_verified(w, source_kb, target_kb, head=head, manifest=manifest,
                                source_root=source_root, target_name=target_name, plan=result['compact'])
    _require_c_manifest(manifest)
    names = set()
    selected = []
    for entry in manifest.entries:
        name = _filename(entry.document)
        key = _source_locator_key(name)
        if key in names or len(entry.units) != 1 or entry.units[0].kind != 'whole_document' or entry.units[0].locator != 'whole':
            raise ValueError('Compact requires unique flat whole-document selections')
        names.add(key)
        selected.append((name, entry))
    if not selected or len(selected) > 9999:
        raise ValueError('Compact requires 1..9999 documents')
    if current_snapshot(w.pub, source_kb).head != head:
        raise ValueError('Compact source HEAD changed during verification')
    plan = {'mode': w.pub._mode, 'source_kb': source_kb, 'target_kb': target_kb,
            'source_name': source_name, 'target_name': target_name,
            'source_publication_id': head.active_publication_id, 'source_head_revision': head.revision,
            'source_manifest_sha256': manifest.sha256,
            'documents': [{'name': name, 'source_document_id': entry.document.document_id,
                           'source_sha256': entry.version.source_sha256} for name, entry in selected]}
    if dry_run:
        return {'dry_run': True, 'compact': plan}
    create_kb(w.pub.registry, w.pub.store, kb_id=target_kb, require_new=True, mode=w.pub._mode, name=target_name)
    try:
        work = w.pub.store.root / w.pub.store._kb(target_kb) / 'work' / ('compact-' + uuid4().hex)
        w.pub.store._directory(work)
        paths = []
        for name, entry in selected:
            data = w.pub.store.read_asset(source_kb, entry.version.source_asset)
            if digest(data) != entry.version.source_sha256:
                raise ValueError('Compact source hash changed')
            path = w.pub.store._safe(work / name)
            with path.open('xb') as stream:
                stream.write(data)
            paths.append(path)
        if current_snapshot(w.pub, source_kb).head != head:
            raise ValueError('Compact source HEAD changed before target preparation')
        result = execute_batch(w, kb_id=target_kb, action='insert', selection=paths, source_guard=head)
    except Exception as exc:
        return {'status': 'failed', 'stage': 'preparation', 'compact': plan,
                'error': f'Compact target was created; publication is unconfirmed, inspect it: {exc}'}
    result['compact'] = plan
    return result



def resume_mixed_compact(w, target_kb, change_set_id):
    """Resume one authenticated mixed Compact via the existing Pending pin.

    Unknown, partial or ambiguous generations remain fail-closed. This is an
    isolated opt-in API, not a CLI or a general recovery mechanism.
    """
    import json
    from agentic_rag.domain.contracts import KBHead
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow, PublicationPin
    from agentic_rag.registry import RegistryConflict
    if type(w) is not PendingPublicationWorkflow or not w.experimental_relations:
        raise RegistryConflict('Explicit experimental relation workflow required')
    w._check_experiment_scope()
    with w._read() as repo:
        row = repo._db.execute('SELECT pin_json FROM pending_publications WHERE kb_id=? AND change_set_id=?',
                               (target_kb, change_set_id)).fetchone()
        if row is None:
            raise RegistryConflict('No frozen Compact Pending receipt')
        pin = PublicationPin.model_validate_json(row['pin_json'])
        header, state = w._bound(repo, pin, replay=True)
        request = json.loads(header['request_json'])
        scope = request.get('compact_source')
        if not isinstance(scope, dict) or type(request.get('unscoped_names')) is not list:
            raise RegistryConflict('Pending receipt is not a mixed Compact')
        source = KBHead(kb_id=scope['kb_id'], active_publication_id=scope['publication_id'], revision=scope['revision'])
        stage = state['stage']
    if stage == 'prepared':
        w.build(pin)
    elif stage == 'building':
        w.recover_uncreated_build(pin)
    elif stage == 'created':
        w.recover_sealed_build(pin)
    elif stage not in ('ready', 'activated', 'conflict'):
        raise RegistryConflict('Compact stage cannot be safely resumed')
    receipt = w.publish(pin, source_guard=source)
    return {'status':receipt.status, 'stage':'published' if receipt.status == 'activated' else 'conflict',
            'change_set_id':change_set_id, 'publication_id':pin.target.publication_id,
            'source_kb':source.kb_id, 'target_kb':target_kb}
