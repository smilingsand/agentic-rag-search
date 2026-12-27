"""Visible text of a local HTML page as Markdown; nothing is fetched or executed."""
import codecs
from html.parser import HTMLParser
import re

from .c_text import TextExtractionError, escape_heading_marks

_HIDDEN = frozenset(('title', 'script', 'style', 'noscript', 'template'))
_BLOCKS = frozenset("""p div br hr li ul ol dl dt dd section article header footer main nav aside address
    figure figcaption blockquote pre form fieldset legend option caption table thead tbody tfoot""".split())
_HEADINGS = {f'h{level}': level for level in range(1, 7)}
# Browsers read these labels as the wider encodings; Python's strict ones fail.
_ENCODINGS = {'gb2312': 'gb18030', 'gbk': 'gb18030', 'x-gbk': 'gb18030', 'gb18030': 'gb18030', 'big5': 'big5hkscs',
    'big5-hkscs': 'big5hkscs', 'shift_jis': 'cp932', 'shift-jis': 'cp932', 'x-sjis': 'cp932', 'euc-jp': 'euc_jp',
    'euc-kr': 'cp949', 'ks_c_5601-1987': 'cp949', 'iso-8859-1': 'cp1252', 'latin1': 'cp1252', 'us-ascii': 'cp1252',
    'koi8-r': 'koi8_r', 'koi8-u': 'koi8_u', **{f'iso-8859-{n}': f'iso8859_{n}' for n in (*range(2, 12), 13, 14, 15, 16)},
    **{f'windows-125{n}': f'cp125{n}' for n in range(9)}}
_CHARSET = re.compile(rb"""<meta[^>]{0,200}?charset\s*=\s*["']?\s*([A-Za-z0-9_-]{2,30})""", re.IGNORECASE)


def decode_html(content):
    """UTF-8 (or a BOM) first, then the encoding the page declares; never guess."""
    if content.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        declared = 'utf-16'
    else:
        try:
            return content.decode('utf-8-sig')
        except UnicodeDecodeError:
            found = _CHARSET.search(content[:4096])
            declared = _ENCODINGS.get(found[1].decode('ascii').lower()) if found else None
    if declared is None:
        raise TextExtractionError('HTML must be UTF-8 or declare a supported charset')
    try:
        return content.decode(declared)
    except UnicodeDecodeError as exc:
        raise TextExtractionError('HTML does not match its declared charset') from exc


def _flat(parts):
    return ' '.join(''.join(parts).split())


class _Cell(list):
    """Collected cell text; ``block`` marks a cell that is really page layout."""
    block = False


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.head = False          # an explicit <head> hides its title, as it always has
        self.title = None          # title of a page saved without <head>
        self.in_title = False
        self.svg = 0               # open <svg> elements; a <title> in one is an icon label
        self.seen_text = False     # any visible text so far, even in an open heading or cell
        self.parts = []            # finished document text
        self.rows = []             # one list of cells for each open table row
        self.tables = []           # number of open rows outside each open table
        self.heading = None        # (level, text) while inside h1..h6

    @property
    def _target(self):
        if self.heading is not None:
            return self.heading[1]
        return next((row[-1] for row in reversed(self.rows) if row), self.parts)

    @property
    def _row_open(self):
        return len(self.rows) > (self.tables[-1] if self.tables else 0)

    def _close_heading(self):
        if self.heading is None:
            return
        (level, text), self.heading = self.heading, None
        if title := _flat(text):
            if isinstance(self._target, _Cell):
                self._target.block = True
            self._target.append(f'\n\0{"#" * level} {title}\n')

    def _close_row(self):
        self._close_heading()
        cells = self.rows.pop()
        if not cells:
            return
        if any(cell.block for cell in cells):  # layout table: keep each cell's own structure
            text = '\n'.join(''.join(cell) for cell in cells)
        else:
            text = ' | '.join(' / '.join(filter(None, map(_flat, ''.join(cell).splitlines()))) for cell in cells)
            text = text if text.strip(' |') else ''
        if isinstance(self._target, _Cell):
            self._target.block = True
        self._target.append('\n'+text+'\n')

    def handle_starttag(self, tag, attrs):
        if tag in _HIDDEN:
            if (tag == 'title' and not self.head and not self.hidden and self.title is None
                    and not self.svg and not self.seen_text):
                self.title, self.in_title = [], True
            self.hidden.append(tag)
        elif self.hidden:
            return
        elif tag == 'head':
            self.head = True
        elif tag == 'svg':
            self.svg += 1
        elif tag in _HEADINGS:
            self._close_heading()
            self.heading = (_HEADINGS[tag], [])
        elif tag == 'tr':
            if self._row_open:  # </tr> is optional; rows of an enclosing table stay open
                self._close_row()
            self._target.append('\n')
            self.rows.append([])
        elif tag in ('td', 'th'):
            self._close_heading()
            if not self._row_open:
                self.rows.append([])
            self.rows[-1].append(_Cell())
        elif tag in _BLOCKS:
            if tag == 'table':
                self._close_heading()
                self.tables.append(len(self.rows))
            self._target.append(' ' if self.heading is not None else '\n')

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
                self.in_title = False
        elif tag == 'svg':
            self.svg = max(0, self.svg-1)
        elif tag in _HEADINGS:
            self._close_heading()
        elif tag == 'tr':
            if self._row_open:
                self._close_row()
        elif tag == 'table' and self.tables:
            base = self.tables.pop()
            while len(self.rows) > base:
                self._close_row()
            self._target.append('\n')
        elif tag in _BLOCKS:
            self._target.append(' ' if self.heading is not None else '\n')

    def handle_data(self, data):
        if self.in_title:
            self.title.append(data.replace('\0', ''))
        elif not self.hidden:
            data = data.replace('\0', '')
            self.seen_text = self.seen_text or bool(data.strip())
            # Source line wrapping inside a cell is not a visible line break.
            self._target.append(' '.join(data.splitlines()) if isinstance(self._target, _Cell) else data)

    def text(self):
        self._close_heading()
        while self.rows:
            self._close_row()
        lines = [' '.join(line.split()) for line in ''.join(self.parts).splitlines()]
        if any(lines) and self.title:  # a title alone is not page content
            lines.insert(0, _flat(self.title))
        # Only real heading elements carry the NUL marker; visible text that
        # merely starts with "#" must not become a section.
        return '\n'.join(line[1:] if line.startswith('\0') else escape_heading_marks(line) for line in lines if line)


def extract_html(content):
    parser = _HTMLText()
    parser.feed(decode_html(content))
    parser.close()
    return (parser.text()+'\n').encode('utf-8')
