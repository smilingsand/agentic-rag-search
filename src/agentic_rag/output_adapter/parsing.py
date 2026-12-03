"""Strict JSON parsing, with an explicitly enabled single normalization pass."""
import json

from .audit import new_audit, response_sha256
from .normalization import escape_string_controls


def parse_json(raw):
    """Return the decoded JSON type unchanged, including JSON strings/scalars.

    Reject duplicate keys and non-JSON numeric constants, matching the existing
    parse_arguments boundary. No prose extraction or extra JSON decoding.
    """
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result

    def invalid_constant(_):
        raise ValueError

    try:
        return json.loads(raw, object_pairs_hook=unique, parse_constant=invalid_constant), None
    except (ValueError, TypeError, RecursionError):
        return None, 'INVALID_JSON'


def parse_json_object(raw):
    value, error = parse_json(raw)
    if error:
        return None, error
    return (value, None) if isinstance(value, dict) else (None, 'NOT_OBJECT')


def parse_json_content(raw, *, normalize_controls=False):
    """Strict parse -> optional lexical escape -> strict parse; no protocol rules."""
    obj, error = parse_json_object(raw)
    audit = new_audit(raw)
    audit['parse_result'] = dict(strict_error=error, status='rejected' if error else 'passed', reason=error)
    normalized = None
    if normalize_controls and error == 'INVALID_JSON' and isinstance(raw, str):
        text, counts, positions = escape_string_controls(raw)
        if positions:
            normalized = text
            audit.update(applied=True, escaped_characters=counts, escaped_positions=positions,
                         normalized_sha256=response_sha256(text))
            obj, error = parse_json_object(text)
            audit['parse_result'].update(status='rejected' if error else 'passed', reason=error)
    return obj, error, audit, normalized
