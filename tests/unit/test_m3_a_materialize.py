import pytest
from agentic_rag.assets import AssetStore, AssetIntegrityError
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.generation_documents import IndexMaterializationError, materialize, compare_documents, index_spec
from agentic_rag.publication import PublicationService, Selection, physical_index_name
from agentic_rag.registry import Registry, RegistryNotFound


@pytest.fixture
def candidate(tmp_path_factory):
    root = tmp_path_factory.mktemp('p')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root / 'a')
    for asset_id, kind in [('c-asset-' + '0' * 64, 'markdown'), ('manifest-' + '0' * 64, 'publication_manifest')]:
        ref = store._derived_ref('c', asset_id, kind, '0' * 64)
        longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
        if longest >= 260:
            pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    registry.initialize()
    pipeline = DocumentPersistence(registry, store)
    kb = KnowledgeBase(kb_id='c', name='Synthetic', status='active', config_revision='1')
    item = register_c_document(pipeline, document=Document(kb_id='c', document_id='d', source_locator='d.md'),
        version_id='v', revision_id='r', source=b'# Synthetic\n\nHello world\n', extension='md', create_kb=kb).registered
    service = PublicationService.for_offline_tests(registry, store, object())
    definition = IndexDefinition(kb_id='c', index_definition_id='bm25', backend='opensearch', strategy='bm25', schema_version='s1')
    generation = IndexGeneration(kb_id='c', generation_id='g1', index_definition_id='bm25', schema_version='s1',
        generation_number=1, physical_index_name=physical_index_name(definition, 1))
    service.register_index(definition, generation)
    selection = Selection(version=item.version.ref, revision_id='r', units=tuple(u.ref for u in item.units),
                          derived_assets=tuple(a.ref for a in item.derived_assets))
    service.prepare(kb_id='c', publication_id='p1', generation_id='g1', expected_head=service.get_head('c'), selections=(selection,))
    return service, item


def test_manifest_materialization_and_scope(candidate):
    service, item = candidate
    docs = materialize(service, kb_id='c', publication_id='p1', generation_id='g1')
    assert len(docs) == 1
    row = next(iter(docs.values()))
    assert row['text'] == '# Synthetic\n\nHello world\n'
    assert row['asset_sha256'] == item.units[0].ref.content_asset.sha256
    assert (row['kb_id'], row['generation_id'], row['unit_id']) == ('c', 'g1', item.units[0].ref.unit_id)
    with pytest.raises(IndexMaterializationError):
        materialize(service, kb_id='c', publication_id='p1', generation_id='other')
    with pytest.raises(RegistryNotFound):
        materialize(service, kb_id='other', publication_id='p1', generation_id='g1')
    with pytest.raises(IndexMaterializationError):
        materialize(object(), kb_id='c', publication_id='p1', generation_id='g1')


def test_source_corruption_rejected(candidate):
    service, item = candidate
    path = service.store.root.joinpath(*item.version.source_asset.storage_ref.split('/'))
    path.write_bytes(b'corrupt synthetic source')
    with pytest.raises(AssetIntegrityError):
        materialize(service, kb_id='c', publication_id='p1', generation_id='g1')


def test_exact_comparison_rejects_missing_extra_and_changed_content():
    expected = {'u-1': {'text': 'one', 'asset_sha256': 'abc'}}
    compare_documents(expected, {'u-1': {'text': 'one', 'asset_sha256': 'abc'}})
    for observed in ({}, {**expected, 'u-2': {}}, {'u-1': {'text': 'two', 'asset_sha256': 'abc'}}):
        with pytest.raises(IndexMaterializationError):
            compare_documents(expected, observed)


def test_spec_is_strict_and_bm25():
    spec = index_spec('s1')
    assert spec['mappings']['dynamic'] == 'strict'
    assert spec['mappings']['properties']['text']['similarity'] == 'BM25'


def test_derived_corruption_rejected(candidate):
    service, item = candidate
    ref = item.units[0].ref.content_asset
    path = service.store.root.joinpath(*ref.storage_ref.split('/'))
    path.write_bytes(b'corrupt synthetic derived')
    with pytest.raises(AssetIntegrityError):
        materialize(service, kb_id='c', publication_id='p1', generation_id='g1')
