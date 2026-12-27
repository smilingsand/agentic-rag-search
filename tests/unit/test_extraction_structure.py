"""HTML and DOCX extraction keeps headings, table cells and declared encodings."""
from io import BytesIO
from zipfile import ZipFile

import pytest

from agentic_rag.ingestion.c_text import TextExtractionError, extract_markdown
from agentic_rag.ingestion.html_text import extract_html
from agentic_rag.ingestion.parsers import LOCAL_PROCESSORS, LocalTextParser, SourceSnapshot
from agentic_rag.ingestion.source_links import extract as extract_links
from agentic_rag.publication.manifest import digest


def html(text, encoding='utf-8'):
    return extract_html(text.encode(encoding)).decode('utf-8')


def test_html_headings_become_markdown_sections():
    assert html('<h1>Plans <em>2026</em>\n and fees</h1><p>Intro</p><h2><a href="#">Mobile</a></h2>text<h7>x</h7>') == (
        '# Plans 2026 and fees\nIntro\n## Mobile\ntextx\n')
    assert html('<h2><div>Boxed</div><p>title</p></h2><p>a</p><h3></h3>') == '## Boxed title\na\n'
    assert html('<h1>One<h2>Two</h2>after') == '# One\n## Two\nafter\n'


def test_html_table_cells_stay_apart():
    page = '''<table><thead><tr><th>Price</th><th>Data</th></tr></thead>
      <tr><td>10</td><td>25GB
         included</td></tr><tr><td>20<td>50GB<br>shared<tr><td></td><td></td></tr></table>done'''
    assert html(page) == 'Price | Data\n10 | 25GB included\n20 | 50GB / shared\ndone\n'


def test_html_layout_and_nested_tables_keep_their_structure():
    page = '''<table><tr><td><h1>Page</h1><p>Lead</p>
      <table><tr><td>a</td><td>1</td></tr><tr><td>b</td><td>2</td></tr></table><p>Tail</p></td><td>Side</td></tr></table>'''
    assert html(page) == '# Page\nLead\na | 1\nb | 2\nTail\nSide\n'
    assert html('<td>loose</td><td>cells</td></tr></table>x') == 'loose | cells\nx\n'


def test_html_definition_lists_and_options_are_separated():
    assert html('<dl><dt>Price<dd>10</dl><select><option>A<option>B</select>') == 'Price\n10\nA\nB\n'


@pytest.mark.parametrize('page', [
    '<html><head><title>T</title><meta charset="utf-8"><body><p>Kept</p>',
    '<head><title>T</title><p>Kept</p>', '<title>T</title><style>p{}</style><script>x</script>Kept'])
def test_html_without_a_closed_head_keeps_the_body(page):
    assert html(page) == ('Kept\n' if '<head>' in page else 'T\nKept\n')


def test_title_of_a_page_saved_without_head_is_kept_as_one_plain_line():
    icon = '<svg><title>Chat button</title><path/></svg>'
    page = f'<html><title>Will I be\n charged? | Site</title><body>{icon}<h1>Fees</h1><p>No</p>{icon}'
    assert html(page) == 'Will I be charged? | Site\n# Fees\nNo\n'
    assert html('<title># Not a section</title><p>a</p>') == '\\# Not a section\na\n'
    assert html('<template><title>Hidden</title></template><p>a</p><title>Late</title>') == 'a\n'


@pytest.mark.parametrize('page,expected', [
    ('<html><body><nav><a><svg><title>Menu icon</title></svg></a></nav><h1>Fees</h1><p>x</p>', '# Fees\nx\n'),
    ('<h1>Support <svg><title>Logo</title></svg></h1><p>x</p>', '# Support\nx\n'),
    ('<table><tr><td>First cell<svg><title>Edit</title></svg></td></tr></table>', 'First cell\n'),
    ('<svg><g><svg/><title>Logo</title></g></svg><title>Page</title><p>x</p>', 'Page\nx\n'),
    # Not an icon, but text of a still open heading or cell already came first.
    ('<h1>Support <title>Late</title></h1><p>x</p>', '# Support\nx\n'),
    ('<table><tr><td>First cell<title>Late</title></td></tr></table>', 'First cell\n')])
def test_icon_labels_and_late_titles_are_not_the_page_title(page, expected):
    assert html(page) == expected


def test_html_with_only_a_title_still_counts_as_empty():
    assert html('<title>App</title><div id="root"></div><script>render()</script>').strip() == ''


@pytest.mark.parametrize('label,encoding', [('gb2312', 'gb18030'), ('GBK', 'gbk'), ('big5', 'big5'), ('windows-1252', 'cp1252')])
def test_html_declared_charset(label, encoding):
    word = 'caf\u00e9' if encoding == 'cp1252' else '\u8cc7\u6599' if encoding == 'big5' else '\u8d44\u6599'
    for meta in (f'<meta charset="{label}">', f"<META http-equiv='Content-Type' content='text/html; charset={label}'>"):
        assert html(f'<head>{meta}</head><p>{word}</p>', encoding) == word + '\n'


