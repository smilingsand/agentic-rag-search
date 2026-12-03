"""Real subprocess CLI ownership for a fresh synthetic bound instance."""
import os
import subprocess
import sys
import pytest
from agentic_rag.registry.instance_lock import hold

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows lock required')


def run(root, action, *extra, bound=True):
    cmd = [sys.executable, '-B', str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'), action,
           '--offline-test', '--storage-root', str(root)]
    if bound:
        cmd.append('--bound-instance')
    return subprocess.run(cmd + list(extra), capture_output=True, text=True, timeout=60)


def test_cli_bound_creation_access_and_competing_process(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('x')
    root = tmp_path / 'i'
    result = run(root, 'init')
    assert result.returncode == 0, (result.stdout, result.stderr)
    result = run(root, 'new', '--kb', 'demo')
    assert result.returncode == 0, (result.stdout, result.stderr)
    result = run(root, 'list')
    assert result.returncode == 0 and 'demo' in result.stdout, (result.stdout, result.stderr)
    source = tmp_path / 'a.md'
    source.write_text('# Synthetic\nSample match\n', encoding='utf-8')
    published = run(root, 'insert', '--kb', 'demo', '--file', str(source))
    if published.returncode != 0:
        pytest.fail(published.stdout + published.stderr, pytrace=False)
    assert 'activated' in published.stdout
    result = run(root, 'query', '--kb', 'demo', '--text', 'Sample match')
    assert result.returncode == 0 and 'Sample match' in result.stdout, (result.stdout, result.stderr)
    assert run(root, 'list', bound=False).returncode != 0
    with hold(root):
        blocked = run(root, 'list')
        assert blocked.returncode != 0
    assert run(root, 'list').returncode == 0
    refused = run(root, 'drop', '--kb', 'demo', '--force', '--experimental-b')
    assert refused.returncode != 0


def test_cli_does_not_adopt_legacy_root(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('x')
    root = tmp_path / 'i'
    assert run(root, 'init', bound=False).returncode == 0
    refused = run(root, 'list')
    assert refused.returncode != 0 and 'cannot be adopted' in refused.stderr


def test_bound_cli_publishes_mixed_v2(tmp_path_factory):
    from agentic_rag.offline_cli import workflow
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    site = tmp / 'site'
    (site / 'nested').mkdir(parents=True)
    (site / 'index.html').write_text('<a href="nested/p.md">page</a><a href="c.md">C</a>', encoding='utf-8')
    (site / 'nested' / 'p.md').write_text('# target\n[home](../index.html)', encoding='utf-8')
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'demo').returncode == 0
    result = run(root, 'insert', '--kb', 'demo', '--source-root', str(site),
                 '--file_type', '*.html', '*.md', '--recursive')
    assert result.returncode == 0, (result.stdout, result.stderr)
    cfile = tmp / 'c.md'
    cfile.write_text('# independent C', encoding='utf-8')
    result = run(root, 'insert', '--kb', 'demo', '--file', str(cfile))
    assert result.returncode == 0, (result.stdout, result.stderr)
    with hold(root):
        w = workflow(str(root))
        head = w.pub.get_head('demo')
        manifest = w.pub.get_manifest('demo', head.active_publication_id)
        assert manifest.format == 'arp-publication-v2'
        assert {e.document.source_locator for e in manifest.entries} == {'index.html', 'nested/p.md', 'c.md'}
        assert {'resolved', 'unscoped_target'} <= {r.status for r in manifest.relations}
    result = run(root, 'query', '--kb', 'demo', '--text', 'independent C')
    assert result.returncode == 0 and 'independent C' in result.stdout, (result.stdout, result.stderr)


def test_bound_rehearsal_rolls_back_and_never_authorizes_drop(tmp_path_factory):
    import json
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry import maintenance_admission
    tmp = tmp_path_factory.mktemp('x')
    root = tmp / 'i'
    assert run(root, 'init').returncode == 0
    assert run(root, 'new', '--kb', 'demo').returncode == 0
    result = run(root, 'b3-maintenance-rehearse', '--kb', 'demo')
    assert result.returncode == 0, (result.stdout, result.stderr)
    output = json.loads(result.stdout)
    assert output['rolled_back'] is True and output['destructive_ready'] is False
    assert output['admission_preexisting'] is False
    with hold(root):
        w = workflow(str(root))
        with w.pub.registry.connection() as db:
            assert not maintenance_admission._definitions(db)
        maintenance_admission.install(w.pub)
        with maintenance_admission.operation(w.pub, 'demo', 'query'):
            output = maintenance_admission.rehearse_bound(w.pub, 'demo')
            assert output['tracked_operations'] == 1
            assert output['admission_preexisting'] is True
            assert output['destructive_ready'] is False
        with w.pub.registry.connection() as db:
            assert db.execute('SELECT count(*) FROM b3_admission_gate').fetchone()[0] == 0
            maintenance_admission.verify(db)
            db.execute("CREATE TRIGGER foreign_guard BEFORE INSERT ON b3_admission_gate BEGIN SELECT 1; END")
        with pytest.raises(Exception, match='Unknown admission extension'):
            maintenance_admission.rehearse_bound(w.pub, 'demo')
        with w.pub.registry.connection() as db:
            assert db.execute('SELECT count(*) FROM b3_admission_gate').fetchone()[0] == 0
    result = run(root, 'drop', '--kb', 'demo', '--force', '--experimental-b')
    assert result.returncode != 0
