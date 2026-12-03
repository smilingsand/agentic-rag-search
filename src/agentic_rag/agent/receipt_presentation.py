"""A5.4 model presentation after trusted Ledger decisions; never registers evidence."""
import json

from .evidence_models import EvidenceError
from agentic_rag.llm.chat import parse_arguments


RECOVERY_HINT = ('Narrow the next Find/Read request within the remaining run budget. '
                 'Use find_in_document with max_matches=1, context_lines=0 and a precise query, '
                 'or read_document mode=lines over a small validated range. Obtain registered '
                 'evidence receipts before citing; no automatic retry or extra budget is available.')


class ReceiptPresentation:
    def __init__(self, *, safe, record):
        self.safe, self.record = safe, record
        self._overflow = None

    def begin(self):
        self._overflow = None

    def ledger_event(self, event):
        # Only the program callback is authoritative. Never classify document
        # text, model JSON, or a Tool Result's arbitrary keys as a Ledger event.
        if event.get('event') == 'evidence_receipt_limit':
            self._overflow = event['items_not_registered']
        self.record(event)

    def present(self, call, result, *, max_payload_chars, ledger_before, ledger_after, request_id, compact_find=False):
        overflow = self._overflow
        self._overflow = None
        original_chars = len(result.payload_json)
        payload = json.loads(result.payload_json)
        count = len(payload.get('evidence_receipts', []))
        args = json.loads(call.arguments) if overflow is not None else {}
        document_id = args.get('document_id')
        if overflow is not None:
            data = payload.get('data', {})
            # This locator was already checked by Ledger._validated. No source
            # paths, titles, query text or unregistered body are echoed.
            line = (data.get('matches') or [{}])[0].get('start_line', data.get('start_line'))
            locator = {'document_id': document_id}
            if type(line) is int and line >= 1:
                locator.update(start_line=line, stop_line=line)
            payload = dict(ok=True, tool_execution_status=result.status,
                status='EVIDENCE_RECEIPTS_NOT_REGISTERED', reason='EVIDENCE_RECEIPT_PAYLOAD_LIMIT',
                receipts_registered=0, items_not_registered=overflow, max_payload_chars=max_payload_chars,
                locator=locator, recovery_hint=RECOVERY_HINT, evidence_receipts=[])
            encoded = self.safe.json(payload)
            if len(encoded) > max_payload_chars:
                raise EvidenceError('EVIDENCE_PRESENTATION_LIMIT')
            result = result.model_copy(update=dict(payload_json=encoded,
                original_payload_chars=result.original_payload_chars or original_chars,
                presentation_chars_saved=result.presentation_chars_saved+original_chars-len(encoded)))
            count = 0
        elif (compact_find and call.name == 'find_in_document' and count
              and len(payload.get('data', {}).get('matches', [])) > 1):
            # Ledger has already validated and committed the full references.
            # Keep the opaque cursor intact: it is an actual tool argument.
            data = payload.get('data', {})
            ref = data.get('document_reference')
            if isinstance(ref, dict) and ref.get('published'):
                data['document_reference'] = {k: ref[k] for k in ('document_id', 'title') if k in ref}
                for receipt in payload['evidence_receipts']:
                    for key in ('published', 'origin_call_id', 'observed_call_id'):
                        receipt.pop(key, None)
                encoded = self.safe.json(payload)
                if len(encoded) < original_chars:
                    result = result.model_copy(update=dict(payload_json=encoded,
                        presentation_chars_saved=result.presentation_chars_saved+original_chars-len(encoded)))
        elif call.name == 'read_document' and result.status == 'success' and not result.output_limited:
            # Overview is navigation, not evidence. Suggest only a range proven
            # to exist by this response; never run it or guess its relevance.
            data = payload.get('data', {})
            args, error = parse_arguments(call.arguments)
            ref = data.get('document_reference') if isinstance(data, dict) else None
            if ref is None and isinstance(data, dict) and data.get('result_kind') == 'read_overview':
                ref = {'document_id': data.get('document_id')}
            total = data.get('total_lines') if isinstance(data, dict) else None
            if (not error and payload.get('ok') is True and isinstance(ref, dict)
                    and args.get('mode') == 'overview' and isinstance(args.get('document_id'), str)
                    and args['document_id'] and args['document_id'] == ref.get('document_id')
                    and data.get('mode') == 'overview' and data.get('headings') == []
                    and data.get('total_headings') == 0 and data.get('has_sections') is False
                    and data.get('has_more') is False and data.get('continuation') is None
                    and type(total) is int and 1 <= total <= 200):
                payload['navigation_hint'] = (f'No headings. Optional: read_document with this document_id, '
                    f'mode=lines, start_line=1, stop_line={min(total, 100)}; overview is not evidence.')
                encoded = self.safe.json(payload)
                if len(encoded) <= max_payload_chars:
                    result = result.model_copy(update={'payload_json': encoded})
        self.record(dict(event='evidence_receipt_presentation', call_id=call.id, request_id=request_id,
            document_id=document_id or payload.get('data', {}).get('document_reference', {}).get('document_id'),
            tool_execution_status=result.status,
            registration_status='EVIDENCE_RECEIPTS_NOT_REGISTERED' if overflow is not None else
                                'REGISTERED' if count else 'NO_NEW_RECEIPTS',
            receipt_count=count, items_not_registered=overflow or 0,
            overflow_reason='EVIDENCE_RECEIPT_PAYLOAD_LIMIT' if overflow is not None else None,
            recovery_hint=RECOVERY_HINT if overflow is not None else None,
            model_visible_category='receipt_overflow_status' if overflow is not None else 'original_tool_result',
            original_tool_result_chars=original_chars, model_visible_chars=len(result.payload_json),
            ledger_items_delta=ledger_after-ledger_before))
        return result
