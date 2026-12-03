"""Equal source SHA retains separate document identities in compact."""
from agentic_rag.domain.contracts import Document, IndexGeneration
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.kb_compact import compact
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow
from test_kb_delete import system


def test_shared_source_sha_preserves_both_names(system):
    s=system
    for doc in ('u','v'):
        register_c_document(s.persistence,document=Document(kb_id='c',document_id=doc,source_locator=doc+'.md'),
            version_id='v1',revision_id='r1',source=b'# Shared synthetic source',extension='md')
    service=PublicationService(s.registry,s.store)
    definition=s.manifest.definition
    generation=IndexGeneration(kb_id='c',generation_id='g2',index_definition_id=definition.index_definition_id,
        schema_version='1',generation_number=2,physical_index_name=physical_index_name(definition,2))
    prepare_full_kb_candidate(service,definition=definition,generation=generation,publication_id='p2',expected_head=service.get_head('c'))
    workflow=ProductionWorkflow(service)
    token=workflow.create(kb_id='c',publication_id='p2',action='insert',cluster_uuid='test-cluster')
    workflow.build_index(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
    workflow.publish(kb_id='c',workflow_id=token,url='http://127.0.0.1:9210')
    before=service.get_head('c')
    result=compact(s.persistence,source_kb='c',target_kb='h',announce=lambda token:None)
    fresh=PublicationService(s.registry,s.store)
    row=ProductionWorkflow(fresh).get_parsed(kb_id='h',workflow_id=result['workflow_id'])
    manifest=fresh.get_manifest('h',row['publication_id'])
    pair=[e for e in manifest.entries if e.document.source_locator in ('u.md','v.md')]
    assert len(manifest.entries)==5 and len(pair)==2
    assert pair[0].document.document_id!=pair[1].document.document_id
    assert pair[0].version.source_asset==pair[1].version.source_asset
    assert pair[0].version.source_asset.kb_id=='h'
    assert all(e.version.previous_version_id is None for e in pair)
    assert fresh.get_head('c')==before
