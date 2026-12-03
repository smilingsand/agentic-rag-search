"""Compact capture must use the pinned source asset, not input paths."""
import pytest
from agentic_rag.offline_rooted_compact import compact_rooted_b
from agentic_rag.publication.manifest import digest
from agentic_rag.registry import RegistryConflict
from test_b3b2_compact_rooted import b_workflow
from test_m2_a_publication import forbid_network


def test_compact_captures_published_assets_without_opening_input(b_workflow, monkeypatch):
    import agentic_rag.ingestion.pending_c as pending
    workflow, root, originals = b_workflow
    head = workflow.pub.get_head('c')
    (root / 'nested/page.md').write_bytes(b'changed input after publication')
    def reject_path(_):
        raise AssertionError('Compact must not recapture a filesystem source')
    monkeypatch.setattr(pending, 'capture', reject_path)
    result = compact_rooted_b(workflow, 'c', 'copy')
    assert result['status'] == 'activated', result
    manifest = workflow.pub.get_manifest('copy', workflow.pub.get_head('copy').active_publication_id)
    assert {e.document.source_locator: e.version.source_sha256 for e in manifest.entries} == {
        name: digest(data) for name, data in originals.items()}
    assert workflow.pub.get_head('c') == head


def test_compact_capture_rejects_ordinary_pending(b_workflow, tmp_path):
    workflow, _, _ = b_workflow
    path = tmp_path / 'new.md'
    path.write_bytes(b'# ordinary')
    cs = workflow.prep.pending.register('c', expected_head=workflow.pub.get_head('c'), changes=[{
        'action': 'insert', 'name': 'new.md', 'source_sha256': digest(path.read_bytes()),
        'processing_profile': 'markdown'}])
    workflow.prep.enable('c', cs)
    pin = workflow.prep.work_item('c', cs, 'new.md')
    with pytest.raises(RegistryConflict, match='pinned Compact request'):
        workflow.prep.capture_compact_source(pin)