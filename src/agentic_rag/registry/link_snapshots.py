"""Link snapshots pinned to a verified Publication.

Production writing requires an authorized backend and marked scope. This is
not part of publication activation or a QuerySession navigation API.
"""
import hashlib
import json

from agentic_rag.config import checked_local_path
from agentic_rag.ingestion.source_links import extract
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import migrations
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.registry.publications import PublicationRepositories
from agentic_rag.storage_paths import PROJECT_ROOT

_OBJECTS = (
    """CREATE TABLE b2_link_schema (revision INTEGER PRIMARY KEY CHECK(revision=1), checksum TEXT NOT NULL)""",
    """CREATE TABLE b2_link_snapshots (kb_id TEXT NOT NULL, publication_id TEXT NOT NULL, manifest_sha256 TEXT NOT NULL, payload_json TEXT NOT NULL CHECK(json_valid(payload_json)), payload_sha256 TEXT NOT NULL CHECK(length(payload_sha256)=64), PRIMARY KEY(kb_id,publication_id), FOREIGN KEY(kb_id,publication_id,manifest_sha256) REFERENCES publications(kb_id,publication_id,manifest_sha256))""",
    """CREATE TRIGGER b2_link_insert BEFORE INSERT ON b2_link_snapshots WHEN b2_link_writer(NEW.kb_id,NEW.publication_id) IS NOT 1 OR NOT EXISTS(SELECT 1 FROM publication_environment WHERE singleton=1 AND mode='offline-test') BEGIN SELECT RAISE(ABORT,'guarded offline link analysis required'); END""",
    """CREATE TRIGGER b2_link_update BEFORE UPDATE ON b2_link_snapshots BEGIN SELECT RAISE(ABORT,'link snapshot is immutable'); END""",
    """CREATE TRIGGER b2_link_delete BEFORE DELETE ON b2_link_snapshots BEGIN SELECT RAISE(ABORT,'link snapshot is immutable'); END""",
    """CREATE TRIGGER b2_link_stamp_insert BEFORE INSERT ON b2_link_schema WHEN EXISTS(SELECT 1 FROM b2_link_schema) BEGIN SELECT RAISE(ABORT,'link stamp exists'); END""",
    """CREATE TRIGGER b2_link_stamp_update BEFORE UPDATE ON b2_link_schema BEGIN SELECT RAISE(ABORT,'link stamp is immutable'); END""",
    """CREATE TRIGGER b2_link_stamp_delete BEFORE DELETE ON b2_link_schema BEGIN SELECT RAISE(ABORT,'link stamp is immutable'); END""",
)
CHECKSUM = hashlib.sha256('\n'.join(_OBJECTS).encode()).hexdigest()
_EXPECTED = {sql.split()[2]: sql for sql in _OBJECTS}
_PROD_OBJECTS = tuple(sql.replace('CHECK(revision=1)', 'CHECK(revision=2)')
                      .replace("mode='offline-test'", "mode='production'")
                      .replace('guarded offline link analysis required', 'guarded production link analysis required')
                      for sql in _OBJECTS)
PRODUCTION_CHECKSUM = hashlib.sha256('\n'.join(_PROD_OBJECTS).encode()).hexdigest()
_PROD_EXPECTED = {sql.split()[2]: sql for sql in _PROD_OBJECTS}


def _definitions(db):
    return dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'b2_link_*' OR (type='trigger' AND tbl_name IN ('b2_link_schema','b2_link_snapshots'))"))


def verify(db):
    actual = _definitions(db)
    if actual == _EXPECTED:
        stamp = (1, CHECKSUM)
    elif actual == _PROD_EXPECTED:
        env = db.execute('SELECT mode FROM publication_environment WHERE singleton=1').fetchone()
        if env is None or env[0] != 'production':
            raise RegistrySchemaError('Production B2 requires production binding')
        stamp = (2, PRODUCTION_CHECKSUM)
    else:
        raise RegistrySchemaError('Unknown B2 link snapshot definitions')
    if [tuple(row) for row in db.execute('SELECT revision,checksum FROM b2_link_schema')] != [stamp]:
        raise RegistrySchemaError('Unknown B2 link snapshot revision or checksum')


