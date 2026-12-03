"""Phase-aware content decoding; diagnostics contain shapes/hashes, never input values."""
from pydantic import ValidationError

from agentic_rag.llm.chat import parse_arguments
from .evidence_models import (EvidenceOutput, EvidenceError, EvidenceRequirement,
                              Assessment, Conflict, AnswerClaim)
from .safety import fingerprint

_FIELDS=set().union(*(set(m.model_fields) for m in
    [EvidenceOutput,EvidenceRequirement,Assessment,Conflict,AnswerClaim]))
_MAX_ERROR_DETAILS=32


class ContentError(EvidenceError):
    def __init__(self, diagnostic):
        super().__init__('EVIDENCE_STRUCTURED_OUTPUT_INVALID')
        self.diagnostic=diagnostic


def decode_content(content, *, phase, max_chars, allow_unstructured=False):
    summary=fingerprint(content) if isinstance(content,str) else fingerprint('')
    diagnostic=dict(event='evidence_content_diagnostic',phase=phase,
        content_format_category='invalid_type',content_chars=summary['chars'],
        content_sha256=summary['sha256'],json_parse_error_category=None,
        schema_error_locations=[],schema_error_types=[],schema_error_count=0,
        handling_decision='rejected')
    if content is None and allow_unstructured:
        diagnostic.update(content_format_category='empty',handling_decision='ignored_empty')
        return None,diagnostic
    if not isinstance(content,str):raise ContentError(diagnostic)
    if len(content)>max_chars:
        diagnostic['content_format_category']='content_limit'
        raise ContentError(diagnostic)
    stripped=content.lstrip()
    if not stripped:
        diagnostic['content_format_category']='empty'
        if allow_unstructured:
            diagnostic['handling_decision']='ignored_empty';return None,diagnostic
        diagnostic['json_parse_error_category']='INVALID_JSON'
        raise ContentError(diagnostic)
    if stripped.lstrip('\ufeff').startswith('```'):
        diagnostic.update(content_format_category='markdown_fence',json_parse_error_category='FENCED_CONTENT')
        raise ContentError(diagnostic)
    data,error=parse_arguments(content)
    if error:
        marker=stripped.lstrip('\ufeff')[:1]
        candidate=marker in {'{','[','"'}
        category='json_non_object' if error=='NOT_OBJECT' else 'malformed_json' if candidate else 'plain_text'
        diagnostic['content_format_category']=category
        if allow_unstructured and error=='INVALID_JSON' and not candidate:
            diagnostic['handling_decision']='ignored_nonstructured';return None,diagnostic
        diagnostic['json_parse_error_category']=error
        raise ContentError(diagnostic)
    diagnostic['content_format_category']='json_object'
    try:output=EvidenceOutput.model_validate(data)
    except ValidationError as exc:
        errors=exc.errors(include_input=False,include_context=False,include_url=False)
        # Unknown dictionary keys and invalid values may themselves contain private data.
        diagnostic['schema_error_count']=len(errors)
        diagnostic['schema_error_locations']=[
            [part if type(part) is int or part in _FIELDS else '<unknown_field>' for part in e['loc']]
            for e in errors[:_MAX_ERROR_DETAILS]]
        diagnostic['schema_error_types']=[e['type'] for e in errors[:_MAX_ERROR_DETAILS]]
        raise ContentError(diagnostic) from None
    return output,diagnostic
