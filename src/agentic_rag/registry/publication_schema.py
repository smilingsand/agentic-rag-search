"""Append-only M2-A schema. V1 SQL and its checksum remain unchanged."""

V2 = (
    '''CREATE TABLE publication_environment (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        mode TEXT NOT NULL CHECK(mode IN ('production','offline-test')),
        namespace TEXT NOT NULL CHECK(length(trim(namespace))>0),
        store_root TEXT NOT NULL CHECK(length(store_root)>0),
        UNIQUE(mode,namespace))''',
    '''CREATE TABLE index_definitions (
        kb_id TEXT NOT NULL REFERENCES knowledge_bases(kb_id),
        index_definition_id TEXT NOT NULL CHECK(length(trim(index_definition_id))>0),
        backend TEXT NOT NULL CHECK(length(trim(backend))>0),
        strategy TEXT NOT NULL CHECK(length(trim(strategy))>0),
        schema_version TEXT NOT NULL CHECK(length(trim(schema_version))>0),
        PRIMARY KEY(kb_id,index_definition_id),
        UNIQUE(kb_id,index_definition_id,schema_version))''',
    '''CREATE TABLE index_generations (
        kb_id TEXT NOT NULL,
        generation_id TEXT NOT NULL CHECK(length(trim(generation_id))>0),
        index_definition_id TEXT NOT NULL,
        schema_version TEXT NOT NULL,
        generation_number INTEGER NOT NULL CHECK(typeof(generation_number)='integer' AND generation_number>0),
        physical_index_name TEXT NOT NULL UNIQUE CHECK(length(physical_index_name)>0),
        PRIMARY KEY(kb_id,generation_id),
        UNIQUE(kb_id,index_definition_id,generation_number),
        FOREIGN KEY(kb_id,index_definition_id,schema_version)
            REFERENCES index_definitions(kb_id,index_definition_id,schema_version))''',
    '''CREATE TABLE publications (
        kb_id TEXT NOT NULL,
        publication_id TEXT NOT NULL CHECK(length(trim(publication_id))>0),
        generation_id TEXT NOT NULL,
        base_publication_id TEXT,
        base_revision INTEGER NOT NULL CHECK(typeof(base_revision)='integer' AND base_revision>=0),
        manifest_asset_id TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL CHECK(length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
        PRIMARY KEY(kb_id,publication_id),
        UNIQUE(kb_id,generation_id),
        UNIQUE(kb_id,publication_id,generation_id),
        UNIQUE(kb_id,publication_id,manifest_sha256),
        CHECK(base_publication_id IS NULL OR base_publication_id!=publication_id),
        FOREIGN KEY(kb_id,generation_id) REFERENCES index_generations(kb_id,generation_id),
        FOREIGN KEY(kb_id,base_publication_id) REFERENCES publications(kb_id,publication_id),
        FOREIGN KEY(kb_id,manifest_asset_id,manifest_sha256) REFERENCES assets(kb_id,asset_id,sha256))''',
    '''CREATE UNIQUE INDEX version_source_binding ON document_versions
        (kb_id,document_id,version_id,source_asset_id)''',
    '''CREATE UNIQUE INDEX unit_asset_binding ON retrieval_units
        (kb_id,document_id,version_id,content_revision_id,unit_id,content_asset_id)''',
    '''CREATE TABLE publication_entries (
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL,
        document_id TEXT NOT NULL, version_id TEXT NOT NULL, revision_id TEXT NOT NULL,
        source_asset_id TEXT NOT NULL,
        PRIMARY KEY(kb_id,publication_id,document_id,version_id,revision_id),
        FOREIGN KEY(kb_id,publication_id) REFERENCES publications(kb_id,publication_id),
        FOREIGN KEY(kb_id,document_id,version_id,revision_id)
            REFERENCES processing_revisions(kb_id,document_id,version_id,revision_id),
        FOREIGN KEY(kb_id,document_id,version_id,source_asset_id)
            REFERENCES document_versions(kb_id,document_id,version_id,source_asset_id))''',
    '''CREATE TABLE publication_derived_assets (
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL,
        document_id TEXT NOT NULL, version_id TEXT NOT NULL, revision_id TEXT NOT NULL,
        asset_id TEXT NOT NULL,
        PRIMARY KEY(kb_id,publication_id,asset_id),
        UNIQUE(kb_id,publication_id,document_id,version_id,revision_id,asset_id),
        FOREIGN KEY(kb_id,publication_id,document_id,version_id,revision_id)
            REFERENCES publication_entries(kb_id,publication_id,document_id,version_id,revision_id),
        FOREIGN KEY(kb_id,document_id,version_id,revision_id,asset_id)
            REFERENCES derived_assets(kb_id,document_id,version_id,processing_revision_id,asset_id))''',
    '''CREATE TABLE publication_units (
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL,
        document_id TEXT NOT NULL, version_id TEXT NOT NULL, revision_id TEXT NOT NULL,
        unit_id TEXT NOT NULL, content_asset_id TEXT NOT NULL,
        PRIMARY KEY(kb_id,publication_id,document_id,version_id,revision_id,unit_id),
        FOREIGN KEY(kb_id,publication_id,document_id,version_id,revision_id,content_asset_id)
            REFERENCES publication_derived_assets(kb_id,publication_id,document_id,version_id,revision_id,asset_id),
        FOREIGN KEY(kb_id,document_id,version_id,revision_id,unit_id,content_asset_id)
            REFERENCES retrieval_units(kb_id,document_id,version_id,content_revision_id,unit_id,content_asset_id))''',
    '''CREATE TABLE publication_validations (
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL, generation_id TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        environment TEXT NOT NULL CHECK(environment IN ('production','offline-test')),
        namespace TEXT NOT NULL CHECK(length(trim(namespace))>0),
        evidence_json TEXT NOT NULL CHECK(json_valid(evidence_json)),
        CHECK(json_extract(evidence_json,'$.environment') IS environment
          AND json_extract(evidence_json,'$.namespace') IS namespace
          AND json_extract(evidence_json,'$.kb_id') IS kb_id
          AND json_extract(evidence_json,'$.publication_id') IS publication_id
          AND json_extract(evidence_json,'$.generation_id') IS generation_id
          AND json_extract(evidence_json,'$.manifest_sha256') IS manifest_sha256),
        PRIMARY KEY(kb_id,publication_id),
        FOREIGN KEY(environment,namespace) REFERENCES publication_environment(mode,namespace),
        UNIQUE(kb_id,publication_id,generation_id),
        FOREIGN KEY(kb_id,publication_id,generation_id) REFERENCES publications(kb_id,publication_id,generation_id),
        FOREIGN KEY(kb_id,publication_id,manifest_sha256) REFERENCES publications(kb_id,publication_id,manifest_sha256))''',
    '''CREATE TABLE kb_heads (
        kb_id TEXT PRIMARY KEY NOT NULL REFERENCES knowledge_bases(kb_id),
        active_publication_id TEXT,
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=0),
        CHECK((revision=0 AND active_publication_id IS NULL) OR (revision>0 AND active_publication_id IS NOT NULL)),
        FOREIGN KEY(kb_id,active_publication_id) REFERENCES publication_validations(kb_id,publication_id))''',
    '''INSERT INTO kb_heads SELECT kb_id,NULL,0 FROM knowledge_bases''',
    '''CREATE TRIGGER create_kb_head AFTER INSERT ON knowledge_bases
        BEGIN INSERT INTO kb_heads VALUES(NEW.kb_id,NULL,0); END''',
    '''CREATE TABLE activation_operations (
        operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(operation_id))>0),
        kb_id TEXT NOT NULL, candidate_publication_id TEXT NOT NULL,
        expected_publication_id TEXT, expected_revision INTEGER NOT NULL CHECK(expected_revision>=0),
        request_json TEXT NOT NULL CHECK(json_valid(request_json)),
        request_sha256 TEXT NOT NULL CHECK(length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'),
        result_status TEXT NOT NULL CHECK(result_status IN ('activated','conflict')),
        resulting_publication_id TEXT, resulting_revision INTEGER NOT NULL CHECK(resulting_revision>=0),
        FOREIGN KEY(kb_id,candidate_publication_id) REFERENCES publication_validations(kb_id,publication_id),
        FOREIGN KEY(kb_id,expected_publication_id) REFERENCES publications(kb_id,publication_id),
        FOREIGN KEY(kb_id,resulting_publication_id) REFERENCES publications(kb_id,publication_id))''',
    '''CREATE UNIQUE INDEX one_activation_per_candidate ON activation_operations(kb_id,candidate_publication_id)
        WHERE result_status='activated' ''',
    '''CREATE TRIGGER monotonic_kb_head BEFORE UPDATE ON kb_heads
        WHEN NEW.kb_id!=OLD.kb_id OR NEW.revision!=OLD.revision+1
            OR NEW.active_publication_id IS OLD.active_publication_id
        BEGIN SELECT RAISE(ABORT,'invalid Head transition'); END''',
    '''CREATE TRIGGER preserve_kb_head BEFORE DELETE ON kb_heads
        BEGIN SELECT RAISE(ABORT,'Head cannot be deleted'); END''',
)

V2 += tuple(f'''CREATE TRIGGER immutable_{table}_{operation.lower()} BEFORE {operation} ON {table}
    BEGIN SELECT RAISE(ABORT,'immutable publication metadata'); END'''
    for table in ('publication_environment', 'index_definitions', 'index_generations', 'publications',
                  'publication_entries', 'publication_derived_assets', 'publication_units',
                  'publication_validations', 'activation_operations')
    for operation in ('UPDATE', 'DELETE'))
V2 += tuple(f'''CREATE TRIGGER sealed_{table} BEFORE INSERT ON {table}
    WHEN EXISTS(SELECT 1 FROM publication_validations
        WHERE kb_id=NEW.kb_id AND publication_id=NEW.publication_id)
    BEGIN SELECT RAISE(ABORT,'validated Manifest is sealed'); END'''
    for table in ('publication_entries', 'publication_derived_assets', 'publication_units'))
