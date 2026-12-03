"""Bounded read from a verified pinned Publication; not a Search/Evidence API."""
from agentic_rag.domain.contracts import KBScopeViolation
from agentic_rag.sessions.service import SessionService


def _load_unit(sessions, *, kb_id, session_id, token, document_id, unit_id):
    if type(sessions) is not SessionService:
        raise KBScopeViolation('Trusted SessionService required')
    scope = sessions.resolve_session(kb_id, session_id, token=token)
    manifest = sessions._publication._get_manifest_graph(kb_id, scope.publication_id)
    if manifest.sha256 != scope.manifest_sha256 or manifest.generation.generation_id != scope.generation_id:
        raise KBScopeViolation('Manifest differs from pinned scope')
    matches = [(entry, unit) for entry in manifest.entries for unit in entry.units
               if entry.document.document_id == document_id and unit.ref.unit_id == unit_id]
    if len(matches) != 1:
        raise KBScopeViolation('Unit is absent or ambiguous in pinned Publication')
    entry, unit = matches[0]
    if unit.kind != 'whole_document' or unit.locator != 'whole':
        raise KBScopeViolation('Only whole-document Unit reads are supported')
    sessions.store.read_asset(kb_id, entry.version.source_asset)
    data = sessions.store.read_asset(kb_id, unit.ref.content_asset)
    return scope, entry, unit, data.decode('utf-8')


def read_unit(sessions, *, kb_id, session_id, token, document_id, unit_id,
              start_line=1, max_lines=20):
    """Read a bounded excerpt, verifying the Lease before and after asset IO."""
    if type(start_line) is not int or start_line < 1 or type(max_lines) is not int or not 1 <= max_lines <= 100:
        raise ValueError('Invalid bounded line range')
    scope, entry, unit, text = _load_unit(sessions, kb_id=kb_id, session_id=session_id,
        token=token, document_id=document_id, unit_id=unit_id)
    lines = text.splitlines()
    if start_line > len(lines):
        raise ValueError('Start line outside content')
    excerpt = '\n'.join(lines[start_line-1:start_line-1+max_lines])
    if len(excerpt) > 16000:
        raise ValueError('Excerpt exceeds character limit')
    sessions.validate_scope(kb_id, scope, token=token)
    return {'kb_id': kb_id, 'publication_id': scope.publication_id,
            'generation_id': scope.generation_id, 'document_id': document_id,
            'version_id': entry.version.ref.version_id, 'revision_id': entry.revision.revision_id,
            'unit_id': unit_id, 'source_locator': entry.document.source_locator,
            'source_sha256': entry.version.source_sha256,
            'derived_sha256': unit.ref.content_asset.sha256, 'start_line': start_line,
            'end_line': min(len(lines), start_line + max_lines - 1), 'text': excerpt}
