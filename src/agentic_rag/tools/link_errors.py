"""Safe Follow Links errors, preserving the shared A4 tool error contract."""
import re
from .errors import SearchErrorDetail,SearchToolError

MESSAGES={
    'INVALID_FOLLOW_LINKS_REQUEST':'Invalid Follow Links request or unsupported parameters.',
    'DOCUMENT_NOT_FOUND':'Source Document ID is not registered.',
    'DOCUMENT_LOOKUP_FAILED':'The document repository could not supply a valid reference.',
    'LINK_REGISTRY_INVALID':'The link registry schema, order or source association is invalid.',
    'LINK_REGISTRY_UNAVAILABLE':'The link registry could not be read safely.',
    'LINK_TARGET_NOT_FOUND':'A registered link target is missing from the document repository.',
    'LINK_TARGET_MISMATCH':'A link target identity, path or URL is inconsistent.',
    'LINK_REGISTRY_VERSION_CHANGED':'The link registry differs from the continuation version.',
    'LINK_OUTPUT_LIMIT_EXCEEDED':'A complete navigation target cannot fit the output budget.',
}


class FollowLinksError(SearchToolError):
    def __init__(self,code,*,document_id=None):
        safe=document_id if isinstance(document_id,str) and re.fullmatch(r'doc_[0-9a-f]{20}',document_id) else None
        self.code=code
        self.detail=SearchErrorDetail(code=code,message=MESSAGES[code],document_id=safe)
        Exception.__init__(self,self.detail.message)
