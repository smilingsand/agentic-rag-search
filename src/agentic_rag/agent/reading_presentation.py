"""A5.4-only deterministic paging around unchanged strict A4 tools."""
import json

from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.document_utils import load_content, sections
from agentic_rag.tools.errors import SearchToolError


class ReadingPresentation:
    def __init__(self, base, *, record):
        self.base, self.record = base, record
        self.calls, self.read_ranges = {}, []

    def __getattr__(self, name):
        return getattr(self.base, name)

    def for_run(self, strategy, **kwargs):
        from .retrieval_session import RetrievalSession
        return RetrievalSession(self, strategy, **kwargs)

    def evidence_call(self, call, result):
        # Only program-created calls, never arbitrary payload keys, are authoritative.
        source = result.reused_from_call_id if result.reused else call.id
        effective = self.calls.get(source, call)
        self.calls[call.id] = effective.model_copy(update={'id': call.id})
        return self.calls[call.id]

    def dispatch(self, call, *, presentation=None):
        if getattr(self.base,'bounded_search',False) and call.name=='read_document':
            return self.base.dispatch(call,presentation=presentation)
        tool = self.base._tools.get(call.name)
        if call.name != 'read_document' or not isinstance(tool, ReadDocumentTool):
            return self.base.dispatch(call, presentation=presentation)
        request, error = self.base.prepare(call)
        if error is not None:
            return error
        if request.mode not in {'lines', 'full'}:
            return self.base.dispatch(call, presentation=presentation)
        try:
            content = load_content(tool.repository, request.document_id, request.expected_sha256,request.expected_reference)
        except SearchToolError:
            # Preserve the existing typed A4 rejection and executed accounting.
            return self.base.dispatch(call, presentation=presentation)
        lines = content.text.splitlines(keepends=True)
        total = len(lines)
        start, requested_stop = request.start_line or 1, request.stop_line or total
        if start > total or not total:
            return self.base.dispatch(call, presentation=presentation)
        stop = min(requested_stop, total)
        # Conservative JSON/metadata/receipt reserve. No speculative A4 executions.
        char_cap = min(tool.limits.max_chars_per_call, max(0, self.max_result_chars-4000))
        end, used = start-1, 0
        for n in range(start, min(stop, start+(request.max_lines or tool.limits.max_lines_per_call)-1)+1):
            cost = 2*len(json.dumps(lines[n-1], ensure_ascii=False))
            if used+cost > char_cap:
                break
            used += cost
            end = n
        if end < start:
            return self.base.reject(call, 'READ_OUTPUT_LIMIT_EXCEEDED', summary={'document_id':request.document_id}, validation='valid')
        args = dict(document_id=request.document_id, mode='lines', start_line=start,
                    stop_line=stop, max_lines=end-start+1, expected_sha256=content.artifact_sha256)
        if content.document_reference.published is not None:args['expected_reference']=content.document_reference.model_dump(mode='json')
        effective = call.model_copy(update={'arguments':json.dumps(args), 'parsed_arguments':None})
        self.calls[call.id] = effective
        result = self.base.dispatch(effective)
        if result.status != 'success':
            return result
        payload = json.loads(result.payload_json)
        data = payload['data']
        actual_start, actual_end = data['start_line'], data['end_line']
        next_range = dict(start_line=actual_end+1, stop_line=stop) if actual_end < stop else None
        metadata = dict(requested_mode=request.mode,
            requested_range=dict(start_line=start, stop_line=requested_stop),
            effective_range=dict(start_line=actual_start, stop_line=actual_end), total_lines=total,
            truncated=(actual_end < requested_stop), next_range=next_range,
            continuation=(dict(document_id=request.document_id, mode='lines', **next_range,
                               expected_sha256=content.artifact_sha256) if next_range else None),
            headings=[dict(title=s.title[:120], start_line=s.start_line, end_line=s.end_line)
                      for s in sections(content)[:8]],
            previously_read_ranges=[r for r in self.read_ranges if r['document_id']==request.document_id
                                    and r['artifact_sha256']==content.artifact_sha256][-8:])
        payload['reading'] = metadata
        encoded = self.safe.json(payload)
        if len(encoded) > self.max_result_chars:
            return self.base.reject(call, 'TOOL_RESULT_LIMIT_EXCEEDED', executed=result.executed)
        self.read_ranges.append(dict(document_id=request.document_id, artifact_sha256=content.artifact_sha256,
                                     start_line=actual_start, stop_line=actual_end))
        self.record(dict(event='reading_range_normalized', call_id=call.id, document_id=request.document_id,
            requested_range=metadata['requested_range'], effective_range=metadata['effective_range'],
            total_lines=total, truncated=metadata['truncated'], next_range=next_range))
        return result.model_copy(update={'payload_json':encoded})


def compact_verified_read(result, *, safe, record):
    """After Ledger validation, keep text once and preserve its reference and receipts."""
    payload = json.loads(result.payload_json)
    data = payload.get('data', {})
    if not payload.get('evidence_receipts'):
        return result
    evidence = data.get('evidence')
    omitted = {}
    if isinstance(evidence, dict):
        text, excerpt = data.get('text'), evidence.get('excerpt')
        if isinstance(text, str) and isinstance(excerpt, str) and '\n'.join(text.splitlines()) == excerpt:
            del evidence['excerpt']
            omitted['data.evidence.excerpt'] = 'data.text'
    contexts = {}
    for index, match in enumerate(data.get('matches', [])):
        key = (match['context_start_line'], match['context_end_line'], match.get('context_text'))
        if key in contexts:
            del match['context_text']
            omitted[f'data.matches.{index}.context_text'] = f'data.matches.{contexts[key]}.context_text'
        else:
            contexts[key] = index
    if not omitted:
        return result
    payload['presentation'] = dict(omitted_duplicate_fields=omitted,
                                  excerpt_normalization='join_splitlines_with_newline')
    encoded = safe.json(payload)
    saved = len(result.payload_json)-len(encoded)
    if saved <= 0:
        return result
    record(dict(event='verified_read_compacted', call_id=result.call_id, chars_saved=saved,
                text_preserved=True, references_preserved=True, receipts_preserved=True))
    return result.model_copy(update=dict(payload_json=encoded,
        presentation_chars_saved=result.presentation_chars_saved+saved))
