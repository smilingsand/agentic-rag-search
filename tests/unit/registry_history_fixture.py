"""Rebuild small synthetic V3/V4/V5 fixtures using their original constrained schemas."""
from agentic_rag.registry import migrations


def copy_registry_fixture(source, target, version):
    assert version in (3, 4, 5) and not target.in_transaction
    assert not target.execute('SELECT 1 FROM sqlite_master').fetchone()
    target.execute('PRAGMA foreign_keys=ON')
    target.execute('BEGIN IMMEDIATE')
    for number in range(1, version + 1):
        statements = getattr(migrations, f'_V{number}')
        for sql in statements:
            target.execute(sql)
        checksum = migrations._CHECKSUM if number == 1 else getattr(migrations, f'_V{number}_CHECKSUM')
        target.execute('INSERT INTO schema_migrations VALUES (?,?)', (number, checksum))
    tables = [r[0] for r in target.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY rowid")]
    def copy_rows(table):
        for row in source.execute(f'SELECT * FROM {table} ORDER BY rowid'):
            target.execute(f'INSERT INTO {table} VALUES ({",".join("?" for _ in row)})', tuple(row))
    deferred = {'schema_migrations', 'kb_heads', 'session_clock', 'query_sessions',
                'session_operations', 'production_workflows'}
    for table in tables:
        if table not in deferred:
            copy_rows(table)
    for op in source.execute("SELECT * FROM activation_operations WHERE result_status='activated' ORDER BY resulting_revision"):
        assert target.execute("""UPDATE kb_heads SET active_publication_id=?,revision=?
            WHERE kb_id=? AND active_publication_id IS ? AND revision=?""",
            (op['resulting_publication_id'], op['resulting_revision'], op['kb_id'],
             op['expected_publication_id'], op['expected_revision'])).rowcount == 1
    target.execute('UPDATE session_clock SET last_seen=?',
                   tuple(source.execute('SELECT last_seen FROM session_clock').fetchone()))
    # These fixtures contain only new active sessions pinned at the restored HEAD.
    copy_rows('query_sessions')
    copy_rows('session_operations')
    if version >= 4:
        for row in source.execute('SELECT * FROM production_workflows'):
            # Replay the synthetic successful workflow through all V4 guards.
            assert row['stage'] == 'published' and row['revision'] == 3
            values = dict(row)
            values.update(stage='prepared', revision=0, index_uuid=None)
            target.execute(f'INSERT INTO production_workflows VALUES ({",".join("?" for _ in values)})',
                           tuple(values.values()))
            for rev, stage in enumerate(('building', 'ready', 'published'), start=1):
                target.execute('UPDATE production_workflows SET stage=?,revision=?,index_uuid=? WHERE workflow_id=?',
                               (stage, rev, None if rev == 1 else row['index_uuid'], row['workflow_id']))
    target.execute(f'PRAGMA application_id={migrations.APPLICATION_ID}')
    target.execute(f'PRAGMA user_version={version}')
    assert not target.execute('PRAGMA foreign_key_check').fetchall()
    for table in tables:
        expected = [tuple(r) for r in source.execute(f'SELECT * FROM {table} ORDER BY rowid')]
        if table == 'schema_migrations':
            expected = expected[:version]
        assert [tuple(r) for r in target.execute(f'SELECT * FROM {table} ORDER BY rowid')] == expected
    target.commit()
