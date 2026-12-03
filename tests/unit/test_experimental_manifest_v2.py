"""Experimental v2 value contract; no publication or external services."""
import json

import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.publication.manifest_v2 import PublicationManifestV2
from agentic_rag.publication.manifest import InvalidManifest, PublicationManifest, canonical, digest
from agentic_rag.registry.candidate_links import preview_candidate
from test_b3_candidate_links import ready
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


@pytest.fixture
def manifests(wf, tmp_path):
    root = tmp_path / 'site'
    (root / 'sub').mkdir(parents=True)
    source = root / 'index.md'
    target = root / 'sub' / 'target.md'
    source.write_text('[target](sub/target.md?q=1#p) [broken](missing.md) [unsafe](../bad) [external](https://example.invalid)', encoding='utf-8')
    target.write_text('# Target', encoding='utf-8')
    prep = wf.prep
    cs = prep.pending.register('c', expected_head=wf.pub.get_head('c'), source_root=root, changes=[
        {'action': 'insert', 'name': name, 'source_sha256': digest(path.read_bytes()), 'processing_profile': 'markdown'}
        for name, path in [('index.md', source), ('sub/target.md', target)]])
    prep.enable('c', cs)
    ready(prep, cs, 'index.md', source)
    ready(prep, cs, 'sub/target.md', target)
    preview = preview_candidate(prep, 'c', cs)
    pin = wf.prepare('c', cs, build_candidate_spec(prep, 'c', cs))
    original = wf.pub.get_manifest('c', pin.target.publication_id)
    data = original.model_dump(mode='json')
    data.update(format='arp-publication-v2', source_root_id=preview['root_id'], relations=preview['links'])
    return original, data


def test_v1_bytes_unchanged_and_v2_value_roundtrip(manifests):
    old, data = manifests
    raw = old.to_bytes()
    assert PublicationManifest.from_bytes(raw).to_bytes() == raw
    assert old.sha256 == digest(raw)
    assert json.loads(raw)['format'] == 'arp-publication-v1'
    assert 'relations' not in json.loads(raw)
    value = PublicationManifestV2.from_bytes(canonical(data))
    assert value.to_bytes() == canonical(data)
    assert {row.status for row in value.relations} == {'resolved', 'missing', 'unsafe', 'external'}
    with pytest.raises(ValueError):
        PublicationManifest.from_bytes(value.to_bytes())


@pytest.mark.parametrize('field,value', [
    ('source_document_id', 'other-document'), ('source_version_id', 'wrong-version'),
    ('source_sha256', '0' * 64), ('target_document_id', 'other-kb-document'),
    ('target_version_id', 'wrong-version'), ('target_source_sha256', '0' * 64),
    ('status', 'missing'), ('target_locator', 'different.md'), ('ordinal', 9),
])
def test_v2_rejects_relation_graph_tampering(manifests, field, value):
    _, data = manifests
    relation = next(row for row in data['relations'] if row['status'] == 'resolved')
    relation[field] = value
    with pytest.raises(InvalidManifest):
        PublicationManifestV2.from_bytes(canonical(data))
