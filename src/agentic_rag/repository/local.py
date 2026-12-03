"""Lazy A1-backed access; original sources and authoritative hashes stay primary."""
import hashlib
from typing import Literal

from pydantic import TypeAdapter

from agentic_rag.classification.models import DocumentId, SourceHash, validate_classification
from agentic_rag.classification.taxonomy import load_taxonomy
from agentic_rag.config import Settings
from agentic_rag.ingestion.manifest import file_sha256
from agentic_rag.ingestion.registry import ManifestError, read_manifest
from .errors import RepositoryError
from .models import (AssetAvailability, AssetIntegrity, DocumentRecord, DocumentReference,
                     MarkdownContent, IntegrityReport, DocumentPosition, EvidenceReference, _EVIDENCE_TOKEN)
from .paths import AssetPaths, relative_asset

_ID=TypeAdapter(DocumentId)
_HASH=TypeAdapter(SourceHash)
_MISSING={'source':'SOURCE_MISSING','markdown':'MARKDOWN_MISSING','docling_json':'ARTIFACT_MISSING'}


class LocalFileDocumentRepository:
    def __init__(self, settings: Settings, *, max_markdown_bytes: int=8*1024*1024):
        if type(max_markdown_bytes) is not int or max_markdown_bytes<1:
            raise ValueError('Positive Markdown byte limit required')
        self.settings=settings
        self.max_markdown_bytes=max_markdown_bytes
        try:
            self.paths=AssetPaths(settings)
            manifest=settings.output_dir/'ingestion/tangerine/documents.json'
            if not manifest.resolve().is_relative_to(settings.output_dir.resolve()/'ingestion/tangerine'):
                raise ValueError
            records=read_manifest(settings)
            self._records={row['document_id']:row for row in records}
            for row in records:
                self._validate_registration(row)
        except RepositoryError:
            raise
        except (OSError,ValueError,TypeError,KeyError,RuntimeError,ManifestError):
            raise RepositoryError('MANIFEST_INVALID') from None

    def _validate_registration(self, row):
        doc_id=row['document_id']
        if row['source_format'] not in ('html','pdf') or not isinstance(row['title'],str) or not row['title'].strip():
            raise ValueError
        source=relative_asset(row['source_path'])
        folder='pages' if row['source_format']=='html' else 'documents'
        if (len(source.parts)!=2 or source.parts[0]!=folder or source.suffix!='.'+row['source_format']
                or row['source_project_path']!=(self.paths.prefixes['source']/source).as_posix()):
            raise RepositoryError('DOCUMENT_PATH_INVALID',document_id=doc_id,asset='source')
        self.paths.resolve(row['source_project_path'],'source',doc_id)
        for kind,suffix in [('markdown','.md'),('docling_json','.json')]:
            raw=row['artifacts'].get(kind)
            if raw is not None:
                expected=(self.paths.prefixes[kind]/source.with_suffix(suffix)).as_posix()
                if raw!=expected:
                    raise RepositoryError('DOCUMENT_PATH_INVALID',document_id=doc_id,asset=kind)
                self.paths.resolve(raw,kind,doc_id)
            expected_hash=row['artifact_metadata'].get(kind,{}).get('sha256')
            if expected_hash is not None:_HASH.validate_python(expected_hash)
        # Validate returned provenance without interpreting it as an instruction.
        self._reference(row)
        if row.get('original_url') is not None and not isinstance(row['original_url'],str):raise ValueError
        if row.get('size_bytes') is not None and (type(row['size_bytes']) is not int or row['size_bytes']<0):raise ValueError

    @property
    def registered_count(self) -> int:
        return len(self._records)

    def _lookup(self, document_id):
        try:
            _ID.validate_python(document_id)
        except ValueError:
            raise RepositoryError('DOCUMENT_NOT_FOUND') from None
        if document_id not in self._records:
            raise RepositoryError('DOCUMENT_NOT_FOUND',document_id=document_id)
        return self._records[document_id]

    def _reference(self, row):
        return DocumentReference(document_id=row['document_id'],title=row['title'],source_type=row['source_format'],
            source_path=row['source_project_path'],markdown_path=row['artifacts'].get('markdown'),source_sha256=row['sha256'].lower())

    def _raw(self, row, kind):
        return row['source_project_path'] if kind=='source' else row['artifacts'].get(kind)

    def _expected(self, row, kind):
        value=row['sha256'] if kind=='source' else row['artifact_metadata'].get(kind,{}).get('sha256')
        return value.lower() if value is not None else None

    def _asset(self, row, kind, *, content):
        expected=self._expected(row,kind)
        raw=self._raw(row,kind)
        if raw is None:return AssetIntegrity(status='not_registered',expected_sha256=expected,error_code=_MISSING[kind])
        try:
            path=self.paths.resolve(raw,kind,row['document_id'])
            if not path.is_file():
                return AssetIntegrity(status='missing',expected_sha256=expected,error_code=_MISSING[kind])
            if not content:return AssetIntegrity(status='metadata_only',expected_sha256=expected)
            actual=file_sha256(path)
            return AssetIntegrity(status='not_available' if expected is None else 'verified' if actual==expected else 'mismatch',
                expected_sha256=expected,actual_sha256=actual,error_code='INTEGRITY_MISMATCH' if expected and actual!=expected else None)
        except RepositoryError:
            return AssetIntegrity(status='path_invalid',expected_sha256=expected,error_code='DOCUMENT_PATH_INVALID')
        except OSError:
            return AssetIntegrity(status='unreadable',expected_sha256=expected,error_code='DOCUMENT_READ_ERROR')

    def _classification(self, row):
        logical=(self.paths.prefixes['classification']/(row['document_id']+'.json')).as_posix()
        try:
            path=self.paths.resolve(logical,'classification',row['document_id'])
            if not path.is_file():return 'missing',None
            # Existing A2 validation is reused; no generation/client/LLM import.
            taxonomy=load_taxonomy(settings=self.settings)
            return 'available',validate_classification(path.read_text(encoding='utf-8'),taxonomy,manifest_record=row)
        except RepositoryError:return 'path_invalid',None
        except OSError:return 'unreadable',None
        except (ValueError,TypeError):return 'invalid',None

    def get_document(self, document_id: str) -> DocumentRecord:
        row=self._lookup(document_id)
        availability={}
        for kind in ('source','markdown','docling_json'):
            raw=self._raw(row,kind)
            path=self.paths.resolve(raw,kind,document_id) if raw is not None else None
            availability[kind]=AssetAvailability(status='not_registered' if path is None else 'available' if path.is_file() else 'missing',
                                                 expected_sha256=self._expected(row,kind))
        status,classification=self._classification(row)
        return DocumentRecord(document_reference=self._reference(row),original_url=row.get('original_url'),
            source_size_bytes=row.get('size_bytes'),artifact_availability=availability,
            classification_status=status,classification_metadata=classification)

    def list_documents(self) -> list[DocumentRecord]:
        return [self.get_document(doc_id) for doc_id in self._records]

    def verify_document(self, document_id: str, *, level: Literal['metadata','content']='content') -> IntegrityReport:
        if level not in ('metadata','content'):raise ValueError('Verification level must be metadata or content')
        row=self._lookup(document_id)
        assets={kind:self._asset(row,kind,content=level=='content') for kind in ('source','markdown','docling_json')}
        failed=any(a.status in ('missing','mismatch','path_invalid','unreadable') for a in assets.values()) or assets['markdown'].status=='not_registered'
        status='failed' if failed else 'incomplete' if any(a.status=='not_available' for a in assets.values()) else 'metadata_only' if level=='metadata' else 'verified'
        return IntegrityReport(document_id=document_id,level=level,status=status,assets=assets)

    def get_markdown(self, document_id: str) -> MarkdownContent:
        row=self._lookup(document_id)
        source=self._asset(row,'source',content=True)
        if source.status!='verified':
            raise RepositoryError(source.error_code or 'INTEGRITY_MISMATCH',document_id=document_id,asset='source')
        raw=self._raw(row,'markdown')
        if raw is None:raise RepositoryError('MARKDOWN_MISSING',document_id=document_id,asset='markdown')
        path=self.paths.resolve(raw,'markdown',document_id)
        try:
            with path.open('rb') as stream:
                data=stream.read(self.max_markdown_bytes+1)
        except FileNotFoundError:
            raise RepositoryError('MARKDOWN_MISSING',document_id=document_id,asset='markdown') from None
        except OSError:
            raise RepositoryError('DOCUMENT_READ_ERROR',document_id=document_id,asset='markdown') from None
        if len(data)>self.max_markdown_bytes:
            raise RepositoryError('DOCUMENT_TOO_LARGE',document_id=document_id,asset='markdown')
        # Hash the SAME bytes returned, avoiding a separate hash-then-read race.
        actual=hashlib.sha256(data).hexdigest()
        expected=self._expected(row,'markdown')
        if expected is not None and actual!=expected:
            raise RepositoryError('INTEGRITY_MISMATCH',document_id=document_id,asset='markdown')
        try:
            text=data.decode('utf-8-sig')
            if '\x00' in text:raise ValueError
        except (UnicodeError,ValueError):
            raise RepositoryError('DOCUMENT_READ_ERROR',document_id=document_id,asset='markdown') from None
        return MarkdownContent(document_reference=self._reference(row),text=text,line_count=len(text.splitlines()),
            artifact_sha256=actual,markdown_integrity='verified' if expected else 'not_available')

    def create_evidence(self, position: DocumentPosition) -> EvidenceReference:
        if not isinstance(position,DocumentPosition):
            raise RepositoryError('INVALID_DOCUMENT_POSITION')
        try:
            # Revalidate even model_copy/model_construct instances: those APIs
            # can bypass the position schema despite a frozen model.
            position=DocumentPosition.model_validate({name:getattr(position,name) for name in DocumentPosition.model_fields})
        except (ValueError,TypeError,AttributeError):
            raise RepositoryError('INVALID_DOCUMENT_POSITION') from None
        if position.location_type!='line_range':
            raise RepositoryError('INVALID_DOCUMENT_POSITION',document_id=position.document_id)
        content=self.get_markdown(position.document_id)
        if position.end_line>content.line_count:
            raise RepositoryError('INVALID_DOCUMENT_POSITION',document_id=position.document_id)
        if content.markdown_integrity!='verified':
            raise RepositoryError('CHECKSUM_NOT_AVAILABLE',document_id=position.document_id,asset='markdown')
        excerpt='\n'.join(content.text.splitlines()[position.start_line-1:position.end_line])
        return EvidenceReference.model_validate(dict(document_reference=content.document_reference,position=position,
            artifact_sha256=content.artifact_sha256,excerpt=excerpt),context={'verified_evidence':_EVIDENCE_TOKEN})
