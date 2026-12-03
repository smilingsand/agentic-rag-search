"""Conservative source-identity audit for existing M1 Document rows.

This is not a reservation, locator history, move API or permission to write.
Callers must not use this read-only audit as a batch-apply authorization.
"""
import unicodedata
from urllib.parse import unquote

from agentic_rag.domain.contracts import Document
from agentic_rag.registry import RegistryConflict
from .persistence import _location, PersistenceInputError


def _key(locator):
    # Conservative Windows-local collision check, including escaped legacy data.
    return unicodedata.normalize('NFC', unquote(locator)).casefold()


def audit_source_identity(repo, document: Document) -> str:
    """Check one proposed C source in the caller's active Registry transaction.

    Existing documents map identity to their original locator. Unknown IDs
    can be reported as candidates, never automatically reserved. Renames and
    ambiguous legacy rows are rejected. The check is deliberately stricter
    than M1 and must be repeated inside any future final write transaction.
    """
    if not repo._db.in_transaction:
        raise RuntimeError('Identity audit requires an active Registry transaction')
    document = Document.model_validate(document.model_dump())
    if _location(document.source_locator) or '%' in document.source_locator:
        raise PersistenceInputError('Expected unescaped collection-relative C source locator')
    from agentic_rag.registry.withdrawals import assert_available
    assert_available(repo._db, document.kb_id, document.document_id)
    candidates = repo.list_effective_documents(document.kb_id)
    matching_id = [d for d in candidates if d.document_id == document.document_id]
    matching_locator = [d for d in candidates if _key(d.source_locator) == _key(document.source_locator)]
    if any(d.document_id != document.document_id for d in matching_locator):
        raise RegistryConflict('Source locator is already owned by another Document')
    if matching_id and matching_id[0] != document:
        raise RegistryConflict('Document identity has different source metadata; explicit move required')
    return 'existing' if matching_id else 'unbound'
