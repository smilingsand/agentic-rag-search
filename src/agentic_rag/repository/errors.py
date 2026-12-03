"""Stable safe errors: never echo paths, content or caller-supplied diagnostics."""
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict

MESSAGES = {
    'DOCUMENT_NOT_FOUND': 'Document ID is not registered.',
    'MANIFEST_INVALID': 'The document registry is invalid or unavailable.',
    'DOCUMENT_PATH_INVALID': 'A registered asset is outside the permitted boundary or type.',
    'SOURCE_MISSING': 'The registered source file is missing.',
    'MARKDOWN_MISSING': 'The registered Markdown artifact is missing.',
    'ARTIFACT_MISSING': 'A registered derived artifact is missing.',
    'INTEGRITY_MISMATCH': 'Content does not match the recorded checksum.',
    'CHECKSUM_NOT_AVAILABLE': 'An authoritative artifact checksum is unavailable.',
    'DOCUMENT_READ_ERROR': 'A registered document asset could not be read.',
    'DOCUMENT_TOO_LARGE': 'The Markdown exceeds the configured read limit; no partial content returned.',
    'INVALID_DOCUMENT_POSITION': 'The requested document position is invalid or unsupported.',
}


class ErrorDetail(BaseModel):
    model_config = ConfigDict(frozen=True, extra='forbid')
    code: str
    message: str
    document_id: str | None = None
    asset: Literal['source','markdown','docling_json','classification'] | None = None


class RepositoryError(Exception):
    def __init__(self, code, *, document_id=None, asset=None):
        safe_id = document_id if isinstance(document_id,str) and re.fullmatch(r'doc_[0-9a-f]{20}',document_id) else None
        self.detail = ErrorDetail(code=code, message=MESSAGES[code], document_id=safe_id, asset=asset)
        self.code = code
        super().__init__(self.detail.message)

    def to_dict(self):
        return self.detail.model_dump(mode='json')