def _scope(pub):
    if type(pub) is not PublicationService or pub._mode != 'offline-test':
        raise RegistrySchemaError('B2 analysis requires an exact offline-test PublicationService')
    checked_local_path(PROJECT_ROOT / 'codex', pub.registry.path)
    checked_local_path(PROJECT_ROOT / 'codex', pub.store.root)


def _install(db, *, production=False):
    if not db.in_transaction or db.execute('PRAGMA foreign_keys').fetchone()[0] != 1:
        raise RegistrySchemaError('B2 installation requires an FK-enabled transaction')
    migrations.check_current(db)
    db.execute('SAVEPOINT b2_link_install')
    try:
        if not _definitions(db):
            objects, stamp = (_PROD_OBJECTS, (2, PRODUCTION_CHECKSUM)) if production else (_OBJECTS, (1, CHECKSUM))
            for sql in objects:
                db.execute(sql)
            db.execute('INSERT INTO b2_link_schema VALUES(?,?)', stamp)
        verify(db)
        expected_revision = 2 if production else 1
        if db.execute('SELECT revision FROM b2_link_schema').fetchone()[0] != expected_revision:
            raise RegistrySchemaError('B2 extension revision differs from requested writer')
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('B2 extension found invalid foreign keys')
    except BaseException:
        db.execute('ROLLBACK TO b2_link_install')
        raise
    finally:
        db.execute('RELEASE b2_link_install')



def _root_owned_versions(pub, kb_id):
    """Prove root ownership for each version from committed ChangeSets."""
    with pub.registry.connection() as db:
        db.execute('BEGIN')
        repo = PublicationRepositories(db)
        pub._environment(repo)
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='b1_root_schema'").fetchone():
            return None, set()
        from .source_roots import verify as verify_roots
        from .pending_preparation_schema import preparation_enabled
        verify_roots(db)
        if not preparation_enabled(db):
            raise RegistrySchemaError('B2 root ownership requires verified Pending constraints')
        root = db.execute('SELECT root_id FROM b1_source_roots WHERE kb_id=?', (kb_id,)).fetchone()
        if root is None:
            return None, set()
        root_id = root['root_id']
        owned = set()
        changes = db.execute("SELECT change_set_id,request_json,request_sha256 FROM change_sets WHERE kb_id=? AND state='committed' LIMIT 10001", (kb_id,)).fetchall()
        if len(changes) > 10000:
            raise RegistrySchemaError('B2 ownership scan exceeds limit')
        for change in changes:
            raw = change['request_json'].encode('utf-8')
            data = json.loads(raw)
            if digest(raw) != change['request_sha256'] or canonical(data) != raw:
                raise RegistrySchemaError('B2 ownership request checksum differs')
            if data.get('source_root_id') != root_id:
                continue
            for item in data['items']:
                if item['action'] in ('insert', 'update'):
                    doc = item['document_id']
                    row = db.execute('SELECT action,item_state,new_version_id FROM change_items WHERE kb_id=? AND change_set_id=? AND document_id=?',
                                     (kb_id, change['change_set_id'], doc)).fetchone()
                    if row is None or row['action'] != item['action'] or row['item_state'] != 'ready' or row['new_version_id'] is None:
                        raise RegistrySchemaError('B2 version ownership differs from committed ChangeSet')
                    owned.add((doc, row['new_version_id']))
        return root_id, owned


