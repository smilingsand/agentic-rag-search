"""Local parser contracts for immutable bytes; no persistence or publication."""
from dataclasses import dataclass
import hashlib
import json
from io import BytesIO
from html.parser import HTMLParser
from importlib import metadata
from typing import Protocol
from .c_text import extract_markdown, TextExtractionError


@dataclass(frozen=True)
class SourceSnapshot:
    content: bytes
    sha256: str
    extension: str

    def __post_init__(self):
        if type(self.content) is not bytes or hashlib.sha256(self.content).hexdigest() != self.sha256:
            raise ValueError('Source snapshot hash mismatch')


@dataclass(frozen=True)
class ParseResult:
    markdown: bytes
    source_sha256: str
    output_sha256: str
    processor: str
    processor_version: str
    config_fingerprint: str
    quality: str = 'text_extracted'
    effective_options: tuple[tuple[str, object], ...] = ()
    headings: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()


class DocumentParser(Protocol):
    def parse(self, source: SourceSnapshot) -> ParseResult: ...


class _HTMLText(HTMLParser):
    """Extract visible local HTML text without fetching or executing anything."""
    _hidden = frozenset(('head', 'script', 'style', 'noscript', 'template'))
    _breaks = frozenset(('p', 'div', 'br', 'li', 'tr', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'section', 'article'))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden = []
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in self._hidden:
            self.hidden.append(tag)
        elif not self.hidden and tag in self._breaks:
            self.parts.append('\n')

    def handle_endtag(self, tag):
        if self.hidden and tag == self.hidden[-1]:
            self.hidden.pop()
        elif not self.hidden and tag in self._breaks:
            self.parts.append('\n')

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def _html_text(content):
    try:
        text = content.decode('utf-8-sig')
    except UnicodeDecodeError as exc:
        raise TextExtractionError('HTML must be UTF-8') from exc
    parser = _HTMLText()
    parser.feed(text)
    parser.close()
    lines = [' '.join(line.split()) for line in ''.join(parser.parts).splitlines()]
    return ('\n'.join(line for line in lines if line) + '\n').encode('utf-8')


class LocalTextParser:
    """Explicit native Markdown or legacy lightweight DOCX fallback."""
    def __init__(self, profile: str):
        if profile not in ('markdown', 'docx-fallback', 'html-text'):
            raise ValueError('Unknown local parser profile')
        self.profile = profile

    def parse(self, source: SourceSnapshot) -> ParseResult:
        ext = source.extension.lower().lstrip('.')
        if (self.profile, ext) not in (('markdown', 'md'), ('docx-fallback', 'docx'), ('html-text', 'html')):
            raise TextExtractionError('Format does not match parser profile')
        content = _html_text(source.content) if ext == 'html' else extract_markdown(source.content, ext)
        if not content.strip():
            raise TextExtractionError('No extractable text')
        return ParseResult(content, source.sha256, hashlib.sha256(content).hexdigest(),
                           {'md': 'native-markdown', 'docx': 'legacy-docx-fallback', 'html': 'native-html-text'}[ext],
                           '1', hashlib.sha256(self.profile.encode('ascii')).hexdigest())


class DoclingUnavailable(TextExtractionError):
    """Docling runtime and offline model assets have not been approved/verified."""


class DoclingParser:
    """Model-free local DOCX and PDF text-layer profile, using immutable bytes."""
    _local_options = dict(enable_remote_services=False, allow_external_plugins=False,
                          do_picture_classification=False, do_picture_description=False, do_chart_extraction=False)

    @classmethod
    def profile_options(cls, extension):
        pipelines = {'docx': 'docx-simple', 'pdf': 'pdf-native-text-layer'}
        return dict(cls._local_options, profile='text-only-v1', pipeline=pipelines[extension], ocr=False,
                    images='ignored', model='none', generate_page_images=False, generate_picture_images=False,
                    markdown_image_placeholder='')

    def parse(self, source: SourceSnapshot) -> ParseResult:
        ext = source.extension.lower().lstrip('.')
        if ext not in ('docx', 'pdf'):
            raise TextExtractionError('Docling text profile supports DOCX and PDF only')
        try:
            version = metadata.version('docling')
            if version != '2.148.0':
                raise DoclingUnavailable('Docling 2.148.0 is required by this profile')
            from docling.datamodel.base_models import ConversionStatus, DocumentStream, InputFormat
            from docling.datamodel.pipeline_options import ConvertPipelineOptions, NativePdfPipelineOptions
            from docling.document_converter import DocumentConverter, NativePdfFormatOption, WordFormatOption
        except (ImportError, metadata.PackageNotFoundError) as exc:
            raise DoclingUnavailable('Docling 2.148.0 is not installed or cannot be imported') from exc

        common = self._local_options
        if ext == 'docx':
            fmt = InputFormat.DOCX
            option = WordFormatOption(pipeline_options=ConvertPipelineOptions(**common))
            limitations = ()
        else:
            fmt = InputFormat.PDF
            option = NativePdfFormatOption(pipeline_options=NativePdfPipelineOptions(
                **common, generate_page_images=False, generate_picture_images=False))
            limitations = ('PDF native text layer does not reconstruct reading order, headings or tables',)
        options = self.profile_options(ext)
        fingerprint = hashlib.sha256(json.dumps(options, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        try:
            converter = DocumentConverter(allowed_formats=[fmt], format_options={fmt: option})
            result = converter.convert(DocumentStream(name='source.' + ext, stream=BytesIO(source.content)))
            if result.status != ConversionStatus.SUCCESS:
                raise TextExtractionError('Docling conversion was not fully successful')
            markdown = result.document.export_to_markdown(image_placeholder='').strip()
            if not any(ch.isalnum() for ch in markdown):
                raise TextExtractionError('Document contains no extractable text')
            content = (markdown + '\n').encode('utf-8')
        except TextExtractionError:
            raise
        except Exception as exc:
            raise TextExtractionError('Docling could not parse the source') from exc
        headings = tuple(line.lstrip('#').strip() for line in markdown.splitlines()
                         if line.startswith('#') and line.lstrip('#').startswith(' '))
        return ParseResult(content, source.sha256, hashlib.sha256(content).hexdigest(),
                           'docling', version, fingerprint, effective_options=tuple(sorted(options.items())),
                           headings=headings, limitations=limitations)
