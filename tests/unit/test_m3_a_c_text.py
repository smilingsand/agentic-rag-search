from io import BytesIO
from zipfile import ZipFile
import pytest
from agentic_rag.ingestion.c_text import TextExtractionError, extract_markdown

def test_docx_text_and_table():
    output = BytesIO()
    with ZipFile(output, 'w') as archive:
        archive.writestr('word/document.xml', '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>&#26631;&#39064;</w:t></w:r></w:p><w:tbl><w:tr><w:tc><w:p><w:r><w:t>alpha</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>beta</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:body></w:document>')
        archive.writestr('word/media/image.png', b'ignored')
    data = output.getvalue()
    assert extract_markdown(data, 'docx') == '\u6807\u9898\n\nalpha | beta\n'.encode()
    assert extract_markdown(data, '.DOCX') == extract_markdown(data, 'docx')

def test_markdown_and_errors():
    assert extract_markdown(b'\xef\xbb\xbf# hello\r\nworld\r', 'md') == b'# hello\nworld\n'
    for data, extension in [(b'\xff', 'md'), (b'bad', 'docx'), (b'%PDF', 'pdf')]:
        with pytest.raises(TextExtractionError):
            extract_markdown(data, extension)