def test_html_encoding_is_never_guessed():
    utf8 = '<meta charset="gb2312"><p>\u8d44\u6599</p>'
    assert html(utf8) == '\u8d44\u6599\n'                      # saved by a browser as UTF-8, stale label
    assert html('<p>\u8d44\u6599</p>', 'utf-16') == '\u8d44\u6599\n'
    for raw in (b'<p>\xff\xfe\xfd</p>', b'<meta charset="unicode_escape"><p>\xff</p>', b'<meta charset="gbk"><p>\xff\xff</p>'):
        with pytest.raises(TextExtractionError):
            extract_html(raw)


def test_links_are_read_with_the_same_charset_and_structure_as_the_text():
    page = '<html><head><title>T</title><meta charset="gb2312"><body><a href="terms.html">\u6761\u6b3e</a>'
    for encoding in ('gb18030', 'utf-8'):
        link, = extract_links(page.encode(encoding), 'html', 'site/index.html')
        assert (link['target_locator'], link['anchor']) == ('site/terms.html', '\u6761\u6b3e')
    with pytest.raises(ValueError):
        extract_links(b'<a href="x.html">\xff</a>', 'html', 'index.html')


def test_visible_hash_or_fence_text_is_not_a_section():
    assert html('<p># not a heading</p><p>#tag</p><p>```</p><h2># real</h2>') == '\\# not a heading\n#tag\n\\```\n## # real\n'


W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def docx(body, styles=None):
    output = BytesIO()
    with ZipFile(output, 'w') as archive:
        archive.writestr('word/document.xml', f'<w:document {W}><w:body>{body}</w:body></w:document>')
        if styles is not None:
            archive.writestr('word/styles.xml', f'<w:styles {W}>{styles}</w:styles>')
    return extract_markdown(output.getvalue(), 'docx').decode('utf-8')


def p(text, properties=''):
    return f'<w:p><w:pPr>{properties}</w:pPr><w:r><w:t>{text}</w:t></w:r></w:p>'


STYLES = '''<w:style w:styleId="1"><w:name w:val="heading 1"/></w:style>
  <w:style w:styleId="Sub"><w:name w:val="Custom"/><w:basedOn w:val="2"/></w:style>
  <w:style w:styleId="2"><w:name w:val="heading 2"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>
  <w:style w:styleId="T"><w:name w:val="Title"/></w:style><w:style w:styleId="9"><w:name w:val="heading 9"/></w:style>
  <w:style w:styleId="Body"><w:name w:val="Body"/><w:basedOn w:val="Loop"/></w:style>
  <w:style w:styleId="Loop"><w:name w:val="Loop"/><w:basedOn w:val="Body"/></w:style>'''


def test_docx_heading_styles():
    style = '<w:pStyle w:val="{}"/>'.format
    text = docx(p('Doc', style('T')) + p('One', style('1')) + p('Two', style('Sub')) + p('Deep', style('9'))
                + p('plain', style('Body')) + p('direct', '<w:outlineLvl w:val="2"/>')
                + p('reset', style('1') + '<w:outlineLvl w:val="9"/>') + p('# typed'), STYLES)
    assert text == '# Doc\n\n# One\n\n## Two\n\n###### Deep\n\nplain\n\n### direct\n\nreset\n\n\\# typed\n'
    assert docx(p('One', style('1'))) == 'One\n'  # no styles part


def test_docx_content_controls_tables_and_generated_toc():
    sdt = '<w:sdt><w:sdtPr>{}</w:sdtPr><w:sdtContent>{}</w:sdtContent></w:sdt>'.format
    cell = '<w:tc>{}</w:tc>'.format
    toc = '<w:docPartObj><w:docPartGallery w:val="Table of Contents"/></w:docPartObj>'
    nested = '<w:tbl><w:tr>' + cell(p('x')) + cell(p('y')) + '</w:tr></w:tbl>'
    table = ('<w:tbl><w:tr>' + cell(p('Price')) + sdt('', cell(p('Data'))) + '</w:tr>'
             + sdt('', '<w:tr>' + cell(p('10') + p('20')) + cell(nested + p('')) + '</w:tr>') + '</w:tbl>')
    assert docx(sdt(toc, p('Contents 3')) + sdt('', p('Controlled') + sdt('', p('Inner'))) + table) == (
        'Controlled\n\nInner\n\nPrice | Data\n\n10 / 20 | x | y\n')


def test_new_extraction_has_its_own_processing_identity():
    assert LOCAL_PROCESSORS == {'markdown': ('native-markdown', '1'), 'docx-fallback': ('legacy-docx-fallback', '2'),
                                'html-text': ('native-html-text', '4')}
    source = b'<h1>A</h1>'
    result = LocalTextParser('html-text').parse(SourceSnapshot(source, digest(source), 'html'))
    assert (result.markdown, result.processor, result.processor_version) == (b'# A\n', 'native-html-text', '4')
