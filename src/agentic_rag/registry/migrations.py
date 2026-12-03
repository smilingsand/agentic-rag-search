"""Ordered, transactional SQLite migrations; no implicit rebuild or downgrade."""
import hashlib
from pathlib import Path
import sqlite3

from agentic_rag.config import checked_local_path
from agentic_rag.domain.contracts import ContractError
from agentic_rag.storage_paths import PROJECT_ROOT
from .current_schema import V6 as _V6
from .publication_schema import V2 as _V2
from .session_schema import V3 as _V3

APPLICATION_ID = 0x41525031
SCHEMA_VERSION = 6


class RegistrySchemaError(ContractError):
    """Uninitialized, unrelated, unsupported or inconsistent Registry schema."""


_V1 = (
    '''CREATE TABLE schema_migrations (
        version INTEGER PRIMARY KEY CHECK(version > 0), checksum TEXT NOT NULL)''',
    '''CREATE TABLE knowledge_bases (
        kb_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(kb_id)) > 0),
        name TEXT NOT NULL CHECK(length(name) > 0),
        status TEXT NOT NULL CHECK(status IN ('active','disabled')),
        config_revision TEXT NOT NULL CHECK(length(trim(config_revision)) > 0))''',
    '''CREATE TABLE documents (
        kb_id TEXT NOT NULL REFERENCES knowledge_bases(kb_id),
        document_id TEXT NOT NULL CHECK(length(trim(document_id)) > 0),
        source_locator TEXT NOT NULL CHECK(length(source_locator) > 0),
        source_base TEXT,
        PRIMARY KEY(kb_id, document_id))''',
    '''CREATE TABLE assets (
        kb_id TEXT NOT NULL REFERENCES knowledge_bases(kb_id),
        asset_id TEXT NOT NULL CHECK(length(trim(asset_id)) > 0),
        sha256 TEXT NOT NULL CHECK(length(sha256)=64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
        storage_ref TEXT NOT NULL CHECK(length(trim(storage_ref)) > 0),
        registration_state TEXT NOT NULL DEFAULT 'registered' CHECK(registration_state='registered'),
        PRIMARY KEY(kb_id, asset_id), UNIQUE(kb_id, asset_id, sha256))''',
    '''CREATE TABLE document_versions (
        kb_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL CHECK(length(trim(version_id)) > 0),
        source_sha256 TEXT NOT NULL,
        source_asset_id TEXT NOT NULL,
        previous_version_id TEXT,
        CHECK(previous_version_id IS NULL OR previous_version_id != version_id),
        PRIMARY KEY(kb_id, document_id, version_id),
        FOREIGN KEY(kb_id, document_id) REFERENCES documents(kb_id, document_id),
        FOREIGN KEY(kb_id, source_asset_id, source_sha256) REFERENCES assets(kb_id, asset_id, sha256),
        FOREIGN KEY(kb_id, document_id, previous_version_id)
            REFERENCES document_versions(kb_id, document_id, version_id))''',
    '''CREATE TABLE processing_revisions (
        kb_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        revision_id TEXT NOT NULL CHECK(length(trim(revision_id)) > 0),
        processor TEXT NOT NULL CHECK(length(processor) > 0),
        processor_version TEXT NOT NULL CHECK(length(processor_version) > 0),
        PRIMARY KEY(kb_id, document_id, version_id, revision_id),
        UNIQUE(kb_id, document_id, version_id, revision_id, processor, processor_version),
        FOREIGN KEY(kb_id, document_id, version_id)
            REFERENCES document_versions(kb_id, document_id, version_id))''',
    '''CREATE TABLE derived_assets (
        kb_id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        processing_revision_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('markdown','docling_json')),
        processor TEXT NOT NULL,
        processor_version TEXT NOT NULL,
        PRIMARY KEY(kb_id, asset_id),
        UNIQUE(kb_id, document_id, version_id, processing_revision_id, asset_id),
        FOREIGN KEY(kb_id, asset_id) REFERENCES assets(kb_id, asset_id),
        FOREIGN KEY(kb_id, document_id, version_id, processing_revision_id, processor, processor_version)
            REFERENCES processing_revisions(kb_id, document_id, version_id, revision_id, processor, processor_version))''',
    '''CREATE TABLE retrieval_units (
        kb_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        version_id TEXT NOT NULL,
        content_revision_id TEXT NOT NULL,
        unit_id TEXT NOT NULL CHECK(length(trim(unit_id)) > 0),
        content_asset_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('whole_document','section','subsection')),
        locator TEXT NOT NULL CHECK(length(locator) > 0),
        parent_unit_id TEXT,
        CHECK(parent_unit_id IS NULL OR parent_unit_id != unit_id),
        PRIMARY KEY(kb_id, document_id, version_id, content_revision_id, unit_id),
        FOREIGN KEY(kb_id, document_id, version_id, content_revision_id, content_asset_id)
            REFERENCES derived_assets(kb_id, document_id, version_id, processing_revision_id, asset_id),
        FOREIGN KEY(kb_id, document_id, version_id, content_revision_id, parent_unit_id)
            REFERENCES retrieval_units(kb_id, document_id, version_id, content_revision_id, unit_id))''',
    '''CREATE TABLE document_relations (
        kb_id TEXT NOT NULL,
        relation_id TEXT NOT NULL CHECK(length(trim(relation_id)) > 0),
        source_document_id TEXT NOT NULL,
        source_version_id TEXT NOT NULL,
        target_locator TEXT NOT NULL CHECK(length(target_locator) > 0),
        target_document_id TEXT,
        target_version_id TEXT,
        kind TEXT NOT NULL CHECK(kind='links_to'),
        CHECK((target_document_id IS NULL) = (target_version_id IS NULL)),
        PRIMARY KEY(kb_id, relation_id),
        FOREIGN KEY(kb_id, source_document_id, source_version_id)
            REFERENCES document_versions(kb_id, document_id, version_id),
        FOREIGN KEY(kb_id, target_document_id, target_version_id)
            REFERENCES document_versions(kb_id, document_id, version_id))''',
)

