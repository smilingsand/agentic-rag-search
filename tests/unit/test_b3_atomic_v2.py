"""Explicit opt-in v2 publication against synthetic backends only."""
import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.publication.manifest_v2 import PublicationManifestV2
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.pending import current_snapshot
from test_b3_candidate_links import ready
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf
from test_r2a8_production_pending import http_state
from test_r2a8_production_registry import production


def stage(prep, kb, root):
    a = root / 'index.md'
    b = root / 'target.md'
    root.mkdir()
    a.write_text('# Page\n[target](target.md) [missing](missing.md)', encoding='utf-8')
    b.write_text('# Target', encoding='utf-8')
    cs = prep.pending.register(kb, expected_head=prep.pub.get_head(kb), source_root=root, changes=[
        {'action': 'insert', 'name': p.name, 'source_sha256': digest(p.read_bytes()), 'processing_profile': 'markdown'}
        for p in (a, b)])
    prep.enable(kb, cs)
    for p in (a, b):
        pin = prep.work_item(kb, cs, p.name)
        prep.parse_item(prep.capture_source(pin, p))
    return cs, a, b


def test_offline_v2_publish_update_and_reject_incomplete_cas(wf, tmp_path, monkeypatch):
    import agentic_rag.registry.candidate_links as links
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs, a, b = stage(workflow.prep, 'c', tmp_path / 'site')
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    original = workflow.pub.get_manifest('c', pin.target.publication_id)
    assert isinstance(original, PublicationManifestV2)
    assert {r.status for r in original.relations} == {'resolved', 'missing'}
    assert workflow.pub.get_head('c').revision == 0
    default_workflow = PendingPublicationWorkflow(wf.prep)
    with pytest.raises(RegistryConflict, match='explicitly enabled'):
        default_workflow.build(pin)
    workflow.build(pin)
    from test_m2_a_publication import request
    with pytest.raises(RegistryConflict, match='require the Pending'):
        workflow.pub.activate(request(original, operation='v2-legacy-attempt'))
    assert workflow.pub.get_head('c').revision == 0
    assert workflow.publish(pin).status == 'activated'
    old = workflow.pub.get_head('c')
    baseline = current_snapshot(workflow.pub, 'c')
    row = next(r for r in baseline.documents if r['source_locator'] == 'target.md')
    from agentic_rag.query import QueryApplication
    from agentic_rag.sessions import SessionService
    sessions = SessionService.for_offline_tests(workflow.pub.registry, workflow.pub.store, workflow.backend)
    pinned = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    b.write_text('# New target', encoding='utf-8')
    update = workflow.prep.pending.register('c', expected_head=old, source_root=b.parent, changes=[{
        'action': 'update', 'name': 'target.md', 'source_sha256': digest(b.read_bytes()),
        'processing_profile': 'markdown', 'expected': {'version': {'kb_id': 'c', 'document_id': row['document_id'],
        'version_id': row['version_id']}, 'revision_id': row['revision_id']}}])
    workflow.prep.enable('c', update)
    ready(workflow.prep, update, 'target.md', b)
    pin2 = workflow.prepare('c', update, build_candidate_spec(workflow.prep, 'c', update))
    candidate = workflow.pub.get_manifest('c', pin2.target.publication_id)
    assert next(r for r in candidate.relations if r.status == 'resolved').target_source_sha256 == digest(b.read_bytes())
    workflow.build(pin2)
    real = links.candidate_relations_locked
    def incomplete(*args):
        root, rows = real(*args)
        return root, rows[:-1]
    monkeypatch.setattr(links, 'candidate_relations_locked', incomplete)
    with pytest.raises(RegistryConflict, match='relation selection changed'):
        workflow.publish(pin2)
    assert workflow.pub.get_head('c') == old
    monkeypatch.setattr(links, 'candidate_relations_locked', real)
    assert workflow.publish(pin2).status == 'activated'
    assert workflow.pub.get_manifest('c', original.publication_id) == original
    assert workflow.pub.get_head('c').revision == 2
    assert '# Target' in pinned.read_tool.read(row['document_id']).text
    pinned.close()
    active = current_snapshot(workflow.pub, 'c')
    target = next(r for r in active.documents if r['source_locator'] == 'target.md')
    deletion = workflow.prep.pending.register('c', expected_head=active.head, changes=[{
        'action': 'delete', 'name': 'target.md', 'expected': {'version': {'kb_id': 'c',
        'document_id': target['document_id'], 'version_id': target['version_id']},
        'revision_id': target['revision_id']}}])
    workflow.prep.enable('c', deletion)
    workflow.prep.parse_item(workflow.prep.work_item('c', deletion, 'target.md'))
    pin3 = workflow.prepare('c', deletion, build_candidate_spec(workflow.prep, 'c', deletion))
    deleted = workflow.pub.get_manifest('c', pin3.target.publication_id)
    assert next(r for r in deleted.relations if r.href == 'target.md').status == 'missing'
    workflow.build(pin3)
    assert workflow.publish(pin3).status == 'activated'
    assert workflow.pub.get_head('c').revision == 3
    base = workflow.pub.get_head('c')
    candidates = []
    for name in ('one.md', 'two.md'):
        path = b.parent / name
        path.write_text('# concurrent candidate', encoding='utf-8')
        cs = workflow.prep.pending.register('c', expected_head=base, source_root=b.parent, changes=[{
            'action': 'insert', 'name': name, 'source_sha256': digest(path.read_bytes()),
            'processing_profile': 'markdown'}])
        workflow.prep.enable('c', cs)
        ready(workflow.prep, cs, name, path)
        candidate_pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
        workflow.build(candidate_pin)
        candidates.append(candidate_pin)
    assert workflow.publish(candidates[0]).status == 'activated'
    winning_head = workflow.pub.get_head('c')
    assert workflow.publish(candidates[1]).status == 'conflict'
    assert workflow.pub.get_head('c') == winning_head


