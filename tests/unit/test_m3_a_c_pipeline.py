from io import BytesIO
from zipfile import ZipFile
import pytest
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document, ParsedDocument
from agentic_rag.ingestion.c_text import TextExtractionError
from agentic_rag.registry import Registry, RegistryConflict


def make_docx():
    data = BytesIO()
    with ZipFile(data, 'w') as z:
        z.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Title</w:t></w:r></w:p><w:p><w:r><w:t>Paragraph</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>Cell</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
    return data.getvalue()


@pytest.fixture
def platform(tmp_path_factory):
    root = tmp_path_factory.mktemp('p')
    registry = Registry(root / 'registry.sqlite3')
    store = AssetStore(root / 'a')
    ref = store._derived_ref('kb1', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    registry.initialize()
    return DocumentPersistence(registry, store)


def args(kb='kb1', doc='doc1', source=None):
    return dict(document=Document(kb_id=kb, document_id=doc, source_locator=doc + '.docx'),
                version_id='v1', revision_id='r1', source=source or make_docx(), extension='docx',
                create_kb=KnowledgeBase(kb_id=kb, name='Synthetic', status='active', config_revision='1'))


def test_registration_is_scoped_and_retryable(platform, monkeypatch):
    a = args()
    first = register_c_document(platform, **a)
    assert register_c_document(platform, **a).outcome == 'recovered'
    unit = first.registered.units[0]
    assert unit.ref.version == first.registered.version.ref
    assert unit.ref.content_revision_id == 'r1'
    assert platform.read_registered_derived(unit.ref.version, unit.ref.content_asset.asset_id) == b'Title\n\nParagraph\n\nCell\n'
    with pytest.raises(RegistryConflict):
        register_c_document(platform, **{**a, 'source': b'changed', 'extension': 'md'})
    import agentic_rag.ingestion.c_pipeline as pipeline
    monkeypatch.setattr(pipeline, 'parse_document', lambda *_: ParsedDocument(b'Title\n', processor_version='2'))
    with pytest.raises(RegistryConflict):
        register_c_document(platform, **a)


def test_separate_kbs_and_documents(platform):
    items = [register_c_document(platform, **args(k, d)) for k, d in [('kb1', 'doc1'), ('kb1', 'doc2'), ('kb2', 'doc1')]]
    assert len({i.registered.units[0].ref.unit_id for i in items}) == 3
    assert [i.registered.units[0].ref.version.kb_id for i in items] == ['kb1', 'kb1', 'kb2']


def test_failures_leave_no_registry_metadata(platform, monkeypatch):
    a = args()
    with pytest.raises(TextExtractionError):
        register_c_document(platform, **{**a, 'source': b'%PDF', 'extension': 'pdf'})
    def fail(*_args, **_kwargs):
        raise RuntimeError('synthetic derived write failure')
    monkeypatch.setattr(platform.store, 'put_derived', fail)
    with pytest.raises(RuntimeError, match='synthetic'):
        register_c_document(platform, **a)
    with platform.registry.connection() as db:
        assert db.execute('select count(*) from knowledge_bases').fetchone()[0] == 0
        assert db.execute('select count(*) from document_versions').fetchone()[0] == 0
    # M1 writes source first; the unregistered immutable file is diagnosable.
    source_ref = platform.store._source_ref('kb1', __import__('hashlib').sha256(a['source']).hexdigest())
    assert platform.store.read_asset('kb1', source_ref) == a['source']
