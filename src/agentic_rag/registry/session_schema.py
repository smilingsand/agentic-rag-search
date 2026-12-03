"""Append-only V3. One inseparable Session/Lease row; no GC."""

V3 = (
    '''CREATE TABLE session_clock (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        last_seen INTEGER NOT NULL CHECK(typeof(last_seen)='integer' AND last_seen>=0))''',
    '''INSERT INTO session_clock VALUES(1,0)''',
    '''CREATE TRIGGER monotonic_session_clock BEFORE UPDATE ON session_clock
        WHEN NEW.singleton!=OLD.singleton OR NEW.last_seen<OLD.last_seen
        BEGIN SELECT RAISE(ABORT,'clock watermark cannot decrease'); END''',
    '''CREATE TRIGGER preserve_session_clock BEFORE DELETE ON session_clock
        BEGIN SELECT RAISE(ABORT,'clock watermark cannot be deleted'); END''',
    '''CREATE TABLE query_sessions (
        session_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(session_id))>0),
        lease_id TEXT NOT NULL UNIQUE CHECK(length(trim(lease_id))>0),
        create_operation_id TEXT NOT NULL UNIQUE CHECK(length(trim(create_operation_id))>0),
        create_request TEXT NOT NULL CHECK(json_valid(create_request)),
        token_sha256 TEXT NOT NULL CHECK(length(token_sha256)=64 AND token_sha256 NOT GLOB '*[^0-9a-f]*'),
        kb_id TEXT NOT NULL, publication_id TEXT NOT NULL, generation_id TEXT NOT NULL,
        manifest_sha256 TEXT NOT NULL,
        environment TEXT NOT NULL, namespace TEXT NOT NULL,
        pinned_head_revision INTEGER NOT NULL CHECK(typeof(pinned_head_revision)='integer' AND pinned_head_revision>0),
        created_at INTEGER NOT NULL CHECK(typeof(created_at)='integer' AND created_at>=0),
        expires_at INTEGER NOT NULL CHECK(typeof(expires_at)='integer' AND expires_at>created_at),
        max_expires_at INTEGER NOT NULL CHECK(typeof(max_expires_at)='integer' AND max_expires_at>=expires_at),
        revision INTEGER NOT NULL CHECK(typeof(revision)='integer' AND revision>=0),
        state TEXT NOT NULL CHECK(state IN ('active','closed','expired','revoked')),
        FOREIGN KEY(kb_id,publication_id,generation_id)
            REFERENCES publication_validations(kb_id,publication_id,generation_id),
        FOREIGN KEY(kb_id,publication_id,manifest_sha256)
            REFERENCES publications(kb_id,publication_id,manifest_sha256),
        FOREIGN KEY(environment,namespace) REFERENCES publication_environment(mode,namespace))''',
    '''CREATE INDEX session_generation ON query_sessions(kb_id,generation_id,state,expires_at)''',
    '''CREATE TRIGGER session_insert_binding BEFORE INSERT ON query_sessions
        WHEN NEW.state!='active' OR NEW.revision!=0 OR NOT EXISTS(
            SELECT 1 FROM kb_heads h JOIN publication_validations v
              ON v.kb_id=h.kb_id AND v.publication_id=h.active_publication_id
            JOIN knowledge_bases k ON k.kb_id=h.kb_id
            WHERE h.kb_id=NEW.kb_id AND h.active_publication_id=NEW.publication_id
              AND h.revision=NEW.pinned_head_revision AND k.status='active'
              AND v.generation_id=NEW.generation_id AND v.manifest_sha256=NEW.manifest_sha256
              AND v.environment=NEW.environment AND v.namespace=NEW.namespace)
        BEGIN SELECT RAISE(ABORT,'Session must bind the validated Head'); END''',
    '''CREATE TRIGGER immutable_session_binding BEFORE UPDATE OF
        session_id,lease_id,create_operation_id,create_request,token_sha256,kb_id,publication_id,
        generation_id,manifest_sha256,environment,namespace,pinned_head_revision,created_at,max_expires_at
        ON query_sessions BEGIN SELECT RAISE(ABORT,'immutable Session binding'); END''',
    '''CREATE TRIGGER session_transition BEFORE UPDATE ON query_sessions
        WHEN OLD.state!='active' OR NEW.revision!=OLD.revision+1 OR NEW.expires_at<OLD.expires_at
          OR (NEW.state!='active' AND NEW.expires_at!=OLD.expires_at)
        BEGIN SELECT RAISE(ABORT,'invalid Session transition'); END''',
    '''CREATE TRIGGER preserve_session BEFORE DELETE ON query_sessions
        BEGIN SELECT RAISE(ABORT,'Session history cannot be deleted'); END''',
    '''CREATE TABLE session_operations (
        operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(trim(operation_id))>0),
        session_id TEXT NOT NULL REFERENCES query_sessions(session_id),
        request_json TEXT NOT NULL CHECK(json_valid(request_json)),
        result_json TEXT NOT NULL CHECK(json_valid(result_json)))''',
)
V3 += tuple(f'''CREATE TRIGGER immutable_session_operation_{op.lower()}
    BEFORE {op} ON session_operations
    BEGIN SELECT RAISE(ABORT,'immutable Session receipt'); END''' for op in ('UPDATE', 'DELETE'))