# Append-only versioned metadata. Mutable KB/document display/source metadata
# can acquire explicit update APIs later; identity changes are never allowed.
_V1 += tuple(f'''CREATE TRIGGER immutable_{table}_{operation.lower()}
    BEFORE {operation} ON {table}
    BEGIN SELECT RAISE(ABORT, 'immutable registry metadata'); END'''
    for table in ('assets', 'document_versions', 'processing_revisions', 'derived_assets',
                  'retrieval_units', 'document_relations') for operation in ('UPDATE', 'DELETE'))
_V1 += (
    """CREATE TRIGGER immutable_kb_identity BEFORE UPDATE OF kb_id ON knowledge_bases
        BEGIN SELECT RAISE(ABORT, 'immutable KB identity'); END""",
    """CREATE TRIGGER immutable_document_identity BEFORE UPDATE OF kb_id, document_id ON documents
        BEGIN SELECT RAISE(ABORT, 'immutable Document identity'); END""",
)
_CHECKSUM = hashlib.sha256('\n'.join(_V1).encode()).hexdigest()


_V2_CHECKSUM = hashlib.sha256('\n'.join(_V2).encode()).hexdigest()
_V3_CHECKSUM = hashlib.sha256('\n'.join(_V3).encode()).hexdigest()

_V4 = ("""CREATE TABLE production_workflows (
    workflow_id TEXT PRIMARY KEY, kb_id TEXT NOT NULL, action TEXT NOT NULL CHECK(action IN ('insert','update')),
    publication_id TEXT NOT NULL, generation_id TEXT NOT NULL, definition_id TEXT NOT NULL,
    physical_index_name TEXT NOT NULL, manifest_sha256 TEXT NOT NULL, namespace TEXT NOT NULL,
    expected_publication_id TEXT, expected_revision INTEGER NOT NULL CHECK(expected_revision>=0),
    cluster_uuid TEXT NOT NULL, index_uuid TEXT, operation_id TEXT NOT NULL UNIQUE,
    stage TEXT NOT NULL CHECK(stage IN ('prepared','building','ready','published','uncertain')),
    revision INTEGER NOT NULL DEFAULT 0 CHECK(revision>=0), error TEXT,
    UNIQUE(kb_id,publication_id), UNIQUE(kb_id,generation_id),
    FOREIGN KEY(kb_id,publication_id,generation_id) REFERENCES publications(kb_id,publication_id,generation_id))""",
    """CREATE TRIGGER production_workflows_insert BEFORE INSERT ON production_workflows
        WHEN NEW.stage!='prepared' OR NEW.revision!=0 OR NEW.index_uuid IS NOT NULL OR NOT EXISTS (
          SELECT 1 FROM publications p JOIN index_generations g ON g.kb_id=p.kb_id AND g.generation_id=p.generation_id
          JOIN publication_environment e ON e.singleton=1
          WHERE p.kb_id=NEW.kb_id AND p.publication_id=NEW.publication_id AND p.generation_id=NEW.generation_id
          AND p.manifest_sha256=NEW.manifest_sha256 AND p.base_publication_id IS NEW.expected_publication_id
          AND p.base_revision=NEW.expected_revision AND g.index_definition_id=NEW.definition_id
          AND g.physical_index_name=NEW.physical_index_name AND e.mode='production' AND e.namespace=NEW.namespace)
        BEGIN SELECT RAISE(ABORT,'invalid production workflow pin'); END""",
    """CREATE TRIGGER production_workflows_pin BEFORE UPDATE OF workflow_id,kb_id,action,publication_id,
        generation_id,definition_id,physical_index_name,manifest_sha256,namespace,expected_publication_id,
        expected_revision,cluster_uuid,operation_id ON production_workflows
        BEGIN SELECT RAISE(ABORT,'immutable workflow pin'); END""",
    """CREATE TRIGGER production_workflows_no_delete BEFORE DELETE ON production_workflows
        BEGIN SELECT RAISE(ABORT,'workflow cannot be deleted'); END""",
    """CREATE TRIGGER production_workflows_transition BEFORE UPDATE ON production_workflows
        WHEN NEW.revision!=OLD.revision+1 OR NOT (
            (OLD.stage='prepared' AND NEW.stage='building' AND NEW.index_uuid IS NULL) OR
            (OLD.stage='building' AND NEW.stage='uncertain' AND NEW.index_uuid IS NULL) OR
            (OLD.stage='building' AND NEW.stage='ready' AND length(NEW.index_uuid)>0 AND EXISTS (
              SELECT 1 FROM publication_validations v WHERE v.kb_id=NEW.kb_id
              AND v.publication_id=NEW.publication_id AND v.environment='production'
              AND v.manifest_sha256=NEW.manifest_sha256
              AND json_extract(v.evidence_json,'$.index_uuid')=NEW.index_uuid
              AND json_extract(v.evidence_json,'$.cluster_uuid')=NEW.cluster_uuid)) OR
            (OLD.stage='ready' AND NEW.stage='published' AND NEW.index_uuid=OLD.index_uuid AND EXISTS (
              SELECT 1 FROM activation_operations a WHERE a.operation_id=NEW.operation_id
              AND a.kb_id=NEW.kb_id AND a.candidate_publication_id=NEW.publication_id
              AND a.result_status='activated')))
        BEGIN SELECT RAISE(ABORT,'invalid workflow transition'); END""",)
