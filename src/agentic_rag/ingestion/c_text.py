"""Deterministic, local-only text extraction for short C documents.

The result is UTF-8 Markdown suitable for the existing whole-document intake.
This module does not register assets or grant publication readiness.
"""
from io import BytesIO
from zipfile import BadZipFile, ZipFile
import xml.etree.ElementTree as ET


class TextExtractionError(ValueError):
    """Unsupported or malformed input; never fabricate extracted content."""


_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_MAX_XML = 32 * 1024 * 1024


def _paragraph(element):
    parts = []
    for node in element.iter():
        if node.tag == _W + 't':
            parts.append(node.text or '')
        elif node.tag == _W + 'tab':
            parts.append('\t')
        elif node.tag in (_W + 'br', _W + 'cr'):
            parts.append('\n')
    return ''.join(parts).strip()


def extract_markdown(source: bytes, extension: str) -> bytes:
    """Extract DOCX or UTF-8 Markdown; images are ignored, OCR is not run.

    DOCX paragraphs and table cells retain document order. PDF deliberately
    fails closed until an approved, installed text extractor is integrated.
    """
    if type(source) is not bytes:
        raise TextExtractionError('Source must be bytes')
    extension = extension.lower().lstrip('.')
    if extension == 'md':
        try:
            text = source.decode('utf-8-sig')
        except UnicodeDecodeError as exc:
            raise TextExtractionError('Markdown must be UTF-8') from exc
        return text.replace('\r\n', '\n').replace('\r', '\n').encode('utf-8')
    if extension != 'docx':
        raise TextExtractionError('Unsupported format; PDF extractor is not available')
    try:
        with ZipFile(BytesIO(source)) as archive:
            entries = [item for item in archive.infolist() if item.filename == 'word/document.xml']
            if len(entries) != 1 or entries[0].file_size > _MAX_XML:
                raise TextExtractionError('Invalid or oversized DOCX document XML')
            root = ET.fromstring(archive.read(entries[0]))
    except (BadZipFile, KeyError, ET.ParseError, OSError) as exc:
        raise TextExtractionError('Invalid DOCX') from exc
    body = root.find(_W + 'body')
    if body is None:
        raise TextExtractionError('DOCX body missing')
    blocks = []
    for child in body:
        if child.tag == _W + 'p':
            value = _paragraph(child)
            if value:
                blocks.append(value)
        elif child.tag == _W + 'tbl':
            for row in child.findall(_W + 'tr'):
                cells = []
                for cell in row.findall(_W + 'tc'):
                    cells.append(' / '.join(filter(None, (_paragraph(p) for p in cell.findall(_W + 'p')))))
                if any(cells):
                    blocks.append(' | '.join(cells))
    if not blocks:
        raise TextExtractionError('DOCX contains no extractable text')
    return ('\n\n'.join(blocks) + '\n').encode('utf-8')
