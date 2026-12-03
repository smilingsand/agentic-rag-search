"""Read-only corpus assembly followed by an explicitly enabled index build."""

import json
from pathlib import PurePosixPath, PureWindowsPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentic_rag.classification.models import Classifier, DocumentId, Entity, SourceHash, TagIds, validate_classification
from agentic_rag.classification.pipeline import PipelineError, input_path, read_manifest
from agentic_rag.classification.taxonomy import load_taxonomy
from agentic_rag.config import Settings
from agentic_rag.ingestion.manifest import file_sha256


class IndexingError(Exception):
    """Fixed diagnostic code, never external body or authentication data."""


class IndexDocument(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, hide_input_in_errors=True)
    document_id: DocumentId
    title: str = Field(min_length=1)
    source_type: Literal['html', 'pdf']
    source_sha256: SourceHash
    source_path: str
    markdown_path: str
    markdown_sha256: SourceHash
    body: str = Field(min_length=1)
    body_transform_version: Literal['raw-markdown-v1'] = 'raw-markdown-v1'
    summary: str = Field(min_length=1)
    selected_tag_ids: TagIds
    expanded_tag_ids: TagIds
    entities: list[Entity]
    search_hints: list[str]
    taxonomy_version: str = Field(min_length=1)
    classification_source: Classifier
    review_status: Literal['pending', 'approved', 'rejected']
    review_flags: list[str]
    outgoing_document_ids: list[DocumentId]
    outgoing_link_count: int = Field(ge=0)

    @field_validator('source_path', 'markdown_path')
    @classmethod
    def relative_path(cls, value):
        path = PurePosixPath(value)
        if (not value or path.is_absolute() or PureWindowsPath(value).drive
                or '\\' in value or '..' in path.parts):
            raise ValueError('Project relative path required')
        return value

    @field_validator('body', 'title', 'summary')
    @classmethod
    def nonblank(cls, value):
        if not value.strip() or '\x00' in value:
            raise ValueError('Empty or damaged text')
        return value


def prepare_corpus(settings: Settings, *, expected_count=16) -> list[IndexDocument]:
    """Fail the complete preflight before any client is constructed or index touched."""
    try:
        manifest_path = settings.output_dir / 'ingestion/tangerine/documents.json'
        manifest_digest = file_sha256(manifest_path)
        sources = read_manifest(settings)
        if len(sources) != expected_count:
            raise IndexingError('CORPUS_COUNT_MISMATCH')
        taxonomy_path = settings.project_root / 'src/agentic_rag/_legacy_data/tangerine/taxonomy.yaml'
        taxonomy_digest = file_sha256(taxonomy_path)
        taxonomy = load_taxonomy(settings=settings)
        links_path = settings.output_dir / 'ingestion/tangerine/document_links.json'
        links_digest = file_sha256(links_path)
        links = json.loads(links_path.read_text(encoding='utf-8'))
        if not isinstance(links, list):
            raise IndexingError('LINKS_INVALID')
        ids = {source['document_id'] for source in sources}
        outgoing = {doc_id: [] for doc_id in ids}
        for link in links:
            if not isinstance(link, dict) or link.get('source_document_id') not in ids:
                raise IndexingError('LINKS_INVALID')
            target = link.get('target_document_id')
            if target is not None:
                if target not in ids:
                    raise IndexingError('LINK_TARGET_INVALID')
                outgoing[link['source_document_id']].append(target)
        result, snapshots = [], {manifest_path: manifest_digest, links_path: links_digest,
                                 taxonomy_path: taxonomy_digest}

        def remember(path):
            snapshots[path] = file_sha256(path)
            return snapshots[path]

        for source in sources:
            original = input_path(source['source_project_path'], settings,
                                  (settings.source_web_dir, settings.source_pdf_dir))
            if remember(original) != source['sha256']:
                raise IndexingError('SOURCE_HASH_CHANGED')
            markdown_raw = source['artifacts'].get('markdown')
            markdown = input_path(markdown_raw, settings, (settings.output_dir / 'docling',))
            digest = remember(markdown)
            expected = source.get('artifact_metadata', {}).get('markdown', {}).get('sha256')
            if expected is not None and digest != expected:
                raise IndexingError('MARKDOWN_HASH_CHANGED')
            # Decode bytes directly: preserve original line endings and full content.
            body = markdown.read_bytes().decode('utf-8-sig')
            classification_path = input_path(
                (settings.output_dir / 'classification/tangerine' / (source['document_id'] + '.json'))
                .relative_to(settings.project_root).as_posix(), settings,
                (settings.output_dir / 'classification/tangerine',))
            remember(classification_path)
            classification = validate_classification(classification_path.read_text(encoding='utf-8'),
                                                       taxonomy, manifest_record=source)
            linked = outgoing[source['document_id']]
            result.append(IndexDocument(
                document_id=source['document_id'], title=classification.title,
                source_type=source['source_format'], source_sha256=source['sha256'],
                source_path=source['source_project_path'], markdown_path=markdown_raw,
                markdown_sha256=digest, body=body, summary=classification.summary,
                selected_tag_ids=classification.classification.selected_tag_ids,
                expanded_tag_ids=classification.classification.expanded_tag_ids,
                entities=classification.entities, search_hints=classification.search_hints,
                taxonomy_version=classification.taxonomy_version, classification_source=classification.classifier,
                review_status=classification.review.status, review_flags=classification.review.flags,
                outgoing_document_ids=sorted(set(linked)), outgoing_link_count=len(linked)))
        if any(file_sha256(path) != digest for path, digest in snapshots.items()):
            raise IndexingError('INPUT_CHANGED_DURING_PREFLIGHT')
        return result
    except IndexingError:
        raise
    except PipelineError as exc:
        raise IndexingError(exc.code) from None
    except (ValueError, OSError, TypeError, KeyError):
        raise IndexingError('CORPUS_VALIDATION_FAILED') from None


def build_index(settings: Settings, *, execute=False, index=None, client_factory=None) -> dict:
    from .opensearch import OpenSearchClient, safe_index

    name = safe_index(settings.opensearch_document_index if index is None else index)
    documents = prepare_corpus(settings)
    report = dict(mode='execute' if execute else 'dry_run', index=name, total=len(documents),
                  indexed=0, updated=0, skipped=0, failed=0, documents=[])
    if not execute:
        report['documents'] = [dict(document_id=doc.document_id, status='validated',
                                   source_sha256=doc.source_sha256, body_characters=len(doc.body)) for doc in documents]
        return report
    factory = client_factory or OpenSearchClient
    with factory(settings, index=name) as client:
        report['instance'] = client.verify_instance()
        client.ensure_index()
        # Refuse stale extra IDs; A3.1 never deletes records automatically.
        client.check_document_ids({doc.document_id for doc in documents})
        for document in documents:
            try:
                status = client.put_document(document)
                report[status] += 1
                report['documents'].append(dict(document_id=document.document_id, status=status))
            except IndexingError as exc:
                report['failed'] += 1
                report['documents'].append(dict(document_id=document.document_id, status='failed', error=str(exc)))
        try:
            client.refresh()
            report['actual_count'] = client.count()
            report['consistent'] = report['failed'] == 0 and report['actual_count'] == len(documents)
        except IndexingError as exc:
            report.update(consistent=False, verification_error=str(exc))
    return report