_V4_CHECKSUM = hashlib.sha256('\n'.join(_V4).encode()).hexdigest()



# V4 SQL and checksum remain unchanged. Rebuild only this leaf table in V5.
_V5 = (
    *(f'DROP TRIGGER production_workflows_{name}' for name in
      ('insert', 'pin', 'no_delete', 'transition')),
    "ALTER TABLE production_workflows RENAME TO production_workflows_v4",
    _V4[0].replace("('insert','update')", "('insert','update','delete')"),
    "INSERT INTO production_workflows SELECT * FROM production_workflows_v4",
    "DROP TABLE production_workflows_v4",
    *_V4[1:],
    """CREATE TABLE candidate_deletions (
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL, document_id TEXT NOT NULL,
        PRIMARY KEY(kb_id,publication_id),
        FOREIGN KEY(kb_id,publication_id) REFERENCES publications(kb_id,publication_id),
        FOREIGN KEY(kb_id,document_id) REFERENCES documents(kb_id,document_id))""",
    """CREATE TRIGGER candidate_deletions_insert BEFORE INSERT ON candidate_deletions
        WHEN EXISTS (SELECT 1 FROM publication_validations v WHERE v.kb_id=NEW.kb_id
            AND v.publication_id=NEW.publication_id)
        OR EXISTS (SELECT 1 FROM publication_entries e WHERE e.kb_id=NEW.kb_id
            AND e.publication_id=NEW.publication_id AND e.document_id=NEW.document_id)
        OR NOT EXISTS (SELECT 1 FROM publications p JOIN publication_entries e
            ON e.kb_id=p.kb_id AND e.publication_id=p.base_publication_id
            WHERE p.kb_id=NEW.kb_id AND p.publication_id=NEW.publication_id
            AND e.document_id=NEW.document_id)
        BEGIN SELECT RAISE(ABORT,'invalid candidate deletion'); END""",
    """CREATE TRIGGER candidate_deletions_no_update BEFORE UPDATE ON candidate_deletions
        BEGIN SELECT RAISE(ABORT,'immutable candidate deletion'); END""",
    """CREATE TRIGGER candidate_deletions_no_delete BEFORE DELETE ON candidate_deletions
        BEGIN SELECT RAISE(ABORT,'immutable candidate deletion'); END""",
)
_V5_CHECKSUM = hashlib.sha256('\n'.join(_V5).encode()).hexdigest()


