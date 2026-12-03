"""Read-only document Prune eligibility review; there is deliberately no executor.

Collection Delete and same-name Insert are separate from physical destruction.
V5 preserves published metadata and evidence indefinitely. This report cannot
authorize unlinking assets, deleting indices, or changing Registry rows.
"""
import argparse
from collections import Counter
import json
import sqlite3

from agentic_rag.registry import migrations
from agentic_rag.registry.repositories import CoreRepositories, _ID
from agentic_rag.registry.withdrawals import withdrawn_ids


def review_document_prune(registry, store, *, kb_id, document_id):
    """Observe one exact identity in one RO SQLite snapshot; never read content.

    Active-state Session rows are conservatively retained even if their recorded
    expiry has passed. No clock watermark, Session, file or index is updated.
    Even an empty reference report is NOT a deletion permit or an exhaustive
    inventory of external evidence, backups, logs or search-cluster contents.
    """
    kb_id, document_id = _ID.validate_python(kb_id), _ID.validate_python(document_id)
    registry._check_path()
    store._safe(store.root)
    db = sqlite3.connect(registry.path.as_uri() + '?mode=ro', uri=True,
                         isolation_level=None, timeout=registry.busy_timeout_ms / 1000)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        migrations.check_current(db)
        env = db.execute('SELECT * FROM publication_environment WHERE singleton=1').fetchone()
        if env is None or env['store_root'] != str(store.root):
            raise ValueError('Registry AssetStore binding does not match')
        repo = CoreRepositories(db)
        repo.get_knowledge_base(kb_id)
        repo.get_document(kb_id, document_id)  # Never resolve a reused filename.
        deleted = document_id in withdrawn_ids(db, kb_id)
        head = db.execute('SELECT active_publication_id,revision FROM kb_heads WHERE kb_id=?', (kb_id,)).fetchone()
        if head is None:
            raise ValueError('KB Head is missing')
        publications = [dict(row) for row in db.execute('''
            SELECT DISTINCT p.publication_id,p.generation_id,g.physical_index_name
            FROM publication_entries e JOIN publications p
              ON p.kb_id=e.kb_id AND p.publication_id=e.publication_id
            JOIN index_generations g ON g.kb_id=p.kb_id AND g.generation_id=p.generation_id
            WHERE e.kb_id=? AND e.document_id=? ORDER BY p.publication_id''', (kb_id, document_id))]
        sessions = Counter(row[0] for row in db.execute('''
            SELECT s.state FROM query_sessions s WHERE s.kb_id=? AND EXISTS (
              SELECT 1 FROM publication_entries e WHERE e.kb_id=s.kb_id
                AND e.publication_id=s.publication_id AND e.document_id=?)''', (kb_id, document_id)))
        assets = []
        for row in db.execute('''SELECT a.asset_id FROM assets a WHERE a.kb_id=? AND (
            EXISTS (SELECT 1 FROM document_versions v WHERE v.kb_id=a.kb_id
              AND v.source_asset_id=a.asset_id AND v.document_id=?) OR
            EXISTS (SELECT 1 FROM derived_assets d WHERE d.kb_id=a.kb_id
              AND d.asset_id=a.asset_id AND d.document_id=?)) ORDER BY a.asset_id''',
              (kb_id, document_id, document_id)):
            asset_id = row[0]
            # All versions/identities count, not just the current effective set.
            source_refs = db.execute('''SELECT count(*),coalesce(sum(document_id!=?),0)
                FROM document_versions WHERE kb_id=? AND source_asset_id=?''',
                (document_id, kb_id, asset_id)).fetchone()
            derived_refs = db.execute('''SELECT count(*),coalesce(sum(document_id!=?),0)
                FROM derived_assets WHERE kb_id=? AND asset_id=?''',
                (document_id, kb_id, asset_id)).fetchone()
            assets.append(dict(asset_id=asset_id, source_version_references=source_refs[0],
                derived_references=derived_refs[0], other_identity_references=source_refs[1]+derived_refs[1]))
        counts = {}
        for table in ('document_versions', 'processing_revisions', 'derived_assets', 'retrieval_units', 'candidate_deletions'):
            counts[table] = db.execute(f'SELECT count(*) FROM {table} WHERE kb_id=? AND document_id=?',
                                      (kb_id, document_id)).fetchone()[0]
        counts['document_relations'] = db.execute('''SELECT count(*) FROM document_relations
            WHERE kb_id=? AND (source_document_id=? OR target_document_id=?)''',
            (kb_id, document_id, document_id)).fetchone()[0]
        counts['publication_memberships'] = len(publications)
        counts['session_records'] = sum(sessions.values())
        active_reference = any(p['publication_id'] == head['active_publication_id'] for p in publications)
        blockers = ['physical_prune_executor_unavailable', 'immutable_v5_history_retention']
        if not deleted:
            blockers.append('committed_collection_delete_required')
        if active_reference:
            blockers.append('current_head_reference')
        if publications:
            blockers.append('publication_history_reference')
        if sessions:
            blockers.append('session_history_reference')
        if sessions['active']:
            blockers.append('active_state_session_records')
        if any(a['other_identity_references'] for a in assets):
            blockers.append('shared_asset_reference')
        if counts['document_relations']:
            blockers.append('document_relation_reference')
        return dict(operation='prune_review', kb_id=kb_id, document_id=document_id,
            dry_run=True, status='blocked', physical_deleted=False, executable=False,
            collection_deleted=deleted, head=dict(head), current_head_reference=active_reference,
            counts=counts, sessions_by_recorded_state=dict(sorted(sessions.items())),
            retained_publications_and_generations=publications, retained_assets=assets,
            blockers=blockers, external_references_assessed=False,
            summary=dict(operation='prune_review', outcome='blocked', achieved_stage='review',
                         physical_deleted=False))
    finally:
        db.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description='Read-only Prune review. No physical deletion is implemented.')
    parser.add_argument('--kb', required=True)
    parser.add_argument('--document-id', required=True, help='Exact historical ID; never a reused filename')
    parser.add_argument('--storage-root', help='Existing isolated root under project codex/')
    parser.add_argument('--dry-run', required=True, action='store_true', help='Required; review only, never apply')
    args = parser.parse_args(argv)
    try:
        from agentic_rag.kb_storage import _bootstrap_targets
        registry, store = _bootstrap_targets(args.storage_root)
        result = review_document_prune(registry, store, kb_id=args.kb, document_id=args.document_id)
    except Exception as exc:
        parser.exit(2, f'prune_review: {type(exc).__name__}: {exc}\n')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1  # Review is valid, but physical Prune is blocked; never imply success.


if __name__ == '__main__':
    raise SystemExit(main())
