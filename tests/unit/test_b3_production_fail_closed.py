"""Production B relation guard: never silently activate an unverified v1."""
import json

import pytest

from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry import RegistryConflict
from test_default_production_cli import default_cli
from test_m2_a_publication import forbid_network
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state, prepare


def test_default_existing_v1_rejects_new_root_before_registration(default_cli):
    parent, root, state_path, run = default_cli
    assert run('new', '--kb', 'demo')['status'] == 'created'
    cfile = parent / 'legacy.md'
    cfile.write_text('# existing C', encoding='utf-8')
    assert run('insert', '--kb', 'demo', '--file', str(cfile))['status'] == 'activated'
    site = parent / 'site'
    (site / 'pages').mkdir(parents=True)
    (site / 'documents').mkdir()
    (site / 'pages' / 'index.html').write_text('<a href="../documents/p.pdf">pdf</a>', encoding='utf-8')
    (site / 'documents' / 'p.pdf').write_bytes(b'synthetic PDF')
    before = json.loads(state_path.read_text(encoding='utf-8'))
    error = run('insert', '--kb', 'demo', '--source-root', str(site), '--file-type', '*.html', '*.pdf', '--recursive', expected=2)
    assert 'Only a fresh KB' in error
    assert json.loads(state_path.read_text(encoding='utf-8')) == before
    import sqlite3
    with sqlite3.connect(root / 'registry.sqlite3') as db:
        assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='demo'").fetchone()[0] == 1
        assert db.execute("SELECT active_publication_id FROM kb_heads WHERE kb_id='demo'").fetchone()[0] is not None


def test_locked_cas_refuses_root_bound_after_v1_candidate(production, http_state, monkeypatch):
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200',
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep)
        pin = prepare(workflow, parent, 'c.md', b'# C candidate')
        workflow.build(pin)
        old = pub.get_head('demo')
        site = parent / 'site'
        site.mkdir()
        data = b'<a href="p.pdf">pdf</a>'
        (site / 'index.html').write_bytes(data)
        from contextlib import contextmanager
        original_write = workflow._write
        entered = []
        @contextmanager
        def raced_write(kb_id, change_set_id):
            # Publication's read/audit already passed; bind the root just before
            # the writer transaction to test the guard at the locked boundary.
            prep.pending.register('demo', expected_head=old, source_root=site, changes=[
                {'action':'insert', 'name':'index.html', 'source_sha256':digest(data), 'processing_profile':'html-text'}])
            entered.append(True)
            with original_write(kb_id, change_set_id) as repo:
                yield repo
        monkeypatch.setattr(workflow, '_write', raced_write)
        with pytest.raises(RegistryConflict, match='B3 relation publication is not verified'):
            workflow.publish(pin)
        assert entered and pub.get_head('demo') == old
        with pub.registry.connection() as db:
            assert db.execute("SELECT stage FROM pending_publications WHERE kb_id='demo' AND change_set_id=?", (pin.change_set_id,)).fetchone()[0] == 'ready'
    finally:
        backend.close()


def test_existing_v1_root_kb_is_not_silently_upgraded(production, http_state):
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200',
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep)
        pin = prepare(workflow, parent, 'legacy.md', b'# v1 current')
        workflow.build(pin)
        assert workflow.publish(pin).status == 'activated'
        old = pub.get_head('demo')
        assert pub.get_manifest('demo', old.active_publication_id).format == 'arp-publication-v1'
        site = parent / 'site'
        site.mkdir()
        data = b'<p>site</p>'
        page = site / 'index.html'
        page.write_bytes(data)
        prep.pending.register('demo', expected_head=old, source_root=site, changes=[
            {'action':'insert', 'name':'index.html', 'source_sha256':digest(data), 'processing_profile':'html-text'}])
        with pub.registry.connection() as db:
            before = db.execute("SELECT count(*) FROM change_sets WHERE kb_id='demo'").fetchone()[0]
        from agentic_rag.publication.rooted_publication_guard import choose_production_relations
        with pytest.raises(RegistryConflict, match='Legacy v1 root'):
            choose_production_relations(pub, 'demo', site)
        with pytest.raises(RegistryConflict, match='B3 relation publication is not verified'):
            execute_batch(workflow, kb_id='demo', action='insert', selection=[DirectoryInput(page, 'index.html')], source_root=site)
        assert pub.get_head('demo') == old
        with pub.registry.connection() as db:
            assert db.execute("SELECT count(*) FROM change_sets WHERE kb_id='demo'").fetchone()[0] == before
        from agentic_rag.kb_lifecycle import create_kb
        create_kb(pub.registry, pub.store, kb_id='other', namespace=marker['namespace'])
        other = parent / 'other.md'
        other.write_bytes(b'# other C document')
        result = execute_batch(workflow, kb_id='other', action='insert', selection=[other])
        assert result['status'] == 'activated'
        assert pub.get_manifest('other', pub.get_head('other').active_publication_id).format == 'arp-publication-v1'
    finally:
        backend.close()


