"""Verified cross-KB production Compact using immutable Pending assets."""
from pathlib import Path

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.kb_lifecycle import create_kb
from agentic_rag.publication.manifest_v2 import PublicationManifestV2, relation_signature
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry import version_roots
from agentic_rag.pending_cli_workflow import release_failed
from agentic_rag.registry.pending import current_snapshot


def compact_verified(w, source_kb, target_kb, *, head, manifest, source_root, target_name, plan):
    """Publish a fresh target after verifying source assets, ownership and HEAD."""
    if w.pub._mode != 'production' or not isinstance(manifest, PublicationManifestV2):
        raise ValueError('Verified production v2 source required')
    workflow = PendingPublicationWorkflow(w.prep, production_relations=True)
    if current_snapshot(w.pub, source_kb).head != head:
        raise ValueError('Compact source HEAD changed before target creation')
    profiles = {'.html': 'html-text', '.md': 'markdown', '.pdf': 'docling', '.docx': 'docx-fallback'}
    unscoped = sorted(row['name'] for row in plan['documents'] if not row['root_scoped'])
    changes = [{'action': 'insert', 'name': e.document.source_locator,
                'source_sha256': e.version.source_sha256,
                'processing_profile': profiles[Path(e.document.source_locator).suffix.lower()]}
               for e in manifest.entries]
    create_kb(w.pub.registry, w.pub.store, kb_id=target_kb, require_new=True,
              mode='production', name=target_name)
    result = {'status': 'failed', 'stage': 'preparation', 'source_kb': source_kb,
              'target_kb': target_kb, 'compact': plan}
    try:
        cs = workflow.prep.pending._register_production_compact(target_kb,
            expected_head=w.pub.get_head(target_kb), changes=changes, source_root=Path(source_root),
            unscoped_names=unscoped, source_head=head, manifest_sha256=manifest.sha256)
        result['change_set_id'] = cs
        workflow.prep.enable(target_kb, cs)
        for entry in manifest.entries:
            ticket = workflow.prep.work_item(target_kb, cs, entry.document.source_locator)
            ticket = workflow.prep.capture_compact_source(ticket)
            workflow.prep.copy_compact_parsed(ticket)
        pin = workflow.prepare(target_kb, cs, build_candidate_spec(workflow.prep, target_kb, cs))
        candidate = w.pub.get_manifest(target_kb, pin.target.publication_id)
        old = {e.document.source_locator: e for e in manifest.entries}
        new = {e.document.source_locator: e for e in candidate.entries}
        with w.pub.registry.connection() as db:
            db.execute('BEGIN')
            owned = version_roots.enabled(db) and all(
                version_roots.lookup(db, e.version.ref, verified=True)
                == (None if name in unscoped else candidate.source_root_id)
                for name, e in new.items())
        if (not isinstance(candidate, PublicationManifestV2) or not owned
                or candidate.source_root_id is None or candidate.source_root_id == manifest.source_root_id
                or set(old) != set(new) or relation_signature(candidate) != relation_signature(manifest)
                or {e.document.document_id for e in old.values()} & {e.document.document_id for e in new.values()}
                or any(old[k].version.source_sha256 != new[k].version.source_sha256
                       or old[k].derived_assets[0].ref.sha256 != new[k].derived_assets[0].ref.sha256 for k in old)):
            raise ValueError('Compact target differs from verified source selection')
        result.update(stage='build', publication_id=pin.target.publication_id,
                      source_root_id=manifest.source_root_id, target_root_id=candidate.source_root_id)
        workflow.build(pin)
        result['stage'] = 'publish'
        receipt = workflow.publish(pin, source_guard=head)
        result.update(status=receipt.status, stage='published' if receipt.status == 'activated' else 'conflict')
    except Exception as exc:
        result['error'] = f'{type(exc).__name__}: {exc}'
    finally:  # also when interrupted with Ctrl+C
        if result['status'] == 'failed' and 'change_set_id' in result:
            try:
                result['released'] = release_failed(workflow.prep.pending, target_kb, result['change_set_id'])
            except Exception as exc:
                result.update(released=False, release_error=f'{type(exc).__name__}: {exc}')
    return result
