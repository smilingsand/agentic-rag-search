"""Rollback-only scoped admission cleanup against a bound synthetic Registry."""
import pytest
from agentic_rag.offline_cli import workflow
from agentic_rag.registry import maintenance_admission
from agentic_rag.registry.instance_lock import hold
from agentic_rag.registry.offline_disposal_rehearsal import rehearse_admission_scoped_cleanup
from agentic_rag.registry.migrations import RegistrySchemaError
from test_b3_bound_cli import run
from test_b3b2_compact_rooted import b_workflow


def test_scoped_cleanup_rollback_owner_lease_and_schema(tmp_path_factory):
    root = tmp_path_factory.mktemp('x') / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'demo').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    with hold(root):
        pub = workflow(str(root)).pub
        maintenance_admission.install(pub)
        other = maintenance_admission.close(pub, 'other')
        with maintenance_admission.operation(pub, 'demo', 'query'):
            token = maintenance_admission.close(pub, 'demo')
            with pytest.raises(ValueError, match='not drained'):
                rehearse_admission_scoped_cleanup(pub, 'demo', token)
        with pytest.raises(ValueError, match='owner or epoch'):
            rehearse_admission_scoped_cleanup(pub, 'demo', dict(token, epoch=token['epoch'] + 1))
        with pytest.raises(ValueError, match='owner or epoch'):
            rehearse_admission_scoped_cleanup(pub, 'demo', dict(token, owner_id='wrong-owner'))
        result = rehearse_admission_scoped_cleanup(pub, 'demo', token)
        assert result['simulated_rows'] == {'b3_admission_gate': 1}
        assert not result['physical_drop'] and not result['destructive_ready']
        assert maintenance_admission.status(pub, token)['tracked_operations'] == 0
        assert maintenance_admission.status(pub, other)['tracked_operations'] == 0
        def fault(stage):
            if stage == 'after_trigger_removal':
                raise RuntimeError('injected failure')
        with pytest.raises(RuntimeError, match='injected'):
            rehearse_admission_scoped_cleanup(pub, 'demo', token, _fault=fault)
        with pub.registry.connection() as db:
            maintenance_admission.verify(db)
            assert db.execute('SELECT count(*) FROM b3_admission_gate').fetchone()[0] == 2
            assert not db.execute('PRAGMA foreign_key_check').fetchone()
            db.execute('CREATE INDEX unexpected_index ON b3_admission_leases(kb_id)')
        with pytest.raises(RegistrySchemaError, match='definitions or checksum'):
            rehearse_admission_scoped_cleanup(pub, 'demo', token)
        with pub.registry.connection() as db:
            assert db.execute('SELECT count(*) FROM b3_admission_gate').fetchone()[0] == 2



def test_existing_drop_inventory_freezes_admission_epoch_and_owner(tmp_path_factory):
    from agentic_rag.registry.drop_inventory import scoped_registry_keys
    root = tmp_path_factory.mktemp('x') / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'demo').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    with hold(root):
        pub = workflow(str(root)).pub
        maintenance_admission.install(pub)
        other = maintenance_admission.close(pub, 'other')
        with maintenance_admission.operation(pub, 'demo', 'query'):
            token = maintenance_admission.close(pub, 'demo')
            with pub.registry.connection() as db:
                rows, counts, _ = scoped_registry_keys(db, 'demo')
                gate = rows['b3_admission_gate'][0]
                lease = rows['b3_admission_leases'][0]
                assert gate['epoch'] == token['epoch'] and gate['closed'] == 1
                assert len(gate['owner_sha256']) == 64 and 'owner_id' not in gate
                assert lease['epoch'] == token['epoch'] - 1 and lease['kind'] == 'query'
                assert len(lease['owner_sha256']) == 64 and 'owner_id' not in lease
                assert counts['b3_admission_gate'] == counts['b3_admission_leases'] == 1
                assert all(x['kb_id'] == 'demo' for x in rows['b3_admission_gate'])
        maintenance_admission.reopen(pub, token)
        second = maintenance_admission.close(pub, 'demo')
        with pub.registry.connection() as db:
            current, _, _ = scoped_registry_keys(db, 'demo')
            assert current['b3_admission_gate'] != rows['b3_admission_gate']
            assert current['b3_admission_gate'][0]['epoch'] == second['epoch']
            others, _, _ = scoped_registry_keys(db, 'other')
            assert others['b3_admission_gate'][0]['epoch'] == other['epoch']



def test_bound_admission_and_empty_kb_cleanup_commits_with_schema_restored(tmp_path_factory):
    """Synthetic transaction proof only; does not invoke or authorize Full Drop."""
    from agentic_rag.registry.offline_disposal_rehearsal import _delete_scoped, _expected_schema, _TARGET_TABLES
    root = tmp_path_factory.mktemp('x') / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'demo').returncode == 0
    assert run(root, 'new', '--kb', 'other').returncode == 0
    with hold(root):
        pub = workflow(str(root)).pub
        maintenance_admission.install(pub)
        token = maintenance_admission.close(pub, 'demo')
        other = maintenance_admission.close(pub, 'other')
        with pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            maintenance_admission.verify(db)
            expected_tables, expected_triggers = _expected_schema(include_admission=True)
            actual = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE name GLOB 'b3_admission_*'"))
            expected = {name:sql for collection in (expected_tables, expected_triggers)
                        for name,sql in collection.items() if name.startswith('b3_admission_')}
            assert actual == expected
            assert tuple(db.execute("SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id='demo'").fetchone()) == (token['epoch'], token['owner_id'], 1)
            assert not db.execute("SELECT 1 FROM b3_admission_leases WHERE kb_id='demo'").fetchone()
            before = [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            present = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            targets = ('b3_admission_gate',) + tuple(t for t in _TARGET_TABLES if t in present)
            deleted, _ = _delete_scoped(db, 'demo', targets)
            assert deleted['b3_admission_gate'] == 1
            assert deleted['knowledge_bases'] == 1
            assert not db.execute('PRAGMA foreign_key_check').fetchone()
            assert before == [tuple(row) for row in db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name")]
            maintenance_admission.verify(db)
            db.commit()
        with pub.registry.connection() as db:
            assert not db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='demo'").fetchone()
            assert not db.execute("SELECT 1 FROM b3_admission_gate WHERE kb_id='demo'").fetchone()
            assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='other'").fetchone()
            assert tuple(db.execute("SELECT epoch,owner_id,closed FROM b3_admission_gate WHERE kb_id='other'").fetchone()) == (other['epoch'], other['owner_id'], 1)
            maintenance_admission.verify(db)
            assert not db.execute('PRAGMA foreign_key_check').fetchone()



def test_b_preflight_validates_admission_but_drop_gate_stays_closed(b_workflow):
    from agentic_rag.registry import offline_drop_gate
    from agentic_rag.registry.offline_disposal_rehearsal import _preflight_b_drop
    w, _, _ = b_workflow
    maintenance_admission.install(w.pub)
    with w.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        _preflight_b_drop(db, 'c', w.pub.store)
        with pytest.raises(RegistrySchemaError, match='partial durable admission'):
            offline_drop_gate.close(db, 'c', _b_store=w.pub.store)
        assert not db.execute("SELECT 1 FROM offline_drop_gates WHERE kb_id='c'").fetchone()
        db.execute('CREATE INDEX foreign_admission_index ON b3_admission_gate(epoch)')
        with pytest.raises(RegistrySchemaError, match='definitions or checksum'):
            _preflight_b_drop(db, 'c', w.pub.store)
        db.rollback()
