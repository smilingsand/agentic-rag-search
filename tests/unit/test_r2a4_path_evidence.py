"""Historical nested locators retain their identity in published evidence."""
from agentic_rag.domain.contracts import Document
from agentic_rag.indexing.generation_documents import index_spec, materialize
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.query import QueryApplication
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network, index, platform, request, select
from test_r2a3_pending_publication import prepared, wf


def test_nested_names_keep_distinct_published_evidence(wf, platform, tmp_path):
    entries = []
    for name in ('hr', 'support'):
        document = Document(kb_id='c', document_id=name, source_locator=f'{name}/guide.md', source_base=f'{name}/')
        entries.append(register_c_document(platform, document=document, version_id='v1', revision_id='r1',
                                           source=f'# {name}\nunique {name}\n'.encode(), extension='md').registered)
    _, generation = index(wf.pub)
    wf.pub.prepare(kb_id='c', publication_id='baseline', generation_id=generation.generation_id,
                   expected_head=wf.pub.get_head('c'), selections=[select(item) for item in entries])
    manifest = wf.pub.get_manifest('c', 'baseline')
    with platform.registry.connection() as db:
        namespace = db.execute('SELECT namespace FROM publication_environment').fetchone()[0]
    target = wf.backend.target(manifest, namespace)
    uuid = wf.backend.io.create(target, index_spec(manifest.definition.schema_version))
    wf.backend.io.write(target, uuid, materialize(wf.pub, kb_id='c', publication_id='baseline',
                                                  generation_id=generation.generation_id))
    wf.backend.io.seal(target, uuid)
    wf.pub.validate('c', 'baseline')
    wf.pub.activate(request(manifest, 'baseline-operation'))
    pin = prepared(wf, tmp_path / 'new.md')
    wf.build(pin)
    wf.publish(pin)
    snapshot = current_snapshot(wf.pub, 'c')
    assert {(item['document_id'], item['source_locator'], item['source_base']) for item in snapshot.documents
            if item['document_id'] in ('hr', 'support')} == {
                ('hr', 'hr/guide.md', 'hr/'), ('support', 'support/guide.md', 'support/')}
    sessions = SessionService.for_offline_tests(platform.registry, platform.store, wf.backend)
    app = QueryApplication.open(sessions, kb_id='c', ttl_seconds=600)
    try:
        for entry in entries:
            name = entry.document.document_id
            result = app.read_tool.read(name)
            ref = result.evidence.document_reference
            assert ref.document_id == name and ref.source_path == f'{name}/guide.md'
            assert ref.source_sha256 == entry.version.source_sha256
            assert ref.published.publication_id == pin.target.publication_id
            assert ref.published.unit.version.document_id == name
            assert result.start_line == 1 and f'unique {name}' in result.text
    finally:
        app.close()