def test_mock_v2_html_pdf_relations_update_and_delete(production, http_state, monkeypatch):
    from agentic_rag.ingestion.parsers import DoclingParser, ParseResult
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.publication.manifest import canonical
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200',
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    def pdf_parser(self, source):
        options = self.profile_options(source.extension)
        content = b'# synthetic PDF text'
        return ParseResult(content, source.sha256, digest(content), 'docling', '2.148.0',
                           digest(canonical(options)), effective_options=tuple(sorted(options.items())))
    monkeypatch.setattr(DoclingParser, 'parse', pdf_parser)
    site = parent / 'site'
    (site / 'pages').mkdir(parents=True)
    (site / 'documents').mkdir()
    html = site / 'pages' / 'index.html'
    pdf = site / 'documents' / 'p.pdf'
    html.write_text('<a href="../documents/p.pdf">pdf</a>', encoding='utf-8')
    pdf.write_bytes(b'synthetic old pdf')
    try:
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        selected = [DirectoryInput(html, 'pages/index.html'), DirectoryInput(pdf, 'documents/p.pdf')]
        result = execute_batch(workflow, kb_id='demo', action='insert', selection=selected, source_root=site)
        assert result['status'] == 'activated', result
        first = pub.get_manifest('demo', pub.get_head('demo').active_publication_id)
        assert first.format == 'arp-publication-v2'
        relation = next(r for r in first.relations if r.target_locator == 'documents/p.pdf')
        assert relation.status == 'resolved'
        old_target = relation.target_version_id
        pdf.write_bytes(b'synthetic new pdf')
        result = execute_batch(workflow, kb_id='demo', action='update', selection=selected, source_root=site)
        assert result['status'] == 'activated', result
        second = pub.get_manifest('demo', pub.get_head('demo').active_publication_id)
        updated = next(r for r in second.relations if r.target_locator == 'documents/p.pdf')
        assert updated.status == 'resolved' and updated.target_version_id != old_target
        result = execute_batch(workflow, kb_id='demo', action='delete', selection=['documents/p.pdf'])
        assert result['status'] == 'activated', result
        final = pub.get_manifest('demo', pub.get_head('demo').active_publication_id)
        assert next(r for r in final.relations if r.target_locator == 'documents/p.pdf').status == 'missing'
    finally:
        backend.close()


def test_direct_pending_prepare_cannot_bypass_root_guard(production, http_state):
    from agentic_rag.indexing.pending_candidate import build_candidate_spec
    parent, marker, pub, prep = production
    state, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200',
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep)
        site = parent / 'site'
        site.mkdir()
        page = site / 'index.html'
        data = b'<p>rooted</p>'
        page.write_bytes(data)
        head = pub.get_head('demo')
        change_set = prep.pending.register('demo', expected_head=head, source_root=site, changes=[
            {'action':'insert', 'name':'index.html', 'source_sha256':digest(data), 'processing_profile':'html-text'}])
        prep.enable('demo', change_set)
        ticket = prep.work_item('demo', change_set, 'index.html')
        prep.parse_item(prep.capture_source(ticket, page))
        spec = build_candidate_spec(prep, 'demo', change_set)
        with pytest.raises(RegistryConflict, match='B3 relation publication is not verified'):
            workflow.prepare('demo', change_set, spec)
        assert pub.get_head('demo') == head and not state['indices']
        with pub.registry.connection() as db:
            assert db.execute("SELECT count(*) FROM pending_publications WHERE kb_id='demo'").fetchone()[0] == 0
    finally:
        backend.close()


