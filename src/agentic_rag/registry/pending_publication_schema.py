"""Opt-in offline publication extension, installed only over exact preparation rev 1."""
from . import pending_preparation_schema as previous
from .current_schema import V6
from .migrations import RegistrySchemaError
from agentic_rag.publication.manifest import digest


_TABLE = """CREATE TABLE pending_publications (
    kb_id TEXT NOT NULL, change_set_id TEXT NOT NULL, publication_id TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL, pin_json TEXT NOT NULL CHECK(json_valid(pin_json)),
    stage TEXT NOT NULL CHECK(stage IN ('prepared','building','created','sealing','ready','publishing','activated','conflict')),
    index_uuid TEXT, PRIMARY KEY(kb_id,change_set_id), UNIQUE(kb_id,publication_id),
    FOREIGN KEY(kb_id,change_set_id) REFERENCES change_sets(kb_id,change_set_id),
    FOREIGN KEY(kb_id,publication_id,manifest_sha256) REFERENCES publications(kb_id,publication_id,manifest_sha256))"""
_PATCH = {
    'change_sets_pin': """CREATE TRIGGER change_sets_pin BEFORE UPDATE OF kb_id,change_set_id,operation_id,origin,
        base_publication_id,base_revision,request_json,request_sha256,created_at_us,expires_at_us,
        replay_until_us,allow_empty ON change_sets BEGIN SELECT RAISE(ABORT,'immutable request'); END""",
    'change_sets_close': """CREATE TRIGGER change_sets_close BEFORE UPDATE ON change_sets
        WHEN NEW.revision!=OLD.revision+1 OR NOT (
          (NEW.candidate_publication_id IS OLD.candidate_publication_id AND NEW.workflow_id IS OLD.workflow_id
           AND NEW.result_json IS OLD.result_json AND (
            (OLD.state IN ('open','frozen') AND NEW.state IN ('cancelled','expired')
             AND pending_writer(OLD.kb_id,OLD.change_set_id) IS 1)
            OR (OLD.state='open' AND NEW.state='open' AND pending_writer(OLD.kb_id,OLD.change_set_id) IS 2)))
          OR (pending_writer(OLD.kb_id,OLD.change_set_id) IS 3 AND EXISTS (
            SELECT 1 FROM pending_publications w WHERE w.kb_id=OLD.kb_id AND w.change_set_id=OLD.change_set_id
            AND w.publication_id=NEW.candidate_publication_id AND NEW.workflow_id=OLD.change_set_id
            AND ((OLD.state='open' AND NEW.state='frozen' AND w.stage='prepared' AND NEW.result_json IS NULL
                   AND NOT EXISTS(SELECT 1 FROM change_items i WHERE i.kb_id=w.kb_id AND i.change_set_id=w.change_set_id
                       AND (i.item_state!='ready' OR i.reservation_held!=1)))
              OR (OLD.state='frozen' AND w.stage=CASE NEW.state WHEN 'committed' THEN 'activated' WHEN 'conflict' THEN 'conflict' END
                   AND NEW.result_json IS NOT NULL AND EXISTS(SELECT 1 FROM activation_operations a
                     WHERE a.operation_id=OLD.operation_id AND a.kb_id=w.kb_id AND a.candidate_publication_id=w.publication_id
                     AND a.result_status=w.stage))))))
        BEGIN SELECT RAISE(ABORT,'invalid batch transition'); END""",
    'change_sets_release': """CREATE TRIGGER change_sets_release AFTER UPDATE OF state ON change_sets
        WHEN NEW.state IN ('committed','conflict','cancelled','expired') BEGIN UPDATE change_items SET reservation_held=0
        WHERE kb_id=NEW.kb_id AND change_set_id=NEW.change_set_id; END""",
    'change_items_release': """CREATE TRIGGER change_items_release BEFORE UPDATE OF reservation_held ON change_items
        WHEN OLD.reservation_held!=1 OR NEW.reservation_held!=0 OR NOT EXISTS(SELECT 1 FROM change_sets s
          WHERE s.kb_id=OLD.kb_id AND s.change_set_id=OLD.change_set_id AND
          ((s.state IN ('cancelled','expired') AND pending_writer(s.kb_id,s.change_set_id) IS 1)
           OR (s.state IN ('committed','conflict') AND pending_writer(s.kb_id,s.change_set_id) IS 3)))
        BEGIN SELECT RAISE(ABORT,'name still reserved'); END""",
    'lifecycle_pin': """CREATE TRIGGER lifecycle_pin BEFORE UPDATE OF kb_id,publication_id,retention_state,created_at_us,time_basis,
        retire_after_us,retired_at_us,policy_revision ON publication_lifecycle
        BEGIN SELECT RAISE(ABORT,'immutable lifecycle identity'); END""",
}
_EXTRA = (
    """CREATE TABLE pending_publication_migration (
        revision INTEGER PRIMARY KEY CHECK(revision=2), predecessor TEXT NOT NULL, checksum TEXT NOT NULL)""",
    _TABLE,
    """CREATE TRIGGER pending_pub_insert BEFORE INSERT ON pending_publications
        WHEN pending_writer(NEW.kb_id,NEW.change_set_id) IS NOT 3 OR NEW.stage!='prepared' OR NEW.index_uuid IS NOT NULL
        OR EXISTS(SELECT 1 FROM pending_publications WHERE (kb_id,change_set_id)=(NEW.kb_id,NEW.change_set_id)
            OR (kb_id,publication_id)=(NEW.kb_id,NEW.publication_id))
        BEGIN SELECT RAISE(ABORT,'invalid workflow binding'); END""",
    """CREATE TRIGGER pending_pub_pin BEFORE UPDATE OF kb_id,change_set_id,publication_id,manifest_sha256,pin_json
        ON pending_publications BEGIN SELECT RAISE(ABORT,'immutable workflow pin'); END""",
    """CREATE TRIGGER pending_pub_transition BEFORE UPDATE ON pending_publications
        WHEN pending_writer(OLD.kb_id,OLD.change_set_id) IS NOT 3 OR NOT (
         (OLD.stage='prepared' AND NEW.stage='building' AND NEW.index_uuid IS NULL)
         OR (OLD.stage='building' AND NEW.stage='created' AND length(trim(NEW.index_uuid))>0 AND NEW.index_uuid IS NOT NULL)
         OR (OLD.stage='created' AND NEW.stage='sealing' AND NEW.index_uuid IS OLD.index_uuid)
         OR (OLD.stage='sealing' AND NEW.stage='ready' AND NEW.index_uuid IS OLD.index_uuid)
         OR (OLD.stage='ready' AND NEW.stage='publishing' AND NEW.index_uuid IS OLD.index_uuid)
         OR (OLD.stage='publishing' AND NEW.stage IN ('activated','conflict') AND NEW.index_uuid IS OLD.index_uuid))
        BEGIN SELECT RAISE(ABORT,'invalid workflow stage'); END""",
    """CREATE TRIGGER pending_pub_validate BEFORE INSERT ON publication_validations
        WHEN EXISTS(SELECT 1 FROM pending_publications WHERE (kb_id,publication_id)=(NEW.kb_id,NEW.publication_id)
                    AND stage!='sealing')
        BEGIN SELECT RAISE(ABORT,'scoped full readback required'); END""",
    """CREATE TRIGGER pending_pub_head_insert BEFORE INSERT ON kb_heads WHEN EXISTS(SELECT 1 FROM pending_publications
        WHERE (kb_id,publication_id)=(NEW.kb_id,NEW.active_publication_id))
        BEGIN SELECT RAISE(ABORT,'scoped HEAD update required'); END""",
    """CREATE TRIGGER pending_pub_head BEFORE UPDATE ON kb_heads WHEN EXISTS(SELECT 1 FROM pending_publications w
        WHERE w.kb_id=NEW.kb_id AND w.publication_id=NEW.active_publication_id AND w.stage!='publishing')
        BEGIN SELECT RAISE(ABORT,'pending candidate requires atomic publication'); END""",
    """CREATE TRIGGER pending_pub_receipt BEFORE INSERT ON activation_operations
        WHEN EXISTS(SELECT 1 FROM change_sets s WHERE s.operation_id=NEW.operation_id AND s.state!='frozen')
          OR EXISTS(SELECT 1 FROM pending_publications w JOIN change_sets s USING(kb_id,change_set_id)
            WHERE (s.operation_id=NEW.operation_id OR (w.kb_id,w.publication_id)=(NEW.kb_id,NEW.candidate_publication_id))
            AND NOT (w.stage='publishing' AND s.operation_id=NEW.operation_id
                     AND (w.kb_id,w.publication_id)=(NEW.kb_id,NEW.candidate_publication_id)))
        BEGIN SELECT RAISE(ABORT,'pending candidate requires scoped receipt'); END""",
    """CREATE TRIGGER pending_pub_times BEFORE UPDATE OF activated_at_us,superseded_at_us ON publication_lifecycle
        WHEN NOT EXISTS(SELECT 1 FROM pending_publications w JOIN change_sets s USING(kb_id,change_set_id)
          JOIN activation_operations a ON a.operation_id=s.operation_id
          WHERE w.kb_id=NEW.kb_id AND w.stage='publishing' AND a.result_status='activated' AND
          ((w.publication_id=NEW.publication_id AND OLD.activated_at_us IS NULL AND NEW.activated_at_us IS NOT NULL
            AND NEW.superseded_at_us IS OLD.superseded_at_us)
           OR (s.base_publication_id=NEW.publication_id AND OLD.superseded_at_us IS NULL AND NEW.superseded_at_us IS NOT NULL
            AND NEW.activated_at_us IS OLD.activated_at_us)))
        BEGIN SELECT RAISE(ABORT,'atomic activation required for lifecycle time'); END""",
) + tuple(f"CREATE TRIGGER pending_pub_preserve_{op} BEFORE {op} ON pending_publication_migration "
          + ("WHEN EXISTS(SELECT 1 FROM pending_publication_migration) " if op == 'INSERT' else '')
          + "BEGIN SELECT RAISE(ABORT,'preserved migration'); END" for op in ('INSERT','UPDATE','DELETE')) + (
    """CREATE TRIGGER pending_pub_no_delete BEFORE DELETE ON pending_publications
        BEGIN SELECT RAISE(ABORT,'preserved workflow'); END""",)