def analyze_current(pub, kb_id):
    """Analyze one ACTIVE manifest and save an experimental snapshot atomically.

    The source bytes and target identities come exclusively from that manifest.
    A concurrent HEAD change aborts registration. No current-query behavior changes.
    """
    _scope(pub)
    head = pub.get_head(kb_id)
    if head.active_publication_id is None:
        raise RegistrySchemaError('B2 analysis requires an ACTIVE Publication')
    manifest = pub.get_manifest(kb_id, head.active_publication_id)
    if any(entry.document.source_base is not None for entry in manifest.entries):
        raise RegistrySchemaError('Source base ownership is not supported by B2 analysis')
    by_locator = {}
    for entry in manifest.entries:
        name = entry.document.source_locator
        if name in by_locator:
            raise RegistrySchemaError('Ambiguous Publication locator')
        by_locator[name] = entry
    root_id, owned = _root_owned_versions(pub, kb_id)
    rows = []
    for entry in manifest.entries:
        locator = entry.document.source_locator
        ext = locator.rsplit('.', 1)[-1].lower() if '.' in locator else ''
        if ext not in ('md', 'html'):
            continue
        raw, kind = pub.store.read_asset_with_kind(kb_id, entry.version.source_asset)
        if kind != 'source' or digest(raw) != entry.version.source_sha256:
            raise RegistrySchemaError('Source asset does not match the Publication')
        for link in extract(raw, ext, locator):
            target = by_locator.get(link['target_locator']) if link['status'] == 'local_candidate' else None
            if link['status'] == 'local_candidate':
                if root_id is None or (entry.document.document_id, entry.version.ref.version_id) not in owned:
                    status, target = 'unscoped', None
                elif target is not None and (target.document.document_id, target.version.ref.version_id) not in owned:
                    status, target = 'unscoped_target', None
                else:
                    status = 'resolved' if target else 'missing'
            else:
                status = link['status']
            rows.append(dict(source_document_id=entry.document.document_id,
                             source_version_id=entry.version.ref.version_id, source_sha256=entry.version.source_sha256,
                             source_locator=locator, ordinal=link['ordinal'], anchor=link['anchor'], href=link['href'],
                             status=status, target_locator=link['target_locator'], query=link['query'], fragment=link['fragment'],
                             target_document_id=target.document.document_id if target else None,
                             target_version_id=target.version.ref.version_id if target else None,
                             target_source_sha256=target.version.source_sha256 if target else None))
            if len(rows) > 10000:
                raise ValueError('Publication link count exceeds limit')
    payload = canonical({'revision': 1, 'kb_id': kb_id, 'publication_id': manifest.publication_id,
                         'manifest_sha256': manifest.sha256, 'root_id': root_id, 'links': rows})
    if len(payload) > 8 * 1024 * 1024:
        raise ValueError('Link snapshot exceeds limit')
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        repo = PublicationRepositories(db)
        pub._environment(repo)
        if repo.get_head(kb_id) != head:
            raise RegistrySchemaError('HEAD changed during B2 analysis')
        locked = pub._load(repo, kb_id, manifest.publication_id, verify_files=False)
        if locked.sha256 != manifest.sha256:
            raise RegistrySchemaError('Publication changed during B2 analysis')
        _install(db)
        existing = db.execute('SELECT manifest_sha256,payload_json,payload_sha256 FROM b2_link_snapshots WHERE kb_id=? AND publication_id=?', (kb_id, manifest.publication_id)).fetchone()
        if existing is not None:
            if tuple(existing) != (manifest.sha256, payload.decode('utf-8'), digest(payload)):
                raise RegistrySchemaError('Existing B2 snapshot differs')
        else:
            db.create_function('b2_link_writer', 2, lambda kb, publication: int(db.in_transaction and (kb, publication) == (kb_id, manifest.publication_id)))
            try:
                db.execute('INSERT INTO b2_link_snapshots VALUES(?,?,?,?,?)', (kb_id, manifest.publication_id, manifest.sha256, payload.decode('utf-8'), digest(payload)))
            finally:
                db.create_function('b2_link_writer', 2, lambda kb, publication: 0)
        db.commit()
    return json.loads(payload)


