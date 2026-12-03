"""Shared checked-content access and deterministic ATX section recognition."""
import re
from pydantic import ValidationError

from agentic_rag.repository import RepositoryError
from .document_errors import DocumentToolError
from .document_models import SectionReference


def request_model(model,payload,code):
    try:return model.model_validate(payload.model_dump(warnings=False) if isinstance(payload,model) else payload)
    except (ValueError,TypeError):
        doc_id=payload.get('document_id') if isinstance(payload,dict) else None
        raise DocumentToolError(code,document_id=doc_id) from None


def repository_call(operation,*args,document_id=None):
    try:return operation(*args)
    except RepositoryError as exc:
        codes={'DOCUMENT_NOT_FOUND':'DOCUMENT_NOT_FOUND','INTEGRITY_MISMATCH':'DOCUMENT_INTEGRITY_FAILED',
            'CHECKSUM_NOT_AVAILABLE':'DOCUMENT_INTEGRITY_FAILED','DOCUMENT_TOO_LARGE':'DOCUMENT_TOO_LARGE',
            'INVALID_DOCUMENT_POSITION':'INVALID_DOCUMENT_POSITION'}
        raise DocumentToolError(codes.get(exc.code,'DOCUMENT_READ_FAILED'),document_id=document_id) from None
    except Exception:
        raise DocumentToolError('DOCUMENT_READ_FAILED',document_id=document_id) from None


def load_content(repository,doc_id,expected_sha256=None,expected_reference=None):
    content=repository_call(repository.get_markdown,doc_id,document_id=doc_id)
    if (content.document_reference.document_id!=doc_id or content.markdown_integrity!='verified'
            or content.source_integrity!='verified'):
        raise DocumentToolError('DOCUMENT_INTEGRITY_FAILED',document_id=doc_id)
    if expected_sha256 is not None and content.artifact_sha256.lower()!=expected_sha256.lower():
        raise DocumentToolError('DOCUMENT_VERSION_CHANGED',document_id=doc_id)
    if (expected_reference is not None and content.document_reference!=expected_reference
            or content.document_reference.published is not None and expected_sha256 is not None and expected_reference is None):
        raise DocumentToolError('DOCUMENT_VERSION_CHANGED',document_id=doc_id)
    return content


def section_version(content):
    if content.document_reference.published is None:
        return content.artifact_sha256
    from agentic_rag.publication.manifest import canonical,digest
    return digest(canonical(content.document_reference.model_dump(mode='json')))


def validate_access(repository):
    """Published adapters recheck Lease/index after computation, before delivery."""
    check=getattr(repository,'validate_access',None)
    if check is not None:repository_call(check)


def sections(content):
    lines=content.text.splitlines()
    found=[]
    fence=None
    for number,line in enumerate(lines,1):
        marker=re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$',line)
        if fence:
            if marker and marker[1][0]==fence[0] and len(marker[1])>=fence[1] and not marker[2].strip():fence=None
            continue
        if marker and not (marker[1][0]=='`' and '`' in marker[2]):
            fence=(marker[1][0],len(marker[1]))
            continue
        heading=re.match(r'^ {0,3}(#{1,6})(?:[ \t]+(.*)|[ \t]*)$',line)
        if heading:
            title=re.sub(r'[ \t]+#+[ \t]*$','',heading[2] or '').strip()
            found.append(dict(start_line=number,level=len(heading[1]),title=title,end_line=len(lines)))
    # A heading ends immediately before the next same-or-higher-level heading.
    stack=[]
    for index,entry in enumerate(found):
        while stack and found[stack[-1]]['level']>=entry['level']:
            found[stack.pop()]['end_line']=entry['start_line']-1
        stack.append(index)
    return [SectionReference(section_id=f"{section_version(content)}:heading-line-{h['start_line']}",
                             artifact_sha256=content.artifact_sha256,**h) for h in found]
