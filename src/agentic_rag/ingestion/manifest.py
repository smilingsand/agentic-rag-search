"""Deterministic Tangerine inventory using existing artifacts only."""

from collections import Counter
import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import uuid

from agentic_rag.config import Settings
from .links import extract_links, original_url

SOURCE_FOLDERS = {'html': 'pages', 'pdf': 'documents'}
OUTPUT_NAMES = ('documents.json', 'document_links.json', 'documents.csv', 'manifest_report.json')
EXPECTED = dict(documents_total=16, html=9, pdf=7, artifacts_complete=16,
                links_total=551, links_to_indexed_documents=35, distinct_internal_target_documents=9)


def file_sha256(path: Path) -> str:
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def project_path(path: Path, root: Path) -> str:
    """Keep logical symlink entries; configured external paths use relative '..'."""
    return Path(os.path.relpath(path, root)).as_posix()


def document_id(source_path: str) -> str:
    # Unchanged from legacy: do not replace with a content hash or absolute path.
    return 'doc_' + hashlib.sha256(source_path.encode('utf-8')).hexdigest()[:20]


@dataclass
class Manifest:
    documents: list[dict]
    links: list[dict]
    report: dict

    def stable_data(self):
        return self.documents, self.links, {k: v for k, v in self.report.items() if k != 'generated_at_utc'}


def build_manifest(settings: Settings) -> Manifest:
    root = settings.project_root
    dataset = settings.source_web_dir / 'Tangerine'
    parsed_root = settings.output_dir / 'docling' / 'tangerine'
    if not dataset.is_dir():
        raise ValueError('Tangerine source directory does not exist')
    documents, links, issues = [], [], []
    for kind, folder in SOURCE_FOLDERS.items():
        origin = dataset / folder
        if not origin.is_dir():
            issues.append(dict(code='MISSING_SOURCE_DIRECTORY', path=project_path(origin, root)))
            continue
        # Preserve the legacy dataset selection; never include sibling copies or B.
        for path in sorted(origin.glob('*.' + kind)):
            if not path.is_file():
                continue
            if not path.resolve().is_relative_to(dataset.resolve()):
                issues.append(dict(code='SOURCE_OUTSIDE_DATASET', path=project_path(path, root)))
                continue
            source_rel = path.relative_to(dataset).as_posix()
            artifacts, artifact_metadata = {}, {}
            valid = True
            for label, suffix in (('markdown', '.md'), ('docling_json', '.json')):
                artifact = parsed_root / folder / (path.stem + suffix)
                exists = artifact.is_file()
                artifacts[label] = project_path(artifact, root) if exists else None
                if not exists:
                    valid = False
                    issues.append(dict(code='MISSING_ARTIFACT', path=project_path(artifact, root)))
                    continue
                if not artifact.resolve().is_relative_to(parsed_root.resolve()):
                    valid = False
                    issues.append(dict(code='ARTIFACT_OUTSIDE_PARSED_ROOT', path=project_path(artifact, root)))
                    artifacts[label] = None
                    continue
                artifact_metadata[label] = dict(sha256=file_sha256(artifact), size_bytes=artifact.stat().st_size)
                try:
                    if suffix == '.json':
                        data = json.loads(artifact.read_text(encoding='utf-8-sig'))
                        if not isinstance(data, dict) or data.get('schema_name') != 'DoclingDocument':
                            raise ValueError
                        origin_data = data.get('origin')
                        if not isinstance(origin_data, dict) or origin_data.get('filename') != path.name:
                            raise ValueError
                        artifact_metadata[label].update(schema_name=data['schema_name'],
                                                        version=data.get('version'), origin=origin_data)
                    elif not artifact.read_text(encoding='utf-8-sig').strip():
                        raise ValueError
                except (ValueError, UnicodeError):
                    valid = False
                    issues.append(dict(code='INVALID_ARTIFACT_OR_ORIGIN', path=project_path(artifact, root)))
            record = dict(
                document_id=document_id(source_rel), source_path=source_rel,
                source_project_path=project_path(path, root), source_format=kind,
                title=path.stem, original_url=original_url(path) if kind == 'html' else None,
                sha256=file_sha256(path), size_bytes=path.stat().st_size,
                source_mtime_utc=datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(timespec='seconds'),
                artifacts=artifacts, artifact_metadata=artifact_metadata,
                artifact_status='COMPLETE' if valid else 'INCOMPLETE', tags=[], summary=None,
            )
            documents.append(record)
    path_to_id = {doc['source_path']: doc['document_id'] for doc in documents}
    for doc in documents:
        if doc['source_format'] != 'html':
            continue
        for ordinal, link in enumerate(extract_links(dataset / doc['source_path'], dataset), 1):
            link['source_document_id'] = doc['document_id']
            link['target_document_id'] = path_to_id.get(link['target_file'])
            key = json.dumps([link['source_file'], link['href'], link['anchor_text']], ensure_ascii=False)
            link['link_id'] = 'link_' + hashlib.sha256(key.encode()).hexdigest()[:20]
            # Keep legacy link_id, including its repeated occurrences; distinguish
            # each occurrence for consumers that need a unique row identifier.
            link['source_link_ordinal'] = ordinal
            links.append(link)

    audit_path = parsed_root / 'pages' / 'html_links.json'
    previous = None
    if audit_path.is_file():
        try:
            previous = json.loads(audit_path.read_text(encoding='utf-8-sig'))
            required = ('source_file', 'href', 'anchor_text', 'target_file')
            if not isinstance(previous, list) or any(
                not isinstance(x, dict) or any(k not in x or (x[k] is not None and not isinstance(x[k], str)) for k in required)
                for x in previous
            ):
                raise ValueError
        except (ValueError, UnicodeError):
            previous = None
            issues.append(dict(code='INVALID_PREVIOUS_LINK_EXPORT', path=project_path(audit_path, root)))

    def counts(rows):
        return Counter((x['source_file'], x['href'], x['anchor_text'], x['target_file'] or '') for x in rows)

    current_keys = counts(links)
    old_keys = counts(previous) if previous is not None else None
    report = dict(
        schema_version='1.0', generated_at_utc=datetime.now(timezone.utc).isoformat(),
        dataset_root=project_path(dataset, root), parsed_root=project_path(parsed_root, root),
        documents_total=len(documents), by_type=dict(Counter(d['source_format'] for d in documents)),
        artifacts_complete=sum(d['artifact_status'] == 'COMPLETE' for d in documents),
        missing_artifacts=[d['source_path'] for d in documents if d['artifact_status'] != 'COMPLETE'],
        links_total=len(links), link_status_counts=dict(Counter(x['link_status'] for x in links)),
        links_to_indexed_documents=sum(x['target_document_id'] is not None for x in links),
        distinct_internal_target_documents=len({x['target_document_id'] for x in links if x['target_document_id']}),
        duplicate_document_ids=len(documents) - len({d['document_id'] for d in documents}),
        duplicate_document_paths=len(documents) - len(path_to_id),
        repeated_link_occurrences=len(links) - len({x['link_id'] for x in links}),
        previous_link_export_found=audit_path.is_file(),
        previous_link_export_count=len(previous) if previous is not None else None,
        links_only_in_current_extraction=sum((current_keys - old_keys).values()) if old_keys is not None else None,
        links_only_in_previous_export=sum((old_keys - current_keys).values()) if old_keys is not None else None,
        issues=issues,
        notes=[
            'source_path and link source_file/target_file are dataset-relative; source_project_path and artifacts are project-relative.',
            'Document and link IDs retain the legacy algorithms; repeated anchor occurrences are retained.',
            'Artifact origin filename/schema and hashes were checked; content fidelity and historical parser options are not inferred.',
            'Remote links are recorded only; no network or document conversion is performed.',
        ],
    )
    actual = {**report, **report['by_type']}
    report['baseline_comparison'] = {key: dict(expected=expected, actual=actual.get(key, 0), matches=actual.get(key, 0) == expected)
                                     for key, expected in EXPECTED.items()}
    report['validation_passed'] = (
        all(x['matches'] for x in report['baseline_comparison'].values()) and not issues
        and report['duplicate_document_ids'] == report['duplicate_document_paths'] == 0
        and report['links_only_in_current_extraction'] in (None, 0)
        and report['links_only_in_previous_export'] in (None, 0)
    )
    return Manifest(documents, links, report)