_STEPS = tuple('DROP TRIGGER '+name for name in _PATCH) + _EXTRA + tuple(_PATCH.values())
CHECKSUM = digest('\n'.join(_STEPS).encode())
_OLD_LIFECYCLE = {s.split()[2]: s for s in V6 if s.startswith(('CREATE TRIGGER lifecycle_', 'CREATE TRIGGER publication_lifecycle_no_delete'))}
_LIFECYCLE_QUERY = """SELECT name,sql FROM sqlite_master WHERE name GLOB 'lifecycle_*'
    OR (type='trigger' AND tbl_name='publication_lifecycle')"""
_EXTENSION_QUERY = """SELECT name,sql FROM sqlite_master WHERE name GLOB 'pending_pub*'
    OR (type='trigger' AND tbl_name IN ('pending_publications','pending_publication_migration'))"""
_PUBLICATION_OBJECTS = _OLD_LIFECYCLE | {'lifecycle_pin': _PATCH['lifecycle_pin']} | {s.split()[2]: s for s in _EXTRA}


def verify(db, triggers):
    expected = previous._ENABLED | {k: v for k, v in _PATCH.items() if k.startswith('change_')}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='r2a8_production_migration'").fetchone():
        from .pending_production_schema import verify as verify_production
        verify_production(db, triggers)
    elif triggers != expected:
        raise RegistrySchemaError('Unexpected pending publication constraints')
    actual = dict(db.execute(_LIFECYCLE_QUERY)) | dict(db.execute(_EXTENSION_QUERY))
    if actual != _PUBLICATION_OBJECTS:
        raise RegistrySchemaError('Pending publication extension is incomplete')
    if [tuple(r) for r in db.execute('SELECT * FROM pending_publication_migration')] != [(2, previous.EXTENSION_SHA256, CHECKSUM)]:
        raise RegistrySchemaError('Unknown publication migration checksum')


def install(db):
    if not previous.preparation_enabled(db):
        raise RegistrySchemaError('Publication requires the installed preparation revision')
    previous.install_preparation(db)
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_publication_migration'").fetchone():
        return
    if dict(db.execute(_LIFECYCLE_QUERY)) != _OLD_LIFECYCLE:
        raise RegistrySchemaError('Unexpected lifecycle constraints')
    db.execute('SAVEPOINT install_pending_publication')
    try:
        for sql in _STEPS:
            db.execute(sql)
        db.execute('INSERT INTO pending_publication_migration VALUES(2,?,?)', (previous.EXTENSION_SHA256, CHECKSUM))
        if not previous.preparation_enabled(db) or db.execute('PRAGMA foreign_key_check').fetchone():
            raise RegistrySchemaError('Publication migration verification failed')
    except BaseException:
        db.execute('ROLLBACK TO install_pending_publication')
        raise
    finally:
        db.execute('RELEASE install_pending_publication')
