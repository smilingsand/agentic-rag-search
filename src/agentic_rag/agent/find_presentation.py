"""Bound oversized Find pages by whole matches, without changing A4 retrieval."""

from agentic_rag.tools.document_models import FindCursor


def find_prefix_payload(payload, request, count):
    """Project an ordered prefix and bind its continuation to the delivered version."""
    data = payload['data']
    matches = data['matches']
    offset = request.cursor.match_offset if request.cursor else 0
    reference = data['document_reference']
    cursor = FindCursor(document_id=request.document_id,
        artifact_sha256=data['artifact_sha256'], query=request.query,
        case_sensitive=request.case_sensitive, match_offset=offset + count,
        expected_reference=reference if reference.get('published') else None)
    page = dict(data, matches=matches[:count], has_more=True,
        next_cursor=cursor.model_dump(mode='json'))
    page['output_chars'] = sum(len(m['context_text']) + len(m['matched_text']) for m in page['matches'])
    page['output_context_lines'] = sum(m['context_end_line'] - m['context_start_line'] + 1 for m in page['matches'])
    return dict(payload, data=page, find_presentation=dict(truncated=True,
        returned_matches=count, available_matches=len(matches), omitted_matches=len(matches)-count,
        reason='serialized_payload_limit'))


def bounded_find_payload(data, request, *, safe, max_chars, call_id):
    """Return the largest fitting ordered prefix, or None (explicit caller error).

    Called only when the ordinary serialized response already exceeds max_chars.
    Keep full contexts for the unchanged Ledger to validate before compaction.
    The receipt reserve is a presentation policy, not a registration guarantee:
    the Ledger still measures the actual receipts and rejects overflow atomically.
    """
    matches = data['matches']
    # Reserve fixed receipt metadata plus two serialized call IDs for each
    # distinct context range. Duplicate occurrences retain their full matches;
    # range counting is only a size estimate, never evidence registration.
    per_receipt = 512 + 2 * len(safe.json(call_id))
    for count in range(len(matches) - 1, 0, -1):
        projected = find_prefix_payload(dict(ok=True, data=data), request, count)
        page = projected['data']
        page['output_chars'] = sum(len(m['context_text']) + len(m['matched_text'])
                                   for m in page['matches'])
        page['output_context_lines'] = sum(m['context_end_line'] - m['context_start_line'] + 1
                                           for m in page['matches'])
        ranges = {(m['context_start_line'], m['context_end_line']) for m in page['matches']}
        reserve = len(ranges) * per_receipt
        payload = dict(ok=True, data=page, find_presentation=dict(
            truncated=True, returned_matches=count, available_matches=len(matches),
            omitted_matches=len(matches) - count, reason='serialized_payload_limit',
            receipt_reserve_chars=reserve))
        if len(safe.json(payload)) + reserve <= max_chars:
            return payload
    return None
