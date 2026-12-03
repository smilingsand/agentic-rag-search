"""Small explicit processing pipeline, without protocol discovery or side effects."""
from dataclasses import dataclass
from typing import Generic, Protocol, TypeVar

from .audit import new_audit
from .parsing import parse_json_content

T = TypeVar('T')
C = TypeVar('C')


class OutputProtocol(Protocol[T, C]):
    name: str
    normalize_controls: bool

    def validate(self, value: dict | None, parse_error: str | None, context: C) -> str | None: ...
    def assemble(self, value: dict, context: C) -> T: ...


@dataclass
class AdapterResult(Generic[T]):
    success: bool
    data: T | None
    error_code: str | None
    normalization_applied: bool
    changes: list[str]
    audit: dict
    raw_response_content: str | None
    normalized_response_content: str | None


def adapt_output(raw: str | None, *, protocol: str, handler: OutputProtocol[T, C], context: C) -> AdapterResult[T]:
    """Caller binds protocol, handler and trusted context; output cannot choose them.

    Provider execution, storage and fallback delivery belong to the caller.
    Validate even a parse failure so protocols retain their response-error order.
    Unexpected handler exceptions propagate to the caller's existing fallback.
    """
    if protocol != handler.name:
        error = 'ADAPTER_PROTOCOL_MISMATCH'
        audit = new_audit(raw)
        audit['validation_result'] = dict(status='rejected', reason=error)
        return AdapterResult(False, None, error, False, [], audit, raw, None)
    obj, parse_error, audit, normalized = parse_json_content(raw, normalize_controls=handler.normalize_controls)
    error = handler.validate(obj, parse_error, context)
    data = handler.assemble(obj, context) if error is None else None
    audit['validation_result'] = dict(status='rejected' if error else 'passed', reason=error)
    changes = ['escape_'+kind.lower() for kind, count in audit['escaped_characters'].items() if count]
    return AdapterResult(error is None, data, error, audit['applied'], changes, audit, raw, normalized)
