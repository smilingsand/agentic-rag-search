"""Read-only B3 status for explicitly marked isolated Registry roots."""
import json
import re
import sqlite3

from agentic_rag.config import checked_local_path
from agentic_rag.kb_storage import _isolated_targets
from agentic_rag.offline_cli import MARKER, root_path
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import migrations, pending_preparation_schema, session_schema
from agentic_rag.registry import source_roots, link_snapshots, version_roots, maintenance_admission, session_maintenance
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.registry.publications import PublicationRepositories


def inspect(storage_root, kb_id, *, plan=False):
    """Inspect marked codex data only; no schema installation or network I/O."""
    root = root_path(storage_root)
    registry, store = _isolated_targets(str(root))
    registry._check_path()
    if not root.is_dir() or not registry.path.is_file():
        raise ValueError('Existing isolated Registry is required')
    offline = checked_local_path(root, root / '.synthetic-offline')
    production = checked_local_path(root, root / '.r2a8-isolated')
    if offline.exists() == production.exists():
        raise ValueError('Exactly one recognized isolation marker is required')
    marker = offline if offline.exists() else production
    if not marker.is_file() or marker.stat().st_nlink != 1 or marker.stat().st_size > 4096:
        raise ValueError('Invalid isolation marker')
    if offline.exists():
        if marker.read_text(encoding='ascii') != MARKER: raise ValueError('Invalid offline marker')
        mode, scope = 'offline-test', None
    else:
        scope = json.loads(marker.read_text(encoding='utf-8'))
        if (type(scope) is not dict or set(scope) != {'revision','namespace','cluster_uuid','root'}
                or scope['revision'] != 1 or scope['root'] != str(root)
                or not isinstance(scope['namespace'],str) or not re.fullmatch(r'[0-9a-f]{32}',scope['namespace'])
                or not isinstance(scope['cluster_uuid'],str) or not scope['cluster_uuid'].strip()
                or scope['cluster_uuid'] in ('_na_', '*')):
            raise ValueError('Invalid production isolation marker')
        mode = 'production'
    # A read-only SQLite connection can depend on WAL/shm sidecars. Refuse those
    # rather than create sidecars or inspect an incomplete immutable snapshot.
    for suffix in ('-wal','-shm','-journal'):
        if PathExists(str(registry.path)+suffix):
            raise ValueError('Registry has SQLite sidecars; stop and checkpoint it before read-only inspection')
    with sqlite3.connect(registry.path.as_uri()+'?mode=ro',uri=True,isolation_level=None,timeout=3) as db:
        db.row_factory=sqlite3.Row
        db.execute('PRAGMA query_only=ON')
        if db.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal':
            raise ValueError('WAL Registry is not supported by this read-only inspector')
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN')
        migrations.check_current(db)
        env=db.execute('SELECT mode,namespace,store_root FROM publication_environment WHERE singleton=1').fetchone()
        if env is None or env['mode']!=mode or env['store_root']!=str(store.root):
            raise RegistrySchemaError('Registry environment or storage root differs')
        if scope is not None and env['namespace']!=scope['namespace']:
            raise RegistrySchemaError('Registry namespace differs from marker')
        preparation=pending_preparation_schema.preparation_enabled(db)
        expected_session={}
        for statement in session_schema.V3:
            match=re.match(r'CREATE (?:TABLE|TRIGGER|INDEX) ([A-Za-z_][A-Za-z0-9_]*)',statement,re.I)
            if match: expected_session[match.group(1)]=statement
        actual_session=dict(db.execute("SELECT name,sql FROM sqlite_master WHERE tbl_name IN ('query_sessions','session_operations','session_clock') AND sql IS NOT NULL"))
        if actual_session != expected_session: raise RegistrySchemaError('Unknown Session schema or triggers')
        if db.execute('PRAGMA foreign_key_check').fetchone(): raise RegistrySchemaError('Registry foreign keys differ')
        extensions = {
            'b1_source_roots': source_roots,
            'b2_link_snapshots': link_snapshots,
            'b3_version_roots': version_roots,
            'b3_admission': maintenance_admission,
            'b3_maintenance': session_maintenance,
        }
        known=set()
        present={}
        for name, module in extensions.items():
            defs=module._definitions(db)
            if defs:
                module.verify(db)
                known.update(defs)
            present[name] = bool(defs)
        names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'b3_*' OR name GLOB 'b2_link_*' OR name GLOB 'b1_root_*' OR name='b1_source_roots'")}
        if names-known: raise RegistrySchemaError('Unknown B1/B2/B3 schema objects')
        repo=PublicationRepositories(db)
        kb=repo.get_knowledge_base(kb_id)
        head=repo.get_head(kb_id)
        root_row=db.execute('SELECT root_id,root_path FROM b1_source_roots WHERE kb_id=?',(kb_id,)).fetchone() if present['b1_source_roots'] else None
        snapshot_count=db.execute('SELECT count(*) FROM b2_link_snapshots WHERE kb_id=?',(kb_id,)).fetchone()[0] if present['b2_link_snapshots'] else 0
        version_root_count=db.execute('SELECT count(*) FROM b3_version_roots WHERE kb_id=?',(kb_id,)).fetchone()[0] if present['b3_version_roots'] else 0
        legacy_workflows=db.execute('SELECT count(*) FROM production_workflows WHERE kb_id=?',(kb_id,)).fetchone()[0]
        active=db.execute("SELECT count(*) FROM query_sessions WHERE kb_id=? AND state='active'",(kb_id,)).fetchone()[0]
        pending=[dict(r) for r in db.execute("SELECT change_set_id,state FROM change_sets WHERE kb_id=? AND state NOT IN ('committed','conflict','cancelled','expired') ORDER BY change_set_id",(kb_id,))]
        has_pub=db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_publications' AND type='table'").fetchone()
        builds=[dict(r) for r in db.execute("SELECT change_set_id,publication_id,stage,index_uuid FROM pending_publications WHERE kb_id=? AND stage NOT IN ('activated','conflict') ORDER BY change_set_id",(kb_id,))] if has_pub else []
        leases=[]; gate=None
        if present['b3_admission']:
            row=db.execute('SELECT epoch,closed FROM b3_admission_gate WHERE kb_id=?',(kb_id,)).fetchone()
            gate=dict(row) if row else None
            leases=[dict(r) for r in db.execute('SELECT kind,epoch,count(*) AS count FROM b3_admission_leases WHERE kb_id=? GROUP BY kind,epoch ORDER BY kind,epoch',(kb_id,))]
        maintenance=None
        if present['b3_maintenance']:
            row=db.execute('SELECT state FROM b3_maintenance WHERE kb_id=?',(kb_id,)).fetchone()
            maintenance=dict(row) if row else None
        manifest_data=None; index=None
        if head.active_publication_id is not None:
            pub=PublicationService(registry,store)
            manifest=pub._load(repo,kb_id,head.active_publication_id,verify_files=False)
            manifest_data={'publication_id':manifest.publication_id,'format':manifest.format,'sha256':manifest.sha256,
                           'source_root_id':getattr(manifest,'source_root_id',None),'documents':len(manifest.entries)}
            evidence=repo.evidence(kb_id,head.active_publication_id)
            if evidence is None: raise RegistrySchemaError('ACTIVE publication index evidence missing')
            from types import SimpleNamespace
            from agentic_rag.publication.index_validation import IndexEvidence, ProductionIndexEvidence, check_evidence
            if evidence['manifest_sha256']!=manifest.sha256 or evidence['namespace']!=env['namespace'] or evidence['environment']!=mode:
                raise RegistrySchemaError('Recorded index evidence does not match ACTIVE Publication')
            if mode == 'production':
                proof=ProductionIndexEvidence.model_validate_json(evidence['evidence_json'])
                if proof.cluster_uuid != scope['cluster_uuid']:
                    raise RegistrySchemaError('Recorded cluster UUID differs from marker')
                check_evidence(manifest,env['namespace'],proof,environment=mode,
                    backend=SimpleNamespace(cluster_uuid=proof.cluster_uuid,index_uuid=proof.index_uuid))
            else:
                proof=IndexEvidence.model_validate_json(evidence['evidence_json'])
                check_evidence(manifest,env['namespace'],proof,environment=mode)
            index={'physical_index_name':manifest.generation.physical_index_name,
                   'index_uuid':getattr(proof,'index_uuid',None),'cluster_uuid':getattr(proof,'cluster_uuid',None),
                   'live_owner_verified':False}
        result={'mode':mode,'namespace':env['namespace'],'kb_id':kb.kb_id,'kb_name':kb.name,
                'head_revision':head.revision,'manifest':manifest_data,'source_root':dict(root_row) if root_row else None,
                'b2_snapshot_count':snapshot_count,'snapshot_rows_verified':False,'version_root_count':version_root_count,
                'source_root_path_verified':False,
                'active_sessions':active,'legacy_workflow_count':legacy_workflows,'unsettled_changesets':pending,
                'unfinished_publications':builds,'admission_gate':gate,'tracked_leases':leases,
                'legacy_maintenance':maintenance,'index':index,'pending_preparation_installed':preparation,
                'extensions':present,'schema_check_scope':'migration stamps, Pending, Session and B extensions; not full Registry schema',
                'read_only':True,'live_index_checked':False,'destructive_ready':False,
                'no_go_reasons':['cross-process operation coverage and drain are incomplete',
                                 'live index ownership is not verified by this read-only command',
                                 'B3 real Compact/name handoff/Drop are not enabled']}
        if plan: result['plan']=['Inspect and preserve receipts and assets','Stop: this command does not authorize mutation']
        return result


def PathExists(path):
    from pathlib import Path
    # Include broken links: a sidecar is never silently ignored.
    value=Path(path)
    return value.exists() or value.is_symlink()
