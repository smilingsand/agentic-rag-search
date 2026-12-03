"""Safe shared A4 search/provider failures, without backend exception text."""
import re
from pydantic import BaseModel, ConfigDict

MESSAGES={
    'INVALID_SEARCH_QUERY':'Query must be nonblank text within the length limit, not a filesystem path.',
    'INVALID_TOP_K':'Top-K must be an integer within the configured search limit.',
    'INVALID_SEARCH_REQUEST':'Search input contains invalid or unsupported properties.',
    'UNSUPPORTED_RETRIEVAL_STRATEGY':'The selected retrieval preset is not supported.',
    'UNSUPPORTED_RETRIEVAL_PROVIDER':'Provider selection is not a tool input.',
    'RETRIEVAL_UNAVAILABLE':'The retrieval service is unavailable or failed its safety checks.',
    'RETRIEVAL_TIMEOUT':'The retrieval request timed out.',
    'SEARCH_RESPONSE_INVALID':'The retrieval service returned an invalid result.',
    'INDEX_REPOSITORY_MISMATCH':'The retrieved identity or source version differs from the repository.',
    'DOCUMENT_LOOKUP_FAILED':'The document repository could not supply a valid reference.',
    'SEARCH_CONFIGURATION_INVALID':'The search configuration is invalid.',
}


class SearchErrorDetail(BaseModel):
    model_config=ConfigDict(extra='forbid',frozen=True)
    code:str
    message:str
    document_id:str|None=None
    reason:str|None=None


REASONS={'connection_failed','cluster_identity','missing_index','incompatible_index','backend_failure',
         'incomplete_search','repository_missing','source_version','reference_identity','repository_failure'}


class SearchToolError(Exception):
    def __init__(self,code,*,document_id=None,reason=None):
        safe_id=document_id if isinstance(document_id,str) and re.fullmatch(r'doc_[0-9a-f]{20}',document_id) else None
        self.detail=SearchErrorDetail(code=code,message=MESSAGES[code],document_id=safe_id,
                                     reason=reason if reason in REASONS else None)
        self.code=code
        super().__init__(self.detail.message)

    def to_dict(self):return self.detail.model_dump(mode='json')