def write_manifest(manifest: Manifest, settings: Settings) -> Path:
    """Back up existing canonical outputs, then replace files individually.

    manifest_report.json is the final completion marker, not a multi-file transaction.
    Source files and parsed artifacts are never writable outputs.
    """
    output = settings.output_dir / 'ingestion' / 'tangerine'
    resolved = output.resolve()
    protected = (settings.source_web_dir.resolve(), settings.source_pdf_dir.resolve(),
                 (settings.output_dir / 'docling').resolve())
    if any(resolved.is_relative_to(path) or path.is_relative_to(resolved) for path in protected):
        raise ValueError('Manifest output overlaps protected input paths')
    output.mkdir(parents=True, exist_ok=True)
    if any((output / name).is_symlink() for name in OUTPUT_NAMES):
        raise ValueError('Refusing symlinked output files')
    existing = [output / name for name in OUTPUT_NAMES if (output / name).exists()]
    if existing:
        backup = output / 'backups' / (datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid.uuid4().hex[:8])
        if not backup.resolve().is_relative_to(resolved):
            raise ValueError('Backup directory escapes manifest output')
        backup.mkdir(parents=True)
        for path in existing:
            shutil.copy2(path, backup / path.name)
    stream = io.StringIO(newline='')
    fields = ['document_id', 'source_path', 'source_project_path', 'source_format', 'title', 'original_url',
              'sha256', 'size_bytes', 'markdown', 'docling_json', 'artifact_status']
    writer = csv.DictWriter(stream, fieldnames=fields)
    writer.writeheader()
    for doc in manifest.documents:
        writer.writerow({**{k: doc[k] for k in fields if k not in ('markdown', 'docling_json')}, **doc['artifacts']})
    payloads = {
        'documents.json': json.dumps(manifest.documents, ensure_ascii=False, indent=2).encode('utf-8'),
        'document_links.json': json.dumps(manifest.links, ensure_ascii=False, indent=2).encode('utf-8'),
        'documents.csv': stream.getvalue().encode('utf-8-sig'),
        'manifest_report.json': json.dumps(manifest.report, ensure_ascii=False, indent=2).encode('utf-8'),
    }
    for name, content in payloads.items():
        temporary = output / ('.' + name + '.' + uuid.uuid4().hex + '.tmp')
        try:
            temporary.write_bytes(content)
            temporary.replace(output / name)
        finally:
            temporary.unlink(missing_ok=True)
    return output
