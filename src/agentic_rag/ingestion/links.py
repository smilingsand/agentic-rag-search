"""Extract links from saved HTML without executing content or fetching URLs."""

import html
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit


class LinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.active = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'a':
            self.active.append({'href': dict(attrs).get('href'), 'parts': []})

    def handle_data(self, data):
        for anchor in self.active:
            anchor['parts'].append(data)

    def handle_endtag(self, tag):
        if tag.lower() == 'a' and self.active:
            anchor = self.active.pop()
            if anchor['href']:
                self.links.append((' '.join(' '.join(anchor['parts']).split()), anchor['href'].strip()))


def original_url(path: Path) -> str | None:
    with path.open(encoding='utf-8-sig', errors='replace') as stream:
        head = stream.read(8192)
    # Restrict provenance extraction to the SingleFile comment, not page text.
    for comment in re.findall(r'<!--(.*?)-->', head, re.S):
        if 'singlefile' in comment.lower():
            match = re.search(r'\burl:\s*(https?://[^\s<]+)', comment, re.I)
            if match:
                return html.unescape(match.group(1))
    return None


def local_target(source: Path, href: str, dataset: Path) -> str | None:
    try:
        parsed = urlsplit(href)
        decoded = unquote(parsed.path).replace('\\', '/')
        if parsed.scheme or parsed.netloc or not decoded or decoded.startswith('/'):
            return None
        # Resolve both sides, so a shared dataset symlink remains valid while
        # encoded traversal and symlinks escaping its physical root are rejected.
        target = (source.parent / decoded).resolve()
        relative = target.relative_to(dataset.resolve())
        return relative.as_posix() if target.is_file() else None
    except (OSError, ValueError, RuntimeError):
        return None


def extract_links(path: Path, dataset: Path) -> list[dict]:
    parser = LinkParser()
    parser.feed(path.read_text(encoding='utf-8-sig', errors='replace'))
    parser.close()
    rows = []
    for label, href in parser.links:
        if not href or href.lower().startswith(('#', 'javascript:', 'mailto:', 'tel:', 'data:')):
            continue
        target = local_target(path, href, dataset)
        try:
            parsed = urlsplit(href)
            if target:
                status = 'LOCAL_RESOLVED'
            elif parsed.scheme in ('http', 'https') or parsed.netloc:
                status = 'REMOTE_URL'
            elif parsed.scheme:
                status = 'OTHER_SCHEME'
            else:
                status = 'LOCAL_UNRESOLVED'
        except ValueError:
            status = 'INVALID_URL'
        rows.append(dict(source_file=path.relative_to(dataset).as_posix(),
                         anchor_text=label, href=href, target_file=target, link_status=status))
    return rows