def read_snapshot(pub, kb_id, publication_id):
    """Read one explicitly named analysis snapshot; this is not a read permit."""
    _scope(pub)
    with pub.registry.connection() as db:
        repo = PublicationRepositories(db)
        pub._environment(repo)
        verify(db)
        row = db.execute('SELECT manifest_sha256,payload_json,payload_sha256 FROM b2_link_snapshots WHERE kb_id=? AND publication_id=?', (kb_id, publication_id)).fetchone()
        if row is None:
            raise RegistrySchemaError('B2 snapshot not found')
        raw = row['payload_json'].encode('utf-8')
        payload = json.loads(raw)
        if digest(raw) != row['payload_sha256'] or canonical(payload) != raw:
            raise RegistrySchemaError('B2 snapshot hash mismatch')
        if (not isinstance(payload, dict) or payload.get('revision') != 1
                or payload.get('kb_id') != kb_id or payload.get('publication_id') != publication_id
                or payload.get('manifest_sha256') != row['manifest_sha256']):
            raise RegistrySchemaError('B2 snapshot identity mismatch')
        manifest = pub._load(repo, kb_id, publication_id, verify_files=False)
        if manifest.sha256 != row['manifest_sha256']:
            raise RegistrySchemaError('B2 snapshot Publication mismatch')
        return payload


def analyze_production_mock(pub, kb_id, backend):
    """Compatibility entry point restricted to the isolated HTTP Mock backend."""
    import httpx
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    if type(backend) is not ProductionPendingBackend or type(backend.transport) is not httpx.MockTransport:
        raise RegistrySchemaError('Production B2 requires the bound isolated HTTP Mock backend')
    return analyze_production(pub, kb_id, backend)