def test_legacy_activation_rechecks_root_in_cas_transaction(production, http_state, monkeypatch):
    from agentic_rag.domain.contracts import ActivationRequest
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200',
        namespace=marker['namespace'], cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    try:
        workflow = PendingPublicationWorkflow(prep)
        pin = prepare(workflow, parent, 'c.md', b'# C candidate')
        workflow.build(pin)
        head = pub.get_head('demo')
        from agentic_rag.publication.index_validation import ProductionIndexEvidence
        with pub.registry.connection() as db:
            row = db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                             ('demo', pin.target.publication_id)).fetchone()
        proof = ProductionIndexEvidence.model_validate_json(row['evidence_json'])
        # Candidate was built and sealed by the production Mock backend above;
        # inject its exact proof to exercise the legacy activation boundary.
        monkeypatch.setattr(pub, '_proof', lambda manifest, namespace: proof)
        site = parent / 'site'
        site.mkdir()
        data = b'<p>rooted</p>'
        (site / 'index.html').write_bytes(data)
        def bind_at_boundary(stage):
            if stage == 'before_transaction':
                prep.pending.register('demo', expected_head=head, source_root=site, changes=[
                    {'action':'insert', 'name':'index.html', 'source_sha256':digest(data), 'processing_profile':'html-text'}])
        request = ActivationRequest(kb_id='demo', candidate_publication_id=pin.target.publication_id,
            operation_id='legacy-op', expected_revision=head.revision, expected_publication_id=head.active_publication_id)
        with pytest.raises(RegistryConflict, match='B3 relation publication is not verified'):
            pub.activate(request, require_full_kb=True, _fault=bind_at_boundary)
        assert pub.get_head('demo') == head
    finally:
        backend.close()


def test_production_v2_rejects_missing_version_proof_before_freeze(production, http_state, monkeypatch):
    from agentic_rag.indexing.pending_candidate import build_candidate_spec
    from agentic_rag.registry import version_roots
    parent, marker, pub, prep = production
    _, transport = http_state
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True, _transport=transport)
    site = parent / 'site'
    site.mkdir()
    page = site / 'index.html'
    data = b'<p>synthetic</p>'
    page.write_bytes(data)
    try:
        workflow = PendingPublicationWorkflow(prep, production_relations=True)
        head = pub.get_head('demo')
        cs = prep.pending.register('demo', expected_head=head, source_root=site, changes=[
            {'action':'insert', 'name':'index.html', 'source_sha256':digest(data), 'processing_profile':'html-text'}])
        prep.enable('demo', cs)
        pin = prep.work_item('demo', cs, 'index.html')
        prep.parse_item(prep.capture_source(pin, page))
        spec = build_candidate_spec(prep, 'demo', cs)
        original = version_roots.lookup
        monkeypatch.setattr(version_roots, 'lookup',
            lambda db, ref, *, verified=False: None if verified else original(db, ref, verified=verified))
        with pytest.raises(RegistryConflict, match='version root ownership is unproven'):
            workflow.prepare('demo', cs, spec)
        assert pub.get_head('demo') == head
    finally:
        backend.close()


def test_production_relations_require_bound_backend_scope_without_network(production, monkeypatch):
    parent, marker, pub, prep = production
    backend = ProductionPendingBackend(prep, url='http://127.0.0.1:9200', namespace=marker['namespace'],
        cluster_uuid=marker['cluster_uuid'], enabled=True)
    try:
        with pytest.raises(RegistryConflict, match='requires HTTP MockTransport'):
            PendingPublicationWorkflow(prep, experimental_relations=True)
        workflow = PendingPublicationWorkflow(prep, production_relations=True)
        workflow._check_experiment_scope()
        monkeypatch.setattr(backend, 'cluster_uuid', 'wrong-cluster')
        with pytest.raises(Exception, match='marker differs'):
            workflow._check_experiment_scope()
    finally:
        backend.close()


def test_fresh_root_rejects_existing_headless_changeset(production):
    from agentic_rag.publication.rooted_publication_guard import choose_production_relations
    parent, marker, pub, prep = production
    head = pub.get_head('demo')
    prep.pending.register('demo', expected_head=head, changes=[
        {'action':'insert', 'name':'pending.md', 'source_sha256':digest(b'# pending'), 'processing_profile':'markdown'}])
    site = parent / 'site'
    site.mkdir()
    with pytest.raises(RegistryConflict, match='Only a fresh KB'):
        choose_production_relations(pub, 'demo', site)
    assert pub.get_head('demo') == head
