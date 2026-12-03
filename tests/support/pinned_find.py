"""Literal bounded Find in a Manifest-selected whole-document Unit."""
from tests.support.pinned_read import _load_unit


def find_unit(sessions, *, kb_id, session_id, token, document_id, unit_id,
              query, max_matches=10, context_chars=40):
    if not isinstance(query, str) or not query or len(query) > 256 or '\n' in query or '\r' in query:
        raise ValueError('A single-line literal query of 1..256 characters is required')
    if type(max_matches) is not int or not 1 <= max_matches <= 50 or type(context_chars) is not int or not 0 <= context_chars <= 100:
        raise ValueError('Invalid Find limits')
    scope, entry, unit, text = _load_unit(sessions, kb_id=kb_id, session_id=session_id,
        token=token, document_id=document_id, unit_id=unit_id)
    matches = []
    truncated = False
    for line_number, line in enumerate(text.splitlines(), 1):
        offset = 0
        while True:
            pos = line.find(query, offset)
            if pos < 0:
                break
            if len(matches) == max_matches:
                truncated = True
                break
            matches.append({'line': line_number, 'column': pos + 1,
                'context': line[max(0, pos-context_chars):pos+len(query)+context_chars]})
            offset = pos + len(query)
        if truncated:
            break
    sessions.validate_scope(kb_id, scope, token=token)
    return {'kb_id': kb_id, 'publication_id': scope.publication_id,
            'generation_id': scope.generation_id, 'document_id': document_id,
            'version_id': entry.version.ref.version_id, 'revision_id': entry.revision.revision_id,
            'unit_id': unit_id, 'source_sha256': entry.version.source_sha256,
            'derived_sha256': unit.ref.content_asset.sha256, 'matches': matches, 'truncated': truncated}
