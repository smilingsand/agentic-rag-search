"""Deterministic, network-free link candidates from immutable sources.

Markdown support is deliberately limited to inline [label](destination) links;
reference-style links, nested destination parentheses and raw HTML are deferred.
"""
import re
import unicodedata
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from .c_text import TextExtractionError
from .html_text import decode_html

_MAX_LINKS = 10000
_INLINE = re.compile(r'(?<!!)\[([^\]\n]*)\]\(\s*(<[^>\n]*>|[^\s()]+)(?:\s+["\'][^\n]*?["\'])?\s*\)')
_FENCE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')
_INLINE_CODE = re.compile(r'(`+)(?:(?!\1).)*?\1')
_BAD_PERCENT = re.compile(r'%(?![0-9A-Fa-f]{2})')


class _Anchors(HTMLParser):
    # Not 'head': its end tag is optional, and hiding it would drop the whole body.
    _hidden = frozenset(('title', 'script', 'style', 'noscript', 'template'))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.active = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag in self._hidden:
            self.hidden.append(tag)
        elif not self.hidden and tag == 'a':
            self.active.append((dict(attrs).get('href'), []))

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden[-1]:
                self.hidden.pop()
        elif tag == 'a' and self.active:
            href, parts = self.active.pop()
            if href is not None:
                self.links.append((' '.join(''.join(parts).split()), href))

    def handle_data(self, data):
        if not self.hidden:
            for _, parts in self.active:
                parts.append(data)


def _markdown_links(text):
    inside = None
    for line in text.splitlines():
        match = _FENCE.match(line)
        if match:
            token = match.group(1)
            if inside is None:
                inside = (token[0], len(token))
            elif token[0] == inside[0] and len(token) >= inside[1]:
                inside = None
            continue
        if inside:
            continue
        line = _INLINE_CODE.sub('', line)
        for match in _INLINE.finditer(line):
            destination = match.group(2)
            yield match.group(1), destination[1:-1] if destination.startswith('<') else destination


def normalize(source_locator, href):
    """Classify href under the KB virtual root without reading the filesystem.

    Leading / is mapped to that root; local matching is exact-case, NFC.
    Query and fragment are retained as metadata, not used as file identity.
    """
    if not isinstance(href, str) or not href or len(href) > 8192 or any(ord(c) < 32 for c in href):
        return {'status': 'unsupported', 'target_locator': None, 'query': '', 'fragment': ''}
    try:
        parts = urlsplit(href.strip())
        if parts.scheme.lower() in ('http', 'https'):
            return {'status': 'external', 'target_locator': None, 'query': parts.query, 'fragment': parts.fragment}
        if parts.scheme:
            return {'status': 'unsupported', 'target_locator': None, 'query': parts.query, 'fragment': parts.fragment}
        if parts.netloc:
            return {'status': 'external', 'target_locator': None, 'query': parts.query, 'fragment': parts.fragment}
        if not parts.path:
            status = 'fragment' if parts.fragment else 'unsupported'
            return {'status': status, 'target_locator': None, 'query': parts.query, 'fragment': parts.fragment}
        if _BAD_PERCENT.search(parts.path):
            raise ValueError('invalid percent encoding')
        path = unquote(parts.path, encoding='utf-8', errors='strict')
        if path.startswith('//') or '\\' in path or any(ord(c) < 32 for c in path):
            raise ValueError('unsafe path')
        components = [] if path.startswith('/') else source_locator.split('/')[:-1]
        for component in path.split('/'):
            if component in ('', '.'):
                continue
            if component == '..':
                if not components:
                    raise ValueError('path escapes source root')
                components.pop()
            else:
                components.append(component)
        if not components:
            raise ValueError('empty target')
        target = unicodedata.normalize('NFC', '/'.join(components))
        if len(target) > 4096:
            raise ValueError('target too long')
        return {'status': 'local_candidate', 'target_locator': target, 'query': parts.query, 'fragment': parts.fragment}
    except (ValueError, UnicodeError):
        return {'status': 'unsafe', 'target_locator': None, 'query': '', 'fragment': ''}


def extract(content, extension, source_locator):
    """Return ordered candidates; no target, citation or reachability is asserted."""
    if not isinstance(content, bytes) or len(content) > 64 * 1024 * 1024:
        raise ValueError('Invalid source bytes')
    if (not isinstance(source_locator, str) or not source_locator or source_locator.startswith('/')
            or '\\' in source_locator or any(p in ('', '.', '..') for p in source_locator.split('/'))):
        raise ValueError('Invalid source locator')
    extension = extension.lower().lstrip('.')
    try:
        # Read a page exactly as its visible text was read, including its charset.
        text = decode_html(content) if extension == 'html' else content.decode('utf-8-sig')
    except (UnicodeDecodeError, TextExtractionError) as exc:
        raise ValueError('Link source cannot be decoded') from exc
    if extension == 'html':
        parser = _Anchors()
        parser.feed(text)
        parser.close()
        pairs = parser.links
    elif extension == 'md':
        pairs = list(_markdown_links(text))
    else:
        return ()
    if len(pairs) > _MAX_LINKS:
        raise ValueError('Link count exceeds limit')
    return tuple({'ordinal': i, 'anchor': label, 'href': href, **normalize(source_locator, href)}
                 for i, (label, href) in enumerate(pairs, 1))
