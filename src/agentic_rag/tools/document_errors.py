"""Read/Find errors using the existing serializable tool-error convention."""
from pydantic import TypeAdapter

from agentic_rag.repository.identity import DocumentId
from .errors import SearchErrorDetail,SearchToolError

MESSAGES={
    'INVALID_READ_REQUEST':'Invalid Read request or unsupported/conflicting parameters.',
    'INVALID_FIND_REQUEST':'Invalid Find request or unsupported parameters.',
    'INVALID_DOCUMENT_POSITION':'The requested inclusive line range is outside the document.',
    'DOCUMENT_NOT_FOUND':'Document ID is not registered.',
    'DOCUMENT_TOO_LARGE':'The Markdown exceeds the repository read limit.',
    'READ_OUTPUT_LIMIT_EXCEEDED':'A complete line or full document cannot fit the Read output budget; use bounded lines.',
    'FIND_OUTPUT_LIMIT_EXCEEDED':'One complete match/context cannot fit the Find output budget.',
    'DOCUMENT_READ_FAILED':'The registered document could not be read safely.',
    'DOCUMENT_INTEGRITY_FAILED':'Source or Markdown integrity could not be verified.',
    'SECTION_NOT_FOUND':'No actual Markdown heading matches the section reference.',
    'DOCUMENT_VERSION_CHANGED':'The document version differs from the reference or continuation.',
}


class DocumentErrorDetail(SearchErrorDetail):
    start_line:int|None=None
    end_line:int|None=None


class DocumentToolError(SearchToolError):
    def __init__(self,code,*,document_id=None,start_line=None,end_line=None):
        try:safe_id=TypeAdapter(DocumentId).validate_python(document_id)
        except ValueError:safe_id=None
        self.code=code
        self.detail=DocumentErrorDetail(code=code,message=MESSAGES[code],document_id=safe_id,
                                        start_line=start_line,end_line=end_line)
        Exception.__init__(self,self.detail.message)
