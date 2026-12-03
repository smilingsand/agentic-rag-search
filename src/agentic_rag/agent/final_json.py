"""Conservative format recovery classification; never validate or repair evidence."""
import json

from .evidence_protocol import ContentError
from .safety import fingerprint

_IDENTITY_FIELDS = {'evidence_ids', 'evidence_id', 'requirement_id', 'requirement_ids',
                    'claim_id', 'conflict_id', 'question_start', 'question_end'}
_FORMAT_TYPES = {'missing', 'string_type', 'int_type', 'float_type', 'bool_type',
                 'list_type', 'dict_type', 'enum', 'literal_error'}


def closed_tool_history(messages):
    """Every native call has exactly one ordered result; inspect protocol IDs only."""
    pending, seen = set(), set()
    for message in messages:
        if message.role == 'tool':
            if message.tool_call_id not in pending:
                return False
            pending.remove(message.tool_call_id)
        else:
            if pending:
                return False
            for call in message.tool_calls:
                if not call.id.strip() or call.id in seen:
                    return False
                pending.add(call.id)
                seen.add(call.id)
    return not pending


def can_recover_format(exc):
    """Only pre-application parser/shape failures; unknown/incomplete details fail closed."""
    if not isinstance(exc, ContentError):
        return False
    d = exc.diagnostic
    if d['json_parse_error_category'] is not None:
        return d['content_format_category'] in {'empty', 'markdown_fence', 'json_non_object',
                                                'malformed_json', 'plain_text'}
    locations, types = d['schema_error_locations'], d['schema_error_types']
    if not types or len(types) != d['schema_error_count'] or len(locations) != len(types):
        return False
    for location, kind in zip(locations, types):
        if kind not in _FORMAT_TYPES or not location:
            return False
        if kind != 'missing' and set(p for p in location if isinstance(p, str)) & _IDENTITY_FIELDS:
            return False
    return True


def diagnostic(content, exc=None):
    """Observe actual syntax errors without changing the approved strict parser."""
    summary = fingerprint(content or '')
    result = dict(content_chars=summary['chars'], content_sha256=summary['sha256'],
                  status='PASSED', json_error_type=None, json_error_position=None,
                  schema_error_locations=[], schema_error_types=[], schema_error_count=0)
    if exc is None:
        return result
    result['error_code'] = exc.code
    if isinstance(exc, ContentError):
        d = exc.diagnostic
        result.update(content_format_category=d['content_format_category'],
                      json_parse_error_category=d['json_parse_error_category'],
                      schema_error_locations=d['schema_error_locations'],
                      schema_error_types=d['schema_error_types'], schema_error_count=d['schema_error_count'])
        result['status'] = 'INVALID_JSON' if d['json_parse_error_category'] is not None else 'SCHEMA_INVALID'
        if d['json_parse_error_category'] is not None and isinstance(content, str):
            try:
                json.loads(content)
            except json.JSONDecodeError as error:
                result.update(json_error_type='JSONDecodeError', json_error_position=error.pos,
                              json_error_line=error.lineno, json_error_column=error.colno)
            except (ValueError, TypeError, RecursionError):
                result['json_error_type'] = 'ValueError'
            else:
                # Strict parser rejects e.g. duplicate keys/constants or non-object JSON.
                result['json_error_type'] = 'ValueError'
    else:
        result['status'] = 'REJECTED'
        result['reference_invalid'] = ('EVIDENCE' in exc.code or 'REFERENCE' in exc.code or 'TEXT_MISMATCH' in exc.code)
    return result


def request_metadata(provider):
    """Return only actual Client observations; Fake providers do not imply wire delivery."""
    try:
        client=getattr(provider,'client',provider)
        return getattr(client,'last_debug_request_id',None),getattr(client,'last_wire_parameters',None)
    except Exception:
        return None,None


def correlate_debug(provider, *, phase, values, record):
    """Best-effort opt-in correlation; no diagnostic failure changes Agent behavior."""
    request_id = None
    wire = None
    try:
        client = getattr(provider, 'client', provider)
        request_id,wire = request_metadata(provider)
        if request_id:
            client.record_validation(request_id, phase=phase, status=values['status'],
                json_error_type=values['json_error_type'], json_error_position=values['json_error_position'],
                schema_error_locations=values['schema_error_locations'], schema_error_types=values['schema_error_types'],
                error_code=values.get('error_code'),protocol=values.get('protocol'))
    except Exception:
        record(dict(event='debug_validation_capture_failed', phase=phase, request_id=request_id))
    return request_id, wire
