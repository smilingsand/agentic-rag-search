"""Deterministic, local-only text extraction for short C documents.

The result is UTF-8 Markdown suitable for the existing whole-document intake.
This module does not register assets or grant publication readiness.
"""
from io import BytesIO
import re
from zipfile import BadZipFile, ZipFile
import xml.etree.ElementTree as ET


class TextExtractionError(ValueError):
    """Unsupported or malformed input; never fabricate extracted content."""


_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_MAX_XML = 32 * 1024 * 1024


_MARKUP = re.compile(r'^( {0,3})(?=#{1,6}(?:[ \t]|$)|`{3}|~{3})', re.MULTILINE)


def escape_heading_marks(text):
    """Visible text that merely looks like a Markdown heading or fence stays text."""
    return _MARKUP.sub(r'\1\\', text)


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


def _blocks(parent):
    """Direct content, looking through content controls and tracked insertions."""
    for child in parent:
        if child.tag == _W + 'sdt':
            gallery = child.find(f'{_W}sdtPr/{_W}docPartObj/{_W}docPartGallery')
            if gallery is not None and gallery.get(_W + 'val') == 'Table of Contents':
                continue  # generated copy of the headings
            content = child.find(_W + 'sdtContent')
            if content is not None:
                yield from _blocks(content)
        elif child.tag in (_W + 'customXml', _W + 'ins'):
            yield from _blocks(child)
        else:
            yield child


def _level(properties):
    outline = properties.find(_W + 'outlineLvl') if properties is not None else None
    value = outline.get(_W + 'val', '') if outline is not None else ''
    return int(value) if value.isascii() and value.isdigit() else None


def _style_levels(xml):
    """Style ID -> zero-based outline level, following inheritance."""
    styles = {}
    for style in ET.fromstring(xml).findall(_W + 'style'):
        name, based = (style.find(_W + tag) for tag in ('name', 'basedOn'))
        name = '' if name is None else name.get(_W + 'val', '').strip().lower()
        level = _level(style.find(_W + 'pPr'))
        if level is None:
            named = re.fullmatch(r'heading ([1-9])', name)
            level = int(named[1])-1 if named else 0 if name == 'title' else None
        styles[style.get(_W + 'styleId')] = (level, None if based is None else based.get(_W + 'val'))
    def resolve(key):
        for _ in range(len(styles)):
            level, key = styles.get(key, (None, None))
            if level is not None or key is None:
                return level
    return {key: level for key in styles if (level := resolve(key)) is not None and level < 9}


def _heading(paragraph, styles):
    properties = paragraph.find(_W + 'pPr')
    if properties is None:
        return None
    level = _level(properties)
    if level is None:
        style = properties.find(_W + 'pStyle')
        level = styles.get(style.get(_W + 'val')) if style is not None else None
    return min(level, 5)+1 if level is not None and level < 9 else None


def _rows(table):
    for row in _blocks(table):
        if row.tag == _W + 'tr':
            cells = [' / '.join(filter(None, _cell_parts(cell))) for cell in _blocks(row) if cell.tag == _W + 'tc']
            if any(cells):
                yield ' | '.join(cells)


def _cell_parts(cell):
    for block in _blocks(cell):
        if block.tag == _W + 'p':
            yield ' / '.join(' '.join(line.split()) for line in _paragraph(block).splitlines() if line.strip())
        elif block.tag == _W + 'tbl':
            yield from _rows(block)


def extract_markdown(source: bytes, extension: str) -> bytes:
    """Extract DOCX or UTF-8 Markdown; images are ignored, OCR is not run.

    DOCX paragraphs, headings and table cells retain document order. PDF deliberately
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
            styles = [item for item in archive.infolist() if item.filename == 'word/styles.xml']
            if len(styles) > 1 or styles and styles[0].file_size > _MAX_XML:
                raise TextExtractionError('Invalid or oversized DOCX styles XML')
            styles = _style_levels(archive.read(styles[0])) if styles else {}
    except (BadZipFile, KeyError, ET.ParseError, OSError) as exc:
        raise TextExtractionError('Invalid DOCX') from exc
    body = root.find(_W + 'body')
    if body is None:
        raise TextExtractionError('DOCX body missing')
    blocks = []
    for child in _blocks(body):
        if child.tag == _W + 'p':
            value = _paragraph(child)
            level = _heading(child, styles) if value else None
            if level:
                blocks.append('#' * level + ' ' + ' '.join(value.split()))
            elif value:
                blocks.append(escape_heading_marks(value))
        elif child.tag == _W + 'tbl':
            blocks.extend(map(escape_heading_marks, _rows(child)))
    if not blocks:
        raise TextExtractionError('DOCX contains no extractable text')
    return ('\n\n'.join(blocks) + '\n').encode('utf-8')
