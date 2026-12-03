"""Pure A1 registry reader, extracted unchanged from classification.pipeline."""
import json

from pydantic import BaseModel, ConfigDict, Field

from agentic_rag.classification.models import DocumentId, SourceHash
from agentic_rag.config import Settings


class SourceRecord(BaseModel):
    model_config = ConfigDict(extra='allow', hide_input_in_errors=True)
    document_id: DocumentId
    sha256: SourceHash
    source_project_path: str
    artifacts: dict[str, str | None]
    artifact_metadata: dict[str, dict] = Field(default_factory=dict)


class ManifestError(ValueError):
    pass


def read_manifest(settings: Settings) -> list[dict]:
    try:
        data = json.loads((settings.output_dir / 'ingestion/tangerine/documents.json').read_text(encoding='utf-8'))
        if not isinstance(data, list) or not data:
            raise ValueError
        records = [SourceRecord.model_validate(item).model_dump() for item in data]
        if len({item['document_id'] for item in records}) != len(records):
            raise ValueError
        return records
    except (OSError, ValueError, TypeError):
        raise ManifestError('MANIFEST_INVALID') from None
