"""Additive immutable Compact provenance on existing parsed Insert receipts.

Like parsed_workflow_receipts_v1, this leaf metadata is initialized explicitly
inside preparation, not on Registry open. Historical migrations stay unchanged.
"""
import json
from agentic_rag.publication import PublicationService
from agentic_rag.publication.manifest import canonical


def register(service, token, manifest, snapshot):
    with service._transaction() as repo:
        db = repo._db
        db.execute('''CREATE TABLE IF NOT EXISTS compact_workflows_v1 (
            workflow_id TEXT PRIMARY KEY REFERENCES parsed_workflow_receipts_v1(workflow_id),
            kb_id TEXT NOT NULL, publication_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL,
            source_kb TEXT NOT NULL, source_publication_id TEXT NOT NULL,
            source_manifest_sha256 TEXT NOT NULL, namespace TEXT NOT NULL,
            snapshot_json TEXT NOT NULL CHECK(json_valid(snapshot_json)),
            UNIQUE(kb_id,publication_id),
            FOREIGN KEY(kb_id,publication_id,manifest_sha256)
                REFERENCES publications(kb_id,publication_id,manifest_sha256),
            FOREIGN KEY(source_kb,source_publication_id,source_manifest_sha256)
                REFERENCES publications(kb_id,publication_id,manifest_sha256))''')
        db.execute('''CREATE TRIGGER IF NOT EXISTS compact_workflows_v1_insert
            BEFORE INSERT ON compact_workflows_v1 WHEN NOT EXISTS (
              SELECT 1 FROM parsed_workflow_receipts_v1 r WHERE r.workflow_id=NEW.workflow_id
              AND r.action='insert' AND r.kb_id=NEW.kb_id AND r.publication_id=NEW.publication_id
              AND r.manifest_sha256=NEW.manifest_sha256 AND r.namespace=NEW.namespace)
            BEGIN SELECT RAISE(ABORT,'invalid Compact workflow binding'); END''')
        for operation in ('UPDATE', 'DELETE'):
            db.execute(f'''CREATE TRIGGER IF NOT EXISTS compact_workflows_v1_no_{operation.lower()}
                BEFORE {operation} ON compact_workflows_v1
                BEGIN SELECT RAISE(ABORT,'immutable Compact receipt'); END''')
        db.execute('INSERT INTO compact_workflows_v1 VALUES (?,?,?,?,?,?,?,?,?)',
            (token, manifest.kb_id, manifest.publication_id, manifest.sha256,
             snapshot['source_kb'], snapshot['source_publication_id'], snapshot['source_manifest_sha256'],
             snapshot['namespace'], canonical(snapshot).decode()))


def resolve(persistence, *, kb_id, token, source_kb=None):
    """Authenticate provenance and the target graph without contacting indices."""
    service = PublicationService(persistence.registry, persistence.store)
    with service.registry.connection() as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='compact_workflows_v1'").fetchone()
        row = db.execute('SELECT * FROM compact_workflows_v1 WHERE kb_id=? AND workflow_id=?',
                         (kb_id, token)).fetchone() if exists else None
        if row is None:
            raise ValueError('No authenticated Compact receipt for this target/token; legacy tokens must use insert resume')
        row = dict(row)
        parsed = db.execute('SELECT * FROM parsed_workflow_receipts_v1 WHERE workflow_id=?', (token,)).fetchone()
        if parsed is None or (parsed['action'], parsed['kb_id'], parsed['publication_id'],
                parsed['manifest_sha256'], parsed['namespace']) != ('insert', kb_id, row['publication_id'],
                row['manifest_sha256'], row['namespace']):
            raise ValueError('Compact and Insert receipt identities differ')
    if source_kb is not None and source_kb != row['source_kb']:
        raise ValueError('Compact source KB differs from the frozen receipt')
    snapshot = json.loads(row['snapshot_json'])
    if (snapshot['source_kb'], snapshot['target_kb'], snapshot['source_publication_id'],
            snapshot['source_manifest_sha256'], snapshot['namespace']) != (row['source_kb'], kb_id,
            row['source_publication_id'], row['source_manifest_sha256'], row['namespace']):
        raise ValueError('Compact snapshot identity differs from its receipt')
    # Receipts prepared by older code must not resume a silent v2-to-v1 copy.
    from .compact_validation import _require_c_manifest
    source = service.get_manifest(row['source_kb'], row['source_publication_id'])
    if source.sha256 != row['source_manifest_sha256']:
        raise ValueError('Compact source Manifest differs from its frozen receipt')
    _require_c_manifest(source)
    manifest = service.get_manifest(kb_id, row['publication_id'])
    expected = {d['name']: d['source_sha256'] for d in snapshot['selection']}
    if (manifest.sha256 != row['manifest_sha256'] or len(manifest.entries) != len(expected)
            or {e.document.source_locator: e.version.source_sha256 for e in manifest.entries} != expected):
        raise ValueError('Compact target no longer matches the frozen snapshot')
    return row, snapshot
