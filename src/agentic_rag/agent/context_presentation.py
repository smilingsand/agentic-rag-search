"""Lossless same-message metadata aliases, after trusted Ledger registration."""
import json


def compact_reference_metadata(result, *, safe, record):
    payload = json.loads(result.payload_json)
    data = payload.get('data')
    if not payload.get('evidence_receipts') or not isinstance(data, dict):
        return result
    evidence = data.get('evidence')
    reference = data.get('document_reference')
    if (not isinstance(evidence, dict) or not isinstance(reference, dict)
            or evidence.get('document_reference') != reference):
        return result
    presentation = payload.get('presentation', {})
    if not isinstance(presentation, dict):
        return result
    aliases = presentation.get('omitted_duplicate_fields', {})
    path = 'data.evidence.document_reference'
    if not isinstance(aliases, dict) or path in aliases:
        return result
    del evidence['document_reference']
    payload['presentation'] = dict(presentation,
        omitted_duplicate_fields=dict(aliases, **{path: 'data.document_reference'}))
    encoded = safe.json(payload)
    saved = len(result.payload_json) - len(encoded)
    if saved <= 0:
        return result
    record(dict(event='verified_reference_metadata_compacted', call_id=result.call_id,
                chars_saved=saved, text_preserved=True, references_preserved=True,
                receipts_preserved=True))
    return result.model_copy(update=dict(payload_json=encoded,
        presentation_chars_saved=result.presentation_chars_saved + saved))
