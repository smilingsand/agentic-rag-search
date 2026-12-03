"""V6 metadata. Pending mutations require the scoped, short-lived writer connection."""

V6 = (
    """CREATE VIEW current_documents AS
        SELECT h.kb_id, h.active_publication_id AS publication_id, h.revision AS head_revision,
               e.document_id, e.version_id, e.revision_id, e.source_asset_id,
               v.source_sha256, d.source_locator, d.source_base
        FROM kb_heads h JOIN publication_entries e
          ON (e.kb_id,e.publication_id)=(h.kb_id,h.active_publication_id)
        JOIN documents d ON (d.kb_id,d.document_id)=(e.kb_id,e.document_id)
        JOIN document_versions v ON (v.kb_id,v.document_id,v.version_id,v.source_asset_id)
                                  =(e.kb_id,e.document_id,e.version_id,e.source_asset_id)""",
    """CREATE VIEW current_document_units AS
        SELECT c.kb_id,c.publication_id,c.head_revision,c.document_id,c.version_id,c.revision_id,
               u.unit_id,u.content_asset_id
        FROM current_documents c JOIN publication_units u
          USING (kb_id,publication_id,document_id,version_id,revision_id)""",
    """CREATE TABLE change_sets (
        kb_id TEXT NOT NULL REFERENCES knowledge_bases(kb_id),
        change_set_id TEXT NOT NULL, operation_id TEXT NOT NULL UNIQUE,
        origin TEXT NOT NULL CHECK(origin IN ('native','legacy_import')),
        state TEXT NOT NULL CHECK(state IN
            ('open','frozen','committed','conflict','cancelled','expired','failed','quarantined')),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=0),
        base_publication_id TEXT, base_revision INTEGER NOT NULL,
        request_json TEXT NOT NULL CHECK(json_valid(request_json)),
        request_sha256 TEXT NOT NULL CHECK(length(request_sha256)=64 AND request_sha256 NOT GLOB '*[^0-9a-f]*'),
        created_at_us INTEGER NOT NULL CHECK(typeof(created_at_us)='integer' AND created_at_us>=0),
        expires_at_us INTEGER NOT NULL CHECK(typeof(expires_at_us)='integer' AND expires_at_us>created_at_us),
        replay_until_us INTEGER NOT NULL CHECK(typeof(replay_until_us)='integer' AND replay_until_us>=expires_at_us),
        allow_empty INTEGER NOT NULL DEFAULT 0 CHECK(allow_empty IN (0,1)),
        candidate_publication_id TEXT, workflow_id TEXT,
        result_json TEXT CHECK(result_json IS NULL OR json_valid(result_json)),
        CHECK(state NOT IN ('frozen','committed') OR candidate_publication_id IS NOT NULL),
        CHECK(state!='committed' OR result_json IS NOT NULL),
        PRIMARY KEY(kb_id,change_set_id),
        FOREIGN KEY(kb_id,base_publication_id) REFERENCES publications(kb_id,publication_id),
        CHECK(typeof(base_revision)='integer' AND
            ((base_publication_id IS NULL AND base_revision=0) OR
             (base_publication_id IS NOT NULL AND base_revision>0))))""",
    """CREATE UNIQUE INDEX one_changeset_workflow ON change_sets(kb_id,workflow_id) WHERE workflow_id IS NOT NULL""",
    """CREATE TABLE change_items (
        kb_id TEXT NOT NULL, change_set_id TEXT NOT NULL, document_id TEXT NOT NULL,
        action TEXT NOT NULL CHECK(action IN ('insert','update','delete')),
        name_key TEXT NOT NULL CHECK(length(name_key)>0), source_locator TEXT NOT NULL,
        expected_version_id TEXT, expected_revision_id TEXT,
        new_version_id TEXT, new_revision_id TEXT,
        item_state TEXT NOT NULL CHECK(item_state IN ('staged','ready','failed','quarantined')),
        reservation_held INTEGER NOT NULL CHECK(reservation_held IN (0,1)),
        PRIMARY KEY(kb_id,change_set_id,document_id),
        FOREIGN KEY(kb_id,change_set_id) REFERENCES change_sets(kb_id,change_set_id),
        FOREIGN KEY(kb_id,document_id) REFERENCES documents(kb_id,document_id),
        FOREIGN KEY(kb_id,document_id,expected_version_id,expected_revision_id)
            REFERENCES processing_revisions(kb_id,document_id,version_id,revision_id),
        FOREIGN KEY(kb_id,document_id,new_version_id) REFERENCES document_versions(kb_id,document_id,version_id),
        FOREIGN KEY(kb_id,document_id,new_version_id,new_revision_id)
            REFERENCES processing_revisions(kb_id,document_id,version_id,revision_id),
        CHECK(new_revision_id IS NULL OR new_version_id IS NOT NULL),
        CHECK(action!='delete' OR (new_version_id IS NULL AND new_revision_id IS NULL)),
        CHECK(item_state!='ready' OR action='delete' OR (new_version_id IS NOT NULL AND new_revision_id IS NOT NULL)),
        CHECK(item_state!='quarantined' OR reservation_held=0),
        CHECK((expected_version_id IS NULL)=(expected_revision_id IS NULL)),
        CHECK(item_state='quarantined' OR (action='insert')=(expected_version_id IS NULL)))""",
    """CREATE UNIQUE INDEX one_pending_name ON change_items(kb_id,name_key) WHERE reservation_held=1""",
    """CREATE UNIQUE INDEX one_pending_document ON change_items(kb_id,document_id) WHERE reservation_held=1""",
    """CREATE TRIGGER change_sets_begin BEFORE INSERT ON change_sets
        WHEN pending_writer(NEW.kb_id,NEW.change_set_id) IS NOT 1 OR NEW.state!='open' OR NEW.revision!=0
          OR NEW.origin!='native' OR NEW.allow_empty!=0 OR NEW.candidate_publication_id IS NOT NULL
          OR NEW.workflow_id IS NOT NULL OR NEW.result_json IS NOT NULL
          OR NOT EXISTS (SELECT 1 FROM publication_environment WHERE mode='offline-test')
          OR NOT EXISTS (SELECT 1 FROM kb_heads h JOIN knowledge_bases k USING(kb_id)
             WHERE h.kb_id=NEW.kb_id AND k.status='active'
             AND h.active_publication_id IS NEW.base_publication_id AND h.revision=NEW.base_revision)
        BEGIN SELECT RAISE(ABORT,'invalid pending registration'); END""",
    """CREATE TRIGGER change_sets_pin BEFORE UPDATE OF kb_id,change_set_id,operation_id,origin,
           base_publication_id,base_revision,request_json,request_sha256,created_at_us,expires_at_us,
           replay_until_us,allow_empty,candidate_publication_id,workflow_id,result_json
           ON change_sets BEGIN SELECT RAISE(ABORT,'immutable change set pin'); END""",
    """CREATE TRIGGER change_sets_close BEFORE UPDATE ON change_sets
        WHEN pending_writer(OLD.kb_id,OLD.change_set_id) IS NOT 1 OR OLD.state!='open'
          OR NEW.state NOT IN ('cancelled','expired') OR NEW.revision!=OLD.revision+1
        BEGIN SELECT RAISE(ABORT,'invalid change set transition'); END""",
    """CREATE TRIGGER change_sets_release AFTER UPDATE OF state ON change_sets
        BEGIN UPDATE change_items SET reservation_held=0
              WHERE kb_id=NEW.kb_id AND change_set_id=NEW.change_set_id; END""",
    """CREATE TRIGGER change_items_stage BEFORE INSERT ON change_items
        WHEN pending_writer(NEW.kb_id,NEW.change_set_id) IS NOT 1 OR NEW.reservation_held!=1
          OR NEW.item_state!='staged' OR NEW.new_version_id IS NOT NULL OR NEW.new_revision_id IS NOT NULL
          OR NOT EXISTS (SELECT 1 FROM change_sets s JOIN kb_heads h USING(kb_id)
            WHERE s.kb_id=NEW.kb_id AND s.change_set_id=NEW.change_set_id AND s.state='open'
            AND h.active_publication_id IS s.base_publication_id AND h.revision=s.base_revision)
          OR NOT EXISTS (SELECT 1 FROM documents d WHERE d.kb_id=NEW.kb_id AND d.document_id=NEW.document_id
            AND d.source_locator=NEW.source_locator AND d.source_base IS NULL)
          OR (NEW.action!='insert' AND NOT EXISTS (SELECT 1 FROM current_documents c
            WHERE (c.kb_id,c.document_id,c.version_id,c.revision_id,c.source_locator)=
              (NEW.kb_id,NEW.document_id,NEW.expected_version_id,NEW.expected_revision_id,NEW.source_locator)))
        BEGIN SELECT RAISE(ABORT,'invalid pending item'); END""",
    """CREATE TRIGGER change_items_pin BEFORE UPDATE OF kb_id,change_set_id,document_id,action,name_key,
           source_locator,expected_version_id,expected_revision_id,item_state,new_version_id,new_revision_id ON change_items
        BEGIN SELECT RAISE(ABORT,'immutable pending item'); END""",
    """CREATE TRIGGER change_items_release BEFORE UPDATE OF reservation_held ON change_items
        WHEN pending_writer(OLD.kb_id,OLD.change_set_id) IS NOT 1 OR OLD.reservation_held!=1
          OR NEW.reservation_held!=0 OR NOT EXISTS (SELECT 1 FROM change_sets
            WHERE kb_id=OLD.kb_id AND change_set_id=OLD.change_set_id AND state IN ('cancelled','expired'))
        BEGIN SELECT RAISE(ABORT,'name still reserved'); END""",
    """CREATE TABLE publication_lifecycle (
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL,
        retention_state TEXT NOT NULL DEFAULT 'live' CHECK(retention_state IN ('live','retired')),
        created_at_us INTEGER NOT NULL CHECK(typeof(created_at_us)='integer' AND created_at_us>=0),
        time_basis TEXT NOT NULL CHECK(time_basis IN ('migration','observed')),
        activated_head_revision INTEGER CHECK(activated_head_revision IS NULL OR
            (typeof(activated_head_revision)='integer' AND activated_head_revision>0)),
        activated_at_us INTEGER, superseded_at_us INTEGER, retire_after_us INTEGER, retired_at_us INTEGER,
        policy_revision TEXT NOT NULL DEFAULT 'unconfigured',
        CHECK((retention_state='retired')=(retired_at_us IS NOT NULL)),
        CHECK(activated_at_us IS NULL OR (typeof(activated_at_us)='integer' AND activated_at_us>=0)),
        CHECK(superseded_at_us IS NULL OR (typeof(superseded_at_us)='integer' AND superseded_at_us>=0)),
        CHECK(retired_at_us IS NULL OR (typeof(retired_at_us)='integer' AND retired_at_us>=0)),
        CHECK(retire_after_us IS NULL OR (typeof(retire_after_us)='integer' AND retire_after_us>=created_at_us)),
        PRIMARY KEY(kb_id,publication_id),
        FOREIGN KEY(kb_id,publication_id) REFERENCES publications(kb_id,publication_id))""",
    """CREATE UNIQUE INDEX one_activation_revision ON publication_lifecycle(kb_id,activated_head_revision)
        WHERE activated_head_revision IS NOT NULL""",
    """INSERT INTO publication_lifecycle(kb_id,publication_id,created_at_us,time_basis,activated_head_revision)
        SELECT p.kb_id,p.publication_id,CAST(strftime('%s','now') AS INTEGER)*1000000,'migration',
               a.resulting_revision
        FROM publications p LEFT JOIN activation_operations a ON a.kb_id=p.kb_id
          AND a.candidate_publication_id=p.publication_id AND a.result_status='activated'""",
    """CREATE TRIGGER lifecycle_new AFTER INSERT ON publications
        BEGIN INSERT INTO publication_lifecycle(kb_id,publication_id,created_at_us,time_basis)
          VALUES(NEW.kb_id,NEW.publication_id,CAST(strftime('%s','now') AS INTEGER)*1000000,'observed'); END""",
    """CREATE TRIGGER lifecycle_insert BEFORE INSERT ON publication_lifecycle
        WHEN NEW.time_basis!='observed' OR NEW.activated_head_revision IS NOT NULL OR NEW.retention_state!='live'
          OR NEW.activated_at_us IS NOT NULL OR NEW.superseded_at_us IS NOT NULL OR NEW.retire_after_us IS NOT NULL
          OR NEW.retired_at_us IS NOT NULL OR NEW.policy_revision!='unconfigured' OR EXISTS (
            SELECT 1 FROM publication_lifecycle WHERE kb_id=NEW.kb_id AND publication_id=NEW.publication_id)
        BEGIN SELECT RAISE(ABORT,'invalid lifecycle identity'); END""",
    """CREATE TRIGGER lifecycle_activate AFTER INSERT ON activation_operations WHEN NEW.result_status='activated'
        BEGIN UPDATE publication_lifecycle SET activated_head_revision=NEW.resulting_revision
            WHERE kb_id=NEW.kb_id AND publication_id=NEW.candidate_publication_id; END""",
    """CREATE TRIGGER lifecycle_pin BEFORE UPDATE OF kb_id,publication_id,retention_state,created_at_us,time_basis,
        activated_at_us,superseded_at_us,retire_after_us,retired_at_us,policy_revision ON publication_lifecycle BEGIN SELECT RAISE(ABORT,'immutable lifecycle identity'); END""",
    """CREATE TRIGGER lifecycle_proof BEFORE UPDATE OF activated_head_revision ON publication_lifecycle
        WHEN OLD.activated_head_revision IS NOT NULL OR NOT EXISTS (SELECT 1 FROM activation_operations a
            WHERE a.kb_id=NEW.kb_id AND a.candidate_publication_id=NEW.publication_id
            AND a.result_status='activated' AND a.resulting_revision=NEW.activated_head_revision)
        BEGIN SELECT RAISE(ABORT,'activation receipt required'); END""",
)

V6 += tuple(f"""CREATE TRIGGER {table}_no_delete BEFORE DELETE ON {table}
    BEGIN SELECT RAISE(ABORT,'preserved V6 metadata'); END"""
    for table in ('change_sets', 'change_items', 'publication_lifecycle'))
