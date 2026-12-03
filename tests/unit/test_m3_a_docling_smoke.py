"""Explicit, offline-only Docling candidate smoke; does not test our adapter."""
import importlib.metadata
import os
import socket

import pytest


@pytest.fixture
def offline_docling(monkeypatch):
    if os.environ.get('M3A_DOCLING_SMOKE') != '1':
        pytest.skip('Set M3A_DOCLING_SMOKE=1 for optional Docling smoke')
    try:
        version = importlib.metadata.version('docling')
    except importlib.metadata.PackageNotFoundError:
        pytest.skip('Docling is not installed')
    assert version == '2.148.0', f'Unexpected Docling version: {version}'
    monkeypatch.setenv('HF_HUB_OFFLINE', '1')
    monkeypatch.setenv('TRANSFORMERS_OFFLINE', '1')
    def blocked(*args, **kwargs):
        raise RuntimeError('network disabled for Docling smoke')
    monkeypatch.setattr(socket.socket, 'connect', blocked)
    monkeypatch.setattr(socket.socket, 'connect_ex', blocked)
    monkeypatch.setattr(socket, 'create_connection', blocked)
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import NativePdfPipelineOptions
    from docling.document_converter import DocumentConverter, NativePdfFormatOption
    return InputFormat, NativePdfPipelineOptions, DocumentConverter, NativePdfFormatOption


def test_docling_synthetic_docx(tmp_path, offline_docling):
    _, _, converter_cls, _ = offline_docling
    from docx import Document
    document = Document()
    document.add_heading('Synthetic Heading', level=1)
    document.add_paragraph('Synthetic paragraph.')
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).text = 'Synthetic cell'
    path = tmp_path / 'sample.docx'
    document.save(path)
    result = converter_cls().convert(path)
    text = result.document.export_to_markdown()
    assert all(x in text for x in ('Synthetic Heading', 'Synthetic paragraph.', 'Synthetic cell'))
    assert text.index('Synthetic Heading') < text.index('Synthetic paragraph.') < text.index('Synthetic cell')


def make_pdf():
    stream = b'BT /F1 18 Tf 72 720 Td (Synthetic PDF text) Tj ET'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
               b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream']
    data = bytearray(b'%PDF-1.4\n')
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f'{i} 0 obj\n'.encode() + obj + b'\nendobj\n')
    xref = len(data)
    data.extend(f'xref\n0 {len(offsets)}\n0000000000 65535 f \n'.encode())
    for offset in offsets[1:]:
        data.extend(f'{offset:010} 00000 n \n'.encode())
    data.extend(f'trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n'.encode())
    return bytes(data)


def test_docling_synthetic_native_text_pdf(tmp_path, offline_docling):
    input_format, options_cls, converter_cls, format_cls = offline_docling
    path = tmp_path / 'sample.pdf'
    path.write_bytes(make_pdf())
    options = options_cls(generate_page_images=False, generate_picture_images=False,
                          enable_remote_services=False)
    converter = converter_cls(allowed_formats=[input_format.PDF],
        format_options={input_format.PDF: format_cls(pipeline_options=options)})
    result = converter.convert(path)
    assert 'Synthetic PDF text' in result.document.export_to_markdown()


