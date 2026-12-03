"""B3 candidate-only preview against isolated Pending and Fake Index."""
import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.publication.manifest import digest
from agentic_rag.registry.candidate_links import preview_candidate
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.registry.pending import current_snapshot
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf
from test_r2a8_production_registry import production


def ready(prep, cs, name, path):
    pin = prep.work_item('c', cs, name)
    prep.parse_item(prep.capture_source(pin, path))


def test_candidate_uses_unpublished_versions_and_complete_baseline(wf, platform, tmp_path):
    root = tmp_path / 'site'
    (root / 'dir').mkdir(parents=True)
    a = root / 'index.md'
    b = root / 'dir' / 'b.md'
    a.write_text('# Home\n[target](dir/b.md)\n[missing](missing.md)\n[unsafe](../escape)\n[external](https://example.invalid)', encoding='utf-8')
    b.write_text('# Before', encoding='utf-8')
    prep = wf.prep
    cs = prep.pending.register('c', expected_head=wf.pub.get_head('c'), source_root=root, changes=[
        {'action': 'insert', 'name': name, 'source_sha256': digest(path.read_bytes()), 'processing_profile': 'markdown'}
        for name, path in [('index.md', a), ('dir/b.md', b)]])
    prep.enable('c', cs)
    ready(prep, cs, 'index.md', a)
    ready(prep, cs, 'dir/b.md', b)
    preview = preview_candidate(prep, 'c', cs)
    assert wf.pub.get_head('c').revision == 0
    links = {row['href']: row for row in preview['links']}
    assert [links[k]['status'] for k in ('dir/b.md', 'missing.md', '../escape', 'https://example.invalid')] == ['resolved', 'missing', 'unsafe', 'external']
    target_id, old_version = links['dir/b.md']['target_document_id'], links['dir/b.md']['target_version_id']
    assert preview_candidate(prep, 'c', cs) == preview
    with platform.registry.connection() as db:
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='b2_link_snapshots'").fetchone()
    pin = wf.prepare('c', cs, build_candidate_spec(prep, 'c', cs))
    wf.build(pin)
    assert wf.publish(pin).status == 'activated'
    baseline = current_snapshot(wf.pub, 'c')
    old = next(row for row in baseline.documents if row['source_locator'] == 'dir/b.md')
    b.write_text('# After', encoding='utf-8')
    update = prep.pending.register('c', expected_head=baseline.head, source_root=root, changes=[{
        'action': 'update', 'name': 'dir/b.md', 'source_sha256': digest(b.read_bytes()),
        'processing_profile': 'markdown', 'expected': {'version': {'kb_id': 'c', 'document_id': target_id,
        'version_id': old['version_id']}, 'revision_id': old['revision_id']}}])
    prep.enable('c', update)
    ready(prep, update, 'dir/b.md', b)
    updated = preview_candidate(prep, 'c', update)
    candidate_link = next(row for row in updated['links'] if row['href'] == 'dir/b.md')
    assert candidate_link['target_document_id'] == target_id
    assert candidate_link['target_version_id'] != old_version
    assert candidate_link['target_source_sha256'] == digest(b.read_bytes())
    assert wf.pub.get_head('c') == baseline.head
    pin2 = wf.prepare('c', update, build_candidate_spec(prep, 'c', update))
    wf.build(pin2)
    assert wf.publish(pin2).status == 'activated'
    baseline2 = current_snapshot(wf.pub, 'c')
    selected = next(row for row in baseline2.documents if row['source_locator'] == 'dir/b.md')
    deletion = prep.pending.register('c', expected_head=baseline2.head, nested_delete=True, changes=[{
        'action': 'delete', 'name': 'dir/b.md', 'expected': {'version': {'kb_id': 'c',
        'document_id': selected['document_id'], 'version_id': selected['version_id']},
        'revision_id': selected['revision_id']}}])
    prep.enable('c', deletion)
    prep.parse_item(prep.work_item('c', deletion, 'dir/b.md'))
    removed = preview_candidate(prep, 'c', deletion)
    missing = next(row for row in removed['links'] if row['href'] == 'dir/b.md')
    assert missing['status'] == 'missing' and missing['target_document_id'] is None
    assert wf.pub.get_head('c') == baseline2.head


def test_preview_rejects_unready_and_production(wf, production, tmp_path):
    source = tmp_path / 'x.md'
    source.write_text('[x](other.md)', encoding='utf-8')
    cs = wf.prep.pending.register('c', expected_head=wf.pub.get_head('c'), changes=[{
        'action': 'insert', 'name': 'x.md', 'source_sha256': digest(source.read_bytes()),
        'processing_profile': 'markdown'}])
    wf.prep.enable('c', cs)
    with pytest.raises(RegistryConflict, match='ready'):
        preview_candidate(wf.prep, 'c', cs)
    with pytest.raises(RegistrySchemaError, match='offline-test'):
        preview_candidate(production[3], 'demo', 'unused')


def test_candidate_never_resolves_other_kb_or_unscoped_target(wf, tmp_path, capsys):
    from tests.support.legacy_kb_admin import main
    flat = tmp_path / 'flat.md'
    flat.write_text('# file source', encoding='utf-8')
    secret = tmp_path / 'secret.md'
    secret.write_text('# other KB', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--file', str(flat)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    assert main(['insert', '--kb', 'other', '--file', str(secret)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    root = tmp_path / 'site'
    root.mkdir()
    source = root / 'index.md'
    source.write_text('[file](flat.md) [other](secret.md)', encoding='utf-8')
    prep = wf.prep
    before = wf.pub.get_head('c')
    cs = prep.pending.register('c', expected_head=before, source_root=root, changes=[{
        'action': 'insert', 'name': 'index.md', 'source_sha256': digest(source.read_bytes()),
        'processing_profile': 'markdown'}])
    prep.enable('c', cs)
    ready(prep, cs, 'index.md', source)
    links = {row['href']: row for row in preview_candidate(prep, 'c', cs)['links']}
    assert links['flat.md']['status'] == 'unscoped_target'
    assert links['secret.md']['status'] == 'missing'
    assert all(link['target_document_id'] is None for link in links.values())
    assert wf.pub.get_head('c') == before