def analyze_production(pub, kb_id, backend, *, expected_publication_id=None):
    """Verify and persist an ACTIVE v2 snapshot using the authorized production backend.

    Does not enable v2 publication or expose a CLI; marked production scope,
    explicit indexing authorization and all backend checks remain required.
    """
    import httpx
    from types import SimpleNamespace
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.publication.manifest_v2 import PublicationManifestV2, RelationSelection
    from agentic_rag.publication.index_validation import ProductionIndexEvidence, check_evidence
    from agentic_rag.registry.candidate_links import candidate_relations_locked
    from agentic_rag.registry.pending_production_schema import check_scope
    from agentic_rag.registry import production_drop_gate, session_maintenance

    if (type(pub) is not PublicationService or pub._mode != 'production'
            or type(backend) is not ProductionPendingBackend or backend.service is not pub
            or pub._backend is not backend
            or (backend.transport is not None and type(backend.transport) is not httpx.MockTransport)):
        raise RegistrySchemaError('Production B2 requires the bound authorized production backend')
    checked_local_path(PROJECT_ROOT/'codex',pub.registry.path)
    checked_local_path(PROJECT_ROOT/'codex',pub.store.root)
    check_scope(pub,backend.namespace,backend.cluster_uuid)
    head = pub.get_head(kb_id)
    if head.active_publication_id is None:
        raise RegistrySchemaError('Production B2 requires an ACTIVE Publication')
    if expected_publication_id is not None and head.active_publication_id != expected_publication_id:
        raise RegistrySchemaError('Production B2 active Publication changed')
    manifest = pub.get_manifest(kb_id,head.active_publication_id)
    if not isinstance(manifest,PublicationManifestV2) or manifest.source_root_id is None:
        raise RegistrySchemaError('Production B2 requires a rooted v2 Publication')
    with pub.registry.connection() as db:
        repo = PublicationRepositories(db)
        pub._environment(repo)
        row = db.execute('''SELECT v.evidence_json,w.index_uuid,w.stage,c.request_json,c.request_sha256,c.state AS changeset_state
            FROM publication_validations v JOIN pending_publications w
              ON (w.kb_id,w.publication_id)=(v.kb_id,v.publication_id)
            JOIN change_sets c ON (c.kb_id,c.change_set_id)=(w.kb_id,w.change_set_id)
            WHERE v.kb_id=? AND v.publication_id=? AND v.environment='production' ''',
            (kb_id,head.active_publication_id)).fetchone()
        if row is None or row['stage'] != 'activated' or row['changeset_state'] != 'committed':
            raise RegistrySchemaError('Production B2 requires activated Pending evidence')
        raw_request = row['request_json'].encode('utf-8')
        if digest(raw_request) != row['request_sha256'] or canonical(json.loads(raw_request)) != raw_request:
            raise RegistrySchemaError('Production B2 Pending request fingerprint differs')
        stored = ProductionIndexEvidence.model_validate_json(row['evidence_json'])
        if row['index_uuid'] != stored.index_uuid:
            raise RegistrySchemaError('Production B2 index UUID differs')
        batch = SimpleNamespace(header={'request_json':row['request_json']})
        spec = SimpleNamespace(base=head,entries=manifest.entries)
        root,rows = candidate_relations_locked(backend.preparation,repo,batch,spec)
        selected = tuple(sorted((RelationSelection.model_validate(r) for r in rows),
                                key=lambda r:(r.source_document_id,r.ordinal)))
        if root != manifest.source_root_id or selected != manifest.relations:
            raise RegistrySchemaError('Production B2 relation selection differs from Publication')
        evidence_json = row['evidence_json']
    observed = backend.inspect(manifest,backend.target(manifest,backend.namespace),sealed=True,uuid=stored.index_uuid)
    check_evidence(manifest,backend.namespace,observed,environment='production',backend=backend)
    if observed != stored:
        raise RegistrySchemaError('Production B2 index evidence differs')
    payload = canonical({'revision':1,'kb_id':kb_id,'publication_id':manifest.publication_id,
                         'manifest_sha256':manifest.sha256,'root_id':root,
                         'links':[r.model_dump(mode='json') for r in selected]})
    if len(payload)>8*1024*1024:
        raise ValueError('Link snapshot exceeds limit')
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        repo=PublicationRepositories(db)
        check_scope(pub,backend.namespace,backend.cluster_uuid,db=db)
        production_drop_gate.require_open(db,kb_id)
        session_maintenance.require_open(db,kb_id)
        if repo.get_head(kb_id)!=head or pub._load(repo,kb_id,manifest.publication_id,verify_files=False).sha256!=manifest.sha256:
            raise RegistrySchemaError('Production B2 HEAD or Manifest changed')
        current=db.execute('''SELECT v.evidence_json,c.request_json,c.request_sha256,c.state AS changeset_state,w.stage
            FROM publication_validations v JOIN pending_publications w
              ON (w.kb_id,w.publication_id)=(v.kb_id,v.publication_id)
            JOIN change_sets c ON (c.kb_id,c.change_set_id)=(w.kb_id,w.change_set_id)
            WHERE v.kb_id=? AND v.publication_id=?''',(kb_id,manifest.publication_id)).fetchone()
        if (current is None or current['evidence_json']!=evidence_json or current['request_json']!=row['request_json']
                or current['request_sha256']!=row['request_sha256'] or current['changeset_state']!='committed' or current['stage']!='activated'):
            raise RegistrySchemaError('Production B2 evidence or Pending request changed')
        locked_root,locked_rows=candidate_relations_locked(backend.preparation,repo,batch,spec)
        locked=tuple(sorted((RelationSelection.model_validate(r) for r in locked_rows),key=lambda r:(r.source_document_id,r.ordinal)))
        if (locked_root,locked)!=(root,selected):
            raise RegistrySchemaError('Production B2 source or root changed')
        _install(db,production=True)
        existing=db.execute('SELECT manifest_sha256,payload_json,payload_sha256 FROM b2_link_snapshots WHERE kb_id=? AND publication_id=?',
                            (kb_id,manifest.publication_id)).fetchone()
        values=(manifest.sha256,payload.decode('utf-8'),digest(payload))
        if existing is not None:
            if tuple(existing)!=values:raise RegistrySchemaError('Existing B2 snapshot differs')
        else:
            db.create_function('b2_link_writer',2,lambda kb,publication:int(db.in_transaction and (kb,publication)==(kb_id,manifest.publication_id)))
            try:
                db.execute('INSERT INTO b2_link_snapshots VALUES(?,?,?,?,?)',(kb_id,manifest.publication_id,*values))
            finally:
                db.create_function('b2_link_writer',2,lambda kb,publication:0)
        db.commit()
    return json.loads(payload)