def test_adapter_docx_preview_m1_and_retries(tmp_path, tmp_path_factory, offline_docling):
    import hashlib
    from io import BytesIO
    from docx import Document as WordDocument
    from agentic_rag.ingestion.parsers import DoclingParser, SourceSnapshot
    from agentic_rag.ingestion.c_intake import IntakeConfig, preview
    from agentic_rag.ingestion.c_pipeline import register_parsed_document
    from agentic_rag.assets import AssetStore
    from agentic_rag.domain.contracts import Document, KnowledgeBase
    from agentic_rag.ingestion import DocumentPersistence
    from agentic_rag.registry import Registry
    word = WordDocument()
    word.add_heading('Synthetic Heading', level=1)
    word.add_paragraph('Synthetic paragraph')
    word.add_table(rows=1, cols=1).cell(0, 0).text = 'Synthetic cell'
    buffer = BytesIO()
    word.save(buffer)
    source = buffer.getvalue()
    path = tmp_path / 'a.docx'
    path.write_bytes(source)
    parsed = DoclingParser().parse(SourceSnapshot(source, hashlib.sha256(source).hexdigest(), 'docx'))
    assert parsed.processor == 'docling' and parsed.processor_version == '2.148.0'
    assert parsed.output_sha256 == hashlib.sha256(parsed.markdown).hexdigest()
    assert 'Synthetic Heading' in parsed.markdown.decode('utf-8')
    assert 'Synthetic cell' in parsed.markdown.decode('utf-8')
    assert 'Synthetic Heading' in parsed.headings
    assert dict(parsed.effective_options)['model'] == 'none'
    assert parsed == DoclingParser().parse(SourceSnapshot(source, parsed.source_sha256, 'docx'))
    rows = preview(IntakeConfig('kb', tmp_path, ('docx',), {'docx': 'docling'}, {'a.docx': 'explicit-id'}))
    assert rows[0]['status'] == 'parsed' and rows[0]['result'] == parsed
    root = tmp_path_factory.mktemp('x')
    store = AssetStore(root / 'a')
    asset_ref = store._derived_ref('kb', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(asset_ref))), len(str(store.root / asset_ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    service = DocumentPersistence(registry, store)
    document = Document(kb_id='kb', document_id='explicit-id', source_locator='a.docx')
    kb = KnowledgeBase(kb_id='kb', name='Synthetic', status='active', config_revision='1')
    first = register_parsed_document(service, document=document, source=source, parsed=parsed, create_kb=kb)
    assert register_parsed_document(service, document=document, source=source, parsed=parsed, create_kb=kb).outcome == 'recovered'
    unit = first.registered.units[0]
    assert unit.kind == 'whole_document'
    assert service.read_registered_source(unit.ref.version) == source
    assert service.read_registered_derived(unit.ref.version, unit.ref.content_asset.asset_id) == parsed.markdown
    assert path.read_bytes() == source


def test_adapter_pdf_and_failure_cases(offline_docling):
    import hashlib
    from agentic_rag.ingestion.parsers import DoclingParser, SourceSnapshot
    from agentic_rag.ingestion.c_text import TextExtractionError
    source = make_pdf()
    snapshot = SourceSnapshot(source, hashlib.sha256(source).hexdigest(), 'pdf')
    parsed = DoclingParser().parse(snapshot)
    assert b'Synthetic PDF text' in parsed.markdown
    assert parsed.output_sha256 == hashlib.sha256(parsed.markdown).hexdigest()
    assert parsed.limitations and dict(parsed.effective_options)['ocr'] is False
    assert parsed == DoclingParser().parse(snapshot)
    empty = source.replace(b'Synthetic PDF text', b' ' * len(b'Synthetic PDF text'))
    with pytest.raises(TextExtractionError):
        DoclingParser().parse(SourceSnapshot(empty, hashlib.sha256(empty).hexdigest(), 'pdf'))
    bad = b'not a PDF'
    with pytest.raises(TextExtractionError):
        DoclingParser().parse(SourceSnapshot(bad, hashlib.sha256(bad).hexdigest(), 'pdf'))
    with pytest.raises(TextExtractionError):
        DoclingParser().parse(SourceSnapshot(b'', hashlib.sha256(b'').hexdigest(), 'md'))


def test_docling_preview_to_isolated_batch(tmp_path_factory, offline_docling):
    from docx import Document as WordDocument
    from agentic_rag.ingestion.c_intake import IntakeConfig, preview
    from agentic_rag.ingestion.c_batch import apply_batch
    from agentic_rag.assets import AssetStore
    root = tmp_path_factory.mktemp('z')
    source = root / 's'
    source.mkdir()
    doc = WordDocument()
    doc.add_paragraph('Synthetic docling batch text')
    doc.save(source / 'a.docx')
    dest = root / 't'
    store = AssetStore(dest / 'a')
    ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    longest = max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original'))
    if longest >= 260:
        pytest.fail(f'Asset path length {longest} >= 260; choose a shorter --basetemp')
    cfg = IntakeConfig('a', source, ('docx',), {'docx':'docling'}, {'a.docx':'id'})
    rows = preview(cfg)
    assert rows[0]['result'].processor == 'docling'
    result = apply_batch(cfg, rows, registry_path=dest/'registry.sqlite3', asset_root=dest/'a')
    assert result[0]['status'] == 'created'


def test_docling_admin_reads_registered_snapshot(tmp_path_factory, offline_docling):
    from docx import Document as WordDocument
    from agentic_rag.assets import AssetStore
    from agentic_rag.ingestion import DocumentPersistence
    from agentic_rag.ingestion.c_admin import ingest_one, parse_one, select_documents
    from agentic_rag.registry import Registry
    root = tmp_path_factory.mktemp('u')
    registry = Registry(root / 'registry.sqlite3')
    registry.initialize()
    store = AssetStore(root / 'a')
    ref = store._derived_ref('a', 'c-asset-' + '0' * 64, 'markdown', '0' * 64)
    if max(len(str(store._claim_path(ref))), len(str(store.root / ref.storage_ref)) + len('.original')) >= 260:
        pytest.fail('choose a shorter --basetemp')
    source = root / 'input.docx'
    document = WordDocument()
    document.add_paragraph('Synthetic source first Docling')
    document.save(source)
    service = DocumentPersistence(registry, store)
    result = ingest_one(service, kb_id='a', path=source, action='insert')
    assert result['status'] == 'created'
    assert parse_one(service, document=select_documents(service, 'a')[0])['status'] == 'extended'
    with registry.connection() as db:
        assert db.execute('SELECT count(*) FROM retrieval_units').fetchone()[0] == 1
