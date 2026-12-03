"""Version provenance boundary checks using an isolated synthetic registry."""
import pytest

from agentic_rag.domain.contracts import VersionRef
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry import version_roots
from agentic_rag.registry import migrations
from agentic_rag.registry.source_roots import bind
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.registry.pending import current_snapshot
from test_b3_atomic_v2 import stage
from test_b3_candidate_links import ready
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


def test_extension_install_is_idempotent_and_preserves_registry_schema(wf, platform, tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'c', root)
        stamps = [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')]
        definitions = [tuple(r) for r in db.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name")]
        version_roots.install(db, wf.pub)
        version_roots.install(db, wf.pub)
        assert [tuple(r) for r in db.execute('SELECT * FROM schema_migrations ORDER BY version')] == stamps
        assert [tuple(r) for r in db.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT GLOB 'b3_version_root*' ORDER BY type,name")] == definitions
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        migrations.check_current(db)
        db.rollback()
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b3_version_roots'").fetchone()


def test_early_experimental_schema_is_rejected_without_migration(wf, platform, tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    with platform.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        bind(db, 'c', root)
        db.execute('CREATE TABLE b3_version_roots (kb_id TEXT, document_id TEXT, version_id TEXT, root_id TEXT, source_sha256 TEXT)')
        before = db.execute("SELECT sql FROM sqlite_master WHERE name='b3_version_roots'").fetchone()[0]
        with pytest.raises(RegistrySchemaError, match='Unknown version root definitions'):
            version_roots.install(db, wf.pub)
        assert db.execute("SELECT sql FROM sqlite_master WHERE name='b3_version_roots'").fetchone()[0] == before
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b3_version_root_schema'").fetchone()
        db.rollback()


def test_version_roots_same_bytes_and_integrity(wf, tmp_path):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, _, target = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'
    snapshot = current_snapshot(workflow.pub, 'c')
    row = next(x for x in snapshot.documents if x['source_locator'] == 'target.md')
    old = VersionRef(kb_id='c', document_id=row['document_id'], version_id=row['version_id'])
    with workflow.pub.registry.connection() as db:
        root = version_roots.lookup(db, old)
        assert root is not None
        statements = []
        db.set_trace_callback(statements.append)
        try:
            assert version_roots.lookup(db, old, verified=True) == root
        finally:
            db.set_trace_callback(None)
        assert len(statements) == 1 and 'change_sets' not in statements[0].lower()
        assert version_roots.lookup(db, VersionRef(kb_id='other', document_id=old.document_id, version_id=old.version_id)) is None
        db.execute('BEGIN')
        db.execute("UPDATE documents SET source_locator='fake.md' WHERE kb_id=? AND document_id=?", ('c', old.document_id))
        with pytest.raises(RegistrySchemaError, match='identity differs'):
            version_roots.lookup(db, old)
        db.rollback()
        db.execute('BEGIN')
        db.execute('DROP TRIGGER b3_version_root_update')
        with pytest.raises(RegistrySchemaError, match='definitions'):
            version_roots.lookup(db, old)
        db.rollback()
    flat = tmp_path / 'target.md'
    flat.write_bytes(target.read_bytes())
    cs2 = workflow.prep.pending.register('c', expected_head=snapshot.head, changes=[{
        'action': 'update', 'name': flat.name, 'source_sha256': digest(flat.read_bytes()),
        'processing_profile': 'markdown', 'expected': {'version': old.model_dump(), 'revision_id': row['revision_id']}}])
    workflow.prep.enable('c', cs2)
    ready(workflow.prep, cs2, flat.name, flat)
    pin2 = workflow.prepare('c', cs2, build_candidate_spec(workflow.prep, 'c', cs2))
    manifest = workflow.pub.get_manifest('c', pin2.target.publication_id)
    entry = next(e for e in manifest.entries if e.document.source_locator == 'target.md')
    assert entry.version.ref.version_id != old.version_id
    assert next(r for r in manifest.relations if r.href == 'target.md').status == 'unscoped_target'
    with workflow.pub.registry.connection() as db:
        assert version_roots.lookup(db, old) == root
        assert version_roots.lookup(db, entry.version.ref) is None
    workflow.build(pin2)
    assert workflow.publish(pin2).status == 'activated'