_V6_CHECKSUM = hashlib.sha256('\n'.join(_V6).encode()).hexdigest()
_HISTORY = tuple(enumerate((_CHECKSUM, _V2_CHECKSUM, _V3_CHECKSUM, _V4_CHECKSUM,
                            _V5_CHECKSUM, _V6_CHECKSUM), start=1))


def _check_history(db, version):
    if db.execute('PRAGMA application_id').fetchone()[0] != APPLICATION_ID:
        raise RegistrySchemaError('Not an initialized platform Registry')
    if db.execute('PRAGMA user_version').fetchone()[0] != version:
        raise RegistrySchemaError('Unsupported Registry schema version')
    try:
        rows = db.execute('SELECT version, checksum FROM schema_migrations ORDER BY version').fetchall()
    except sqlite3.DatabaseError:
        raise RegistrySchemaError('Registry migration history is missing') from None
    if tuple(tuple(row) for row in rows) != _HISTORY[:version]:
        raise RegistrySchemaError('Registry migration history does not match this implementation')


def check_current(db: sqlite3.Connection) -> None:
    _check_history(db, SCHEMA_VERSION)


def _apply_v2(db: sqlite3.Connection) -> None:
    for statement in _V2:
        db.execute(statement)


def _apply_v3(db: sqlite3.Connection) -> None:
    for statement in _V3:
        db.execute(statement)


def _apply_v1(db: sqlite3.Connection) -> None:
    for statement in _V1:
        db.execute(statement)  # executescript would implicitly commit an open transaction


def _apply_v6(db: sqlite3.Connection) -> None:
    for statement in _V6:
        db.execute(statement)
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise RegistrySchemaError('V6 migration found an invalid foreign key')
    if db.execute("""SELECT 1 FROM kb_heads h WHERE h.revision>0 AND NOT EXISTS (
        SELECT 1 FROM publication_lifecycle l WHERE l.kb_id=h.kb_id
          AND l.publication_id=h.active_publication_id AND l.activated_head_revision=h.revision)""").fetchone():
        raise RegistrySchemaError('ACTIVE Head has no matching activation receipt')


def migrate(db: sqlite3.Connection) -> None:
    if db.in_transaction:
        raise RegistrySchemaError('Migration must own its transaction')
    db.execute('BEGIN IMMEDIATE')
    try:
        version = db.execute('PRAGMA user_version').fetchone()[0]
        application = db.execute('PRAGMA application_id').fetchone()[0]
        if 1 <= version < SCHEMA_VERSION:
            # R2a-1 upgrades only synthetic copies. Normal opens never migrate.
            filename = next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
            if filename:
                checked_local_path(PROJECT_ROOT / 'codex', Path(filename))
        if version == SCHEMA_VERSION:
            check_current(db)
        elif version == 0:
            objects = db.execute("SELECT name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'").fetchall()
            if objects or application not in (0, APPLICATION_ID):
                raise RegistrySchemaError('Refusing to initialize an unrelated or unknown schema')
            _apply_v1(db)
            db.execute('INSERT INTO schema_migrations VALUES (?,?)', (1, _CHECKSUM))
            db.execute(f'PRAGMA application_id={APPLICATION_ID}')
            db.execute('PRAGMA user_version=1')
            version = 1
        elif version not in (1, 2, 3, 4, 5):
            raise RegistrySchemaError('Unknown or newer schema version; no downgrade attempted')
        if version == 1:
            _check_history(db, 1)
            _apply_v2(db)
            db.execute('INSERT INTO schema_migrations VALUES (?,?)', (2, _V2_CHECKSUM))
            db.execute('PRAGMA user_version=2')
            version = 2
        if version == 2:
            _check_history(db, 2)
            _apply_v3(db)
            db.execute('INSERT INTO schema_migrations VALUES (?,?)', (3, _V3_CHECKSUM))
            db.execute('PRAGMA user_version=3')
            version = 3
        if version == 3:
            _check_history(db, 3)
            for statement in _V4:
                db.execute(statement)
            db.execute('INSERT INTO schema_migrations VALUES (?,?)', (4, _V4_CHECKSUM))
            db.execute('PRAGMA user_version=4')
            version = 4
        if version == 4:
            _check_history(db, 4)
            for statement in _V5:
                db.execute(statement)
            db.execute('INSERT INTO schema_migrations VALUES (?,?)', (5, _V5_CHECKSUM))
            db.execute('PRAGMA user_version=5')
            version = 5
        if version == 5:
            _check_history(db, 5)
            _apply_v6(db)
            db.execute('INSERT INTO schema_migrations VALUES (?,?)', (6, _V6_CHECKSUM))
            db.execute('PRAGMA user_version=6')
            check_current(db)
        db.commit()
    except BaseException:
        db.rollback()
        raise