def test_production_mock_v2_publication(production, http_state):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        cs, _, _ = stage(prep, 'demo', parent / 'site')
        pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
        manifest = pub.get_manifest('demo', pin.target.publication_id)
        assert isinstance(manifest, PublicationManifestV2)
        assert {r.status for r in manifest.relations} == {'resolved', 'missing'}
        backend.transport = None
        with pytest.raises(RegistryConflict, match='requires HTTP MockTransport'):
            workflow.build(pin)
        assert pub.get_head('demo').revision == 0
        backend.transport = transport
        workflow.build(pin)
        assert pub.get_head('demo').revision == 0
        assert workflow.publish(pin).status == 'activated'
        assert pub.get_head('demo').active_publication_id == manifest.publication_id
    finally:
        backend.close()


def test_production_mock_partial_index_keeps_head(production, http_state):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        cs, _, _ = stage(prep, 'demo', parent / 'site')
        pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
        before = pub.get_head('demo')
        state['partial'] = True
        with pytest.raises((ValueError, RuntimeError)):
            workflow.build(pin)
        assert pub.get_head('demo') == before
    finally:
        backend.close()


def test_unwired_guard_distinguishes_unbound_c_and_bound_kb(production):
    from agentic_rag.publication.rooted_publication_guard import require_relation_safe_pending
    from agentic_rag.registry.publications import PublicationRepositories
    parent, _, pub, prep = production
    plain = b'# independent'
    cs = prep.pending.register('demo', expected_head=pub.get_head('demo'), changes=[{
        'action': 'insert', 'name': 'c.md', 'source_sha256': digest(plain), 'processing_profile': 'markdown'}])
    with pub.registry.connection() as db:
        repo = PublicationRepositories(db)
        header = db.execute('SELECT * FROM change_sets WHERE change_set_id=?', (cs,)).fetchone()
        require_relation_safe_pending(pub, repo, header)
    root = parent / 'site'
    root.mkdir()
    other = prep.pending.register('demo', expected_head=pub.get_head('demo'), source_root=root, changes=[{
        'action': 'insert', 'name': 'b.md', 'source_sha256': digest(b'# b'), 'processing_profile': 'markdown'}])
    with pub.registry.connection() as db:
        repo = PublicationRepositories(db)
        for identifier in (cs, other):
            header = db.execute('SELECT * FROM change_sets WHERE change_set_id=?', (identifier,)).fetchone()
            with pytest.raises(RegistryConflict, match='temporarily unavailable'):
                require_relation_safe_pending(pub, repo, header)


