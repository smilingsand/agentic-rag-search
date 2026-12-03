"""Read-only B/v2 Compact preview; publication remains unsupported."""
from agentic_rag.publication.manifest_v2 import PublicationManifestV2
from agentic_rag.publication.manifest import digest
from agentic_rag.registry import version_roots
from agentic_rag.registry.pending import _validate_change, current_snapshot
from agentic_rag.registry.repositories import _source_locator_key


def preview(w, db, manifest, head, source_kb, target_kb, source_name, target_name):
    root = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (source_kb,)).fetchone()
    if (not isinstance(manifest, PublicationManifestV2) or root is None
            or root['root_id'] != manifest.source_root_id or not version_roots.enabled(db)):
        raise ValueError('Compact source v2 root provenance is unavailable')
    from agentic_rag.registry.source_roots import bound_root
    bound_root(db, source_kb, manifest.source_root_id)
    names, selected = set(), []
    for entry in manifest.entries:
        name = entry.document.source_locator
        _validate_change({'action': 'insert', 'name': name,
                          'source_sha256': entry.version.source_sha256,
                          'processing_profile': 'compact-plan'}, source_kb,
                         allow_nested=True, allow_html=True)
        key = _source_locator_key(name)
        owner = version_roots.lookup(db, entry.version.ref, verified=True)
        raw, kind = w.pub.store.read_asset_with_kind(source_kb, entry.version.source_asset)
        if (len(entry.units) != 1 or len(entry.derived_assets) != 1
                or entry.units[0].kind != 'whole_document' or entry.units[0].locator != 'whole'
                or entry.units[0].ref.content_asset != entry.derived_assets[0].ref
                or entry.derived_assets[0].kind != 'markdown'):
            raise ValueError('Compact requires an exact whole-document parse')
        parsed, parsed_kind = w.pub.store.read_asset_with_kind(source_kb, entry.derived_assets[0].ref)
        if (entry.document.kb_id != source_kb or entry.document.source_base is not None
                or key in names or owner not in (None, manifest.source_root_id)
                or kind != 'source' or digest(raw) != entry.version.source_sha256
                or parsed_kind != 'markdown' or digest(parsed) != entry.derived_assets[0].ref.sha256):
            raise ValueError('Compact source identity or asset differs')
        names.add(key)
        selected.append({'name': name, 'source_document_id': entry.document.document_id,
                         'source_sha256': entry.version.source_sha256,
                         'root_scoped': owner is not None})
    if not selected or len(selected) > 9999 or not any(d['root_scoped'] for d in selected):
        raise ValueError('Compact requires 1..9999 documents and a proven rooted version')
    if current_snapshot(w.pub, source_kb).head != head:
        raise ValueError('Compact source HEAD changed during verification')
    return {'dry_run': True, 'compact': {'mode': w.pub._mode, 'source_kb': source_kb,
        'target_kb': target_kb, 'source_name': source_name, 'target_name': target_name,
        'source_publication_id': head.active_publication_id, 'source_head_revision': head.revision,
        'source_manifest_sha256': manifest.sha256, 'source_root_id': manifest.source_root_id,
        'documents': selected, 'relation_count': len(manifest.relations),
        'execution_supported': True}}