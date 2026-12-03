"""A1 -> Markdown -> client -> A2.1 validation -> separate experiment outputs."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path, PureWindowsPath
import shutil
import time
import uuid

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError as SchemaValidationError
from pydantic import ValidationError

from agentic_rag.config import Settings
from agentic_rag.ingestion.manifest import file_sha256
from agentic_rag.ingestion.registry import ManifestError, SourceRecord, read_manifest as read_registry
from agentic_rag.llm.config import LLMConfig
from agentic_rag.llm.errors import LLMError
from agentic_rag.llm.factory import create_llm_client
from .classifier import ClassificationError, classify_document, validate_metadata_quality
from .models import classification_json_schema, validate_classification
from .prompts import PROMPT_VERSION
from .taxonomy import load_taxonomy


class PipelineError(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def read_manifest(settings: Settings) -> list[dict]:
    try:
        return read_registry(settings)
    except ManifestError:
        raise PipelineError('MANIFEST_INVALID') from None


def input_path(raw: str | None, settings: Settings, roots: tuple[Path, ...]) -> Path:
    if not isinstance(raw, str) or not raw or Path(raw).is_absolute() or PureWindowsPath(raw).drive:
        raise PipelineError('INPUT_PATH_INVALID')
    try:
        path = (settings.project_root / raw).resolve()
        if not any(path.is_relative_to(root.resolve()) for root in roots) or not path.is_file():
            raise PipelineError('INPUT_MISSING_OR_OUTSIDE_ROOT')
        return path
    except (OSError, ValueError, RuntimeError):
        raise PipelineError('INPUT_PATH_INVALID') from None


@dataclass
class PreparedDocument:
    source: dict
    original: Path
    markdown: Path
    markdown_sha256: str
    text: str

    def check_unchanged(self):
        if file_sha256(self.original) != self.source['sha256'] or file_sha256(self.markdown) != self.markdown_sha256:
            raise PipelineError('INPUT_CHANGED_DURING_RUN')


def prepare_document(source: dict, settings: Settings, max_characters: int, *, read_text=True) -> PreparedDocument:
    original = input_path(source['source_project_path'], settings, (settings.source_web_dir, settings.source_pdf_dir))
    if file_sha256(original) != source['sha256']:
        raise PipelineError('SOURCE_HASH_CHANGED')
    markdown = input_path(source['artifacts'].get('markdown'), settings, (settings.output_dir / 'docling',))
    digest = file_sha256(markdown)
    expected = source.get('artifact_metadata', {}).get('markdown', {}).get('sha256')
    if expected is not None and digest != expected:
        raise PipelineError('MARKDOWN_HASH_CHANGED')
    text = ''
    if read_text:
        # Bounded read, never send the partial string when it exceeds the limit.
        with markdown.open(encoding='utf-8-sig') as stream:
            text = stream.read(max_characters + 1)
        if len(text) > max_characters:
            raise PipelineError('INPUT_TOO_LONG_MANUAL_REVIEW')
        if not text.strip():
            raise PipelineError('MARKDOWN_EMPTY')
    return PreparedDocument(source, original, markdown, digest, text)


def output_path(settings: Settings, path: str | Path | None, *, executing: bool) -> Path:
    if path is None:
        result = settings.output_dir / ('classification/automated/tangerine' if executing else 'classification/tangerine')
    else:
        result = Path(path)
        if not result.is_absolute():
            result = settings.project_root / result
    resolved = result.resolve()
    if executing:
        classification_root = (settings.output_dir / 'classification').resolve()
        canonical = (settings.output_dir / 'classification/tangerine').resolve()
        if (resolved == classification_root or not resolved.is_relative_to(classification_root)
                or resolved.is_relative_to(canonical) or canonical.is_relative_to(resolved)):
            raise PipelineError('PROTECTED_OUTPUT_DIRECTORY')
        for protected in (settings.source_web_dir, settings.source_pdf_dir, settings.output_dir / 'docling', settings.output_dir / 'ingestion'):
            if resolved.is_relative_to(protected.resolve()) or protected.resolve().is_relative_to(resolved):
                raise PipelineError('PROTECTED_OUTPUT_DIRECTORY')
    return result


def bounded_file(path: Path, directory: Path):
    if path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
        raise PipelineError('OUTPUT_PATH_ESCAPE')


def atomic_json(path: Path, value):
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        with temporary.open('x', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write('\n')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def document_lock(output: Path, document_id: str):
    path = output / (document_id + '.lock')
    bounded_file(path, output)
    try:
        stream = path.open('x', encoding='utf-8')
    except FileExistsError:
        raise PipelineError('DOCUMENT_LOCKED') from None
    try:
        stream.close()
        yield
    finally:
        path.unlink(missing_ok=True)


def run_pipeline(settings: Settings, *, document_id: str | None = None, all_documents=False, limit: int | None = None,
                 mode='dry_run', config: LLMConfig | None = None, output_dir=None, overwrite=False,
                 confirm_batch=False, client_factory=create_llm_client) -> dict:
    if mode not in {'dry_run', 'validate_only', 'execute'} or bool(document_id) == bool(all_documents):
        raise PipelineError('SELECTION_REQUIRED')
    if limit is not None and (not all_documents or isinstance(limit, bool) or limit < 1):
        raise PipelineError('LIMIT_INVALID')
    if mode == 'execute' and all_documents and not confirm_batch:
        raise PipelineError('BATCH_CONFIRMATION_REQUIRED')
    if mode == 'execute' and config is None:
        raise PipelineError('LLM_CONFIG_REQUIRED')
    if config is not None:
        config.require_supported()
    sources = read_manifest(settings)
    if document_id:
        sources = [source for source in sources if source['document_id'] == document_id]
        if not sources:
            raise PipelineError('DOCUMENT_NOT_FOUND')
    if limit is not None:
        sources = sources[:limit]
    taxonomy = load_taxonomy(settings=settings)
    schema = json.loads((settings.project_root / 'src/agentic_rag/_legacy_data/tangerine/classification.schema.json').read_text(encoding='utf-8'))
    if schema != classification_json_schema(taxonomy):
        raise PipelineError('SCHEMA_TAXONOMY_MISMATCH')
    validator = Draft202012Validator(schema)
    # Dry-run previews the future automatic output directory, not the legacy corpus.
    target = output_path(settings, output_dir, executing=mode != 'validate_only')
    run_id = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '-' + uuid.uuid4().hex[:8]
    report = dict(run_id=run_id, started_at_utc=datetime.now(timezone.utc).isoformat(), run_mode=mode,
                  llm=config.metadata() if config else None, prompt_version=PROMPT_VERSION,
                  taxonomy_version=taxonomy.version, documents=[], cost_usd=None)
    client = None
    taxonomy_path = settings.project_root / 'src/agentic_rag/_legacy_data/tangerine/taxonomy.yaml'
    taxonomy_hash = file_sha256(taxonomy_path)
    manifest_hash = file_sha256(settings.output_dir / 'ingestion/tangerine/documents.json')
    try:
        for source in sources:
            started, response = time.monotonic(), None
            item = dict(document_id=source['document_id'], source_sha256=source['sha256'], status='FAILED',
                        validation_passed=None, validation_scope=None, elapsed_seconds=0.0, request_elapsed_seconds=None,
                        retries=None, usage=None, error=None)
            path = target / (source['document_id'] + '.json')
            try:
                prepared = prepare_document(source, settings, config.classification.max_markdown_characters if config else 100000,
                                            read_text=mode != 'validate_only')
                bounded_file(path, target)
                if mode == 'validate_only':
                    saved = json.loads(path.read_text(encoding='utf-8'))
                    result = validate_classification(saved, taxonomy, manifest_record=source)
                    validator.validate(result.model_dump(mode='json'))
                    validate_metadata_quality(result)
                    item.update(status='VALIDATED', validation_passed=True, validation_scope='classification_and_source')
                elif path.exists() and not overwrite:
                    item.update(status='SKIPPED_EXISTING')
                elif mode == 'dry_run':
                    item.update(status='WOULD_CLASSIFY', validation_passed=True, validation_scope='input_preflight')
                else:
                    target.mkdir(parents=True, exist_ok=True)
                    with document_lock(target, source['document_id']):
                        if path.exists() and not overwrite:
                            item.update(status='SKIPPED_EXISTING')
                        else:
                            if client is None:
                                client = client_factory(config)
                            result, response = classify_document(client, config, source, prepared.text, taxonomy, validator)
                            prepared.check_unchanged()
                            if (file_sha256(taxonomy_path) != taxonomy_hash or
                                    file_sha256(settings.output_dir / 'ingestion/tangerine/documents.json') != manifest_hash):
                                raise PipelineError('CONFIG_INPUT_CHANGED_DURING_RUN')
                            value = result.model_dump(mode='json')
                            secret = config.api.api_key.get_secret_value()
                            if secret and secret in json.dumps(value, ensure_ascii=False):
                                raise LLMError('SENSITIVE_RESPONSE')
                            bounded_file(path, target)
                            output_path(settings, target, executing=True)
                            if path.exists():
                                backup = target / 'backups' / run_id
                                bounded_file(backup, target)
                                backup.mkdir(parents=True, exist_ok=True)
                                shutil.copy2(path, backup / path.name)
                            atomic_json(path, value)
                            item.update(status='SUCCESS', validation_passed=True, validation_scope='classification_and_source')
            except LLMError as exc:
                item.update(error=dict(code=exc.code, http_status=exc.http_status), retries=exc.retries, validation_passed=False)
            except (PipelineError, ClassificationError) as exc:
                response = getattr(exc, 'response', None) or response
                item.update(error=dict(code=exc.code), validation_passed=False)
            except (ValueError, OSError, ValidationError, SchemaValidationError):
                item.update(error=dict(code='LOCAL_VALIDATION_OR_IO_ERROR'), validation_passed=False)
            except Exception:
                # A provider SDK/fake may raise arbitrary text. Never publish it.
                item.update(error=dict(code='UNEXPECTED_ERROR'), validation_passed=False)
            if response is not None:
                item.update(request_elapsed_seconds=response.elapsed_seconds, retries=response.retries,
                            usage=response.usage.model_dump() if response.usage is not None else None)
            item['elapsed_seconds'] = round(time.monotonic() - started, 6)
            report['documents'].append(item)
    finally:
        if client is not None:
            client.close()
    report.update(completed_at_utc=datetime.now(timezone.utc).isoformat(),
                  failed=sum(item['status'] == 'FAILED' for item in report['documents']))
    if config:
        report = config.redact(report)
    if mode == 'execute':
        output_path(settings, target, executing=True)
        target.mkdir(parents=True, exist_ok=True)
        audit = target / 'runs' / run_id
        bounded_file(audit, target)
        audit.mkdir(parents=True)
        atomic_json(audit / 'run_report.json', report)
    return report
