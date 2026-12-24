"""Local C-document parsing and registration through the M1 persistence API."""
from dataclasses import dataclass
import hashlib
import json
import re

from agentic_rag.domain.contracts import Document, ProcessingRevision, VersionRef
from .c_text import TextExtractionError, extract_markdown
from .persistence import PersistenceInputError


@dataclass(frozen=True)
class ParsedDocument:
    markdown: bytes
    processor: str = 'c-text'
    processor_version: str = '1'


def parse_document(source: bytes, extension: str) -> ParsedDocument:
    markdown = extract_markdown(source, extension)
    if not markdown.strip():
        raise TextExtractionError('Document contains no extractable text')
    # DOCX extraction gained headings and content controls in version 2.
    return ParsedDocument(markdown=markdown, processor_version='2' if extension.lower().lstrip('.') == 'docx' else '1')


def _identity(prefix, *parts):
    payload = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return prefix + hashlib.sha256(payload).hexdigest()


def register_c_document(persistence, *, document: Document, version_id: str, revision_id: str,
                        source: bytes, extension: str, create_kb=None, previous_version_id=None):
    """Parse before any writes, then use M1's immutable whole-document intake.

    Document, version and revision IDs are explicit application identities. Asset
    and Unit IDs are scoped stable retry keys, never inferred from a filename.
    The ID hashes explicit KB/Document/Version/Revision identities, not source
    bytes or processor version. M1 makes the latter immutable behind those
    identities and rejects conflicting retries. A changed source or processor
    requires a new Version or Revision, respectively.
    """
    document = Document.model_validate(document.model_dump())
    ref = VersionRef(kb_id=document.kb_id, document_id=document.document_id, version_id=version_id)
    parsed = parse_document(source, extension)
    revision = ProcessingRevision(version=ref, revision_id=revision_id,
                                  processor=parsed.processor, processor_version=parsed.processor_version)
    parts = (ref.kb_id, ref.document_id, ref.version_id, revision_id)
    return persistence.register_document_with_derived(
        document, version_id, source, revision=revision, asset_id=_identity('c-asset-', *parts),
        kind='markdown', derived=parsed.markdown, unit_id=_identity('c-unit-', *parts),
        create_kb=create_kb, previous_version_id=previous_version_id)


def register_parsed_document(persistence, *, document, source: bytes, parsed, create_kb=None,
                             previous_version_id=None, enforce_c_source_identity=False,
                             version_id=None, enforce_version_head=False, expected_version_head=None,
                             enforce_c_name_identity=False):
    """Register an explicitly identified parser result through M1.

    This administrative primitive deliberately performs no locator mapping or
    move resolution; callers must establish Document identity beforehand.
    """
    document = _model_for_parsed_document(document)
    revision = parsed_revision(document.kb_id, document.document_id, source, parsed, version_id=version_id)
    ref = revision.version
    version_id = ref.version_id
    revision_id = revision.revision_id
    parts = (ref.kb_id, ref.document_id, ref.version_id, revision_id)
    return persistence.register_document_with_derived(
        document, version_id, source, revision=revision, asset_id=_identity('c-asset-', *parts),
        kind='markdown', derived=parsed.markdown, unit_id=_identity('c-unit-', *parts),
        create_kb=create_kb, previous_version_id=previous_version_id,
        enforce_c_source_identity=enforce_c_source_identity, enforce_version_head=enforce_version_head,
        expected_version_head=expected_version_head, enforce_c_name_identity=enforce_c_name_identity)


def parsed_revision(kb_id, document_id, source, parsed, *, version_id=None):
    """Validate exact parser output and derive its immutable processing identity."""
    from .parsers import ParseResult
    if not isinstance(parsed, ParseResult) or type(source) is not bytes:
        raise PersistenceInputError('Immutable source and typed parse result required')
    if (parsed.source_sha256 != hashlib.sha256(source).hexdigest()
            or type(parsed.markdown) is not bytes
            or parsed.output_sha256 != hashlib.sha256(parsed.markdown).hexdigest()
            or not parsed.markdown.strip() or parsed.quality != 'text_extracted'):
        raise PersistenceInputError('Parsed result does not match immutable bytes')
    if not all(isinstance(x, str) and x and not any(c.isspace() for c in x)
               for x in (parsed.processor, parsed.processor_version, parsed.config_fingerprint)):
        raise PersistenceInputError('Parser identity/configuration is invalid')
    if not re.fullmatch(r'[0-9a-f]{64}', parsed.config_fingerprint):
        raise PersistenceInputError('Parser configuration fingerprint must be SHA-256')
    try:
        parsed.markdown.decode('utf-8')
    except UnicodeDecodeError:
        raise PersistenceInputError('Derived Markdown must be UTF-8') from None
    revision_id = _identity('r-', parsed.processor, parsed.processor_version, parsed.config_fingerprint)
    ref = VersionRef(kb_id=kb_id, document_id=document_id, version_id=version_id or 'v-' + parsed.source_sha256)
    return ProcessingRevision(version=ref, revision_id=revision_id,
                              processor=parsed.processor, processor_version=parsed.processor_version)


def _model_for_parsed_document(document):
    return Document.model_validate(document.model_dump() if isinstance(document, Document) else document)