def test_v2_root_ownership_and_cross_kb_fail_closed(wf, tmp_path, capsys):
    from tests.support.legacy_kb_admin import main
    flat = tmp_path / 'flat.md'
    secret = tmp_path / 'secret.md'
    flat.write_text('# C file', encoding='utf-8')
    secret.write_text('# other KB', encoding='utf-8')
    assert main(['insert', '--kb', 'c', '--file', str(flat)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    assert main(['insert', '--kb', 'other', '--file', str(secret)], pending_workflow_factory=lambda _: wf) == 0
    capsys.readouterr()
    root = tmp_path / 'site'
    root.mkdir()
    source = root / 'index.md'
    source.write_text('[flat](flat.md) [other](secret.md)', encoding='utf-8')
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    cs = workflow.prep.pending.register('c', expected_head=workflow.pub.get_head('c'), source_root=root, changes=[{
        'action': 'insert', 'name': source.name, 'source_sha256': digest(source.read_bytes()),
        'processing_profile': 'markdown'}])
    workflow.prep.enable('c', cs)
    ready(workflow.prep, cs, source.name, source)
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    manifest = workflow.pub.get_manifest('c', pin.target.publication_id)
    links = {row.href: row for row in manifest.relations}
    assert links['flat.md'].status == 'unscoped_target'
    assert links['secret.md'].status == 'missing'
    assert all(row.target_document_id is None for row in links.values())
    workflow.build(pin)
    assert workflow.publish(pin).status == 'activated'


def test_root_bound_after_v1_freeze_blocks_experimental_build(wf, tmp_path):
    workflow = PendingPublicationWorkflow(wf.prep, experimental_relations=True)
    flat = tmp_path / 'flat.md'
    flat.write_text('# C', encoding='utf-8')
    cs = workflow.prep.pending.register('c', expected_head=workflow.pub.get_head('c'), changes=[{
        'action': 'insert', 'name': flat.name, 'source_sha256': digest(flat.read_bytes()),
        'processing_profile': 'markdown'}])
    workflow.prep.enable('c', cs)
    ready(workflow.prep, cs, flat.name, flat)
    pin = workflow.prepare('c', cs, build_candidate_spec(workflow.prep, 'c', cs))
    assert workflow.pub.get_manifest('c', pin.target.publication_id).format == 'arp-publication-v1'
    root = tmp_path / 'site'
    root.mkdir()
    workflow.prep.pending.register('c', expected_head=workflow.pub.get_head('c'), source_root=root, changes=[{
        'action': 'insert', 'name': 'site.md', 'source_sha256': digest(b'# site'),
        'processing_profile': 'markdown'}])
    with pytest.raises(RegistryConflict, match='relation selection changed'):
        workflow.build(pin)
    assert workflow.pub.get_head('c').revision == 0
    assert not workflow.backend.io.indices


def test_production_mock_partial_update_preserves_existing_head(production, http_state):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
                                       cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        cs, _, target = stage(prep, 'demo', parent / 'site')
        pin = workflow.prepare('demo', cs, build_candidate_spec(prep, 'demo', cs))
        workflow.build(pin)
        assert workflow.publish(pin).status == 'activated'
        before = pub.get_head('demo')
        old = pub.get_manifest('demo', before.active_publication_id)
        row = next(r for r in current_snapshot(pub, 'demo').documents if r['source_locator'] == 'target.md')
        target.write_text('# failed update', encoding='utf-8')
        update = prep.pending.register('demo', expected_head=before, source_root=target.parent, changes=[{
            'action':'update', 'name':target.name, 'source_sha256':digest(target.read_bytes()),
            'processing_profile':'markdown', 'expected':{'version':{'kb_id':'demo','document_id':row['document_id'],
            'version_id':row['version_id']}, 'revision_id':row['revision_id']}}])
        prep.enable('demo', update)
        ticket = prep.work_item('demo', update, target.name)
        prep.parse_item(prep.capture_source(ticket, target))
        pin2 = workflow.prepare('demo', update, build_candidate_spec(prep, 'demo', update))
        state['partial'] = True
        with pytest.raises((ValueError, RuntimeError)):
            workflow.build(pin2)
        assert pub.get_head('demo') == before
        assert pub.get_manifest('demo', before.active_publication_id) == old
    finally:
        backend.close()
