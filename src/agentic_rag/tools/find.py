"""Literal per-line Find with original Unicode coordinates and bounded cursors."""
from array import array
from bisect import bisect_left
from agentic_rag.repository import DocumentRepository
from .document_errors import DocumentToolError
from .document_models import DocumentToolLimits,FindRequest,FindCursor,FindMatch,FindResponse
from .document_utils import load_content,request_model,validate_access


def literal_matches(lines,query,case_sensitive):
    needle=query if case_sensitive else query.casefold()
    for number,line in enumerate(lines,1):
        if case_sensitive:
            haystack=line
            boundaries=None
        else:
            haystack=line.casefold()
            # Casefold may expand a character (ß -> ss). Only complete
            # original-character boundaries may become literal matches.
            boundaries=None
            if len(haystack)!=len(line):
                # Compact original-character boundary offsets, only when
                # folding expands Unicode. Avoid a per-character dict.
                boundaries=array('I',[0])
                offset=0
                for char in line:
                    offset+=len(char.casefold())
                    boundaries.append(offset)
        offset=0
        while True:
            found=haystack.find(needle,offset)
            if found<0:break
            stop=found+len(needle)
            if boundaries is None:
                start_column,end_column=found,stop
            else:
                start_column=bisect_left(boundaries,found)
                end_column=bisect_left(boundaries,stop)
                if (start_column>=len(boundaries) or end_column>=len(boundaries)
                        or boundaries[start_column]!=found or boundaries[end_column]!=stop):
                    offset=found+1
                    continue
            yield number,start_column+1,end_column,line[start_column:end_column]
            offset=stop


class FindInDocumentTool:
    def __init__(self,repository:DocumentRepository,*,limits:DocumentToolLimits|None=None):
        self.repository=repository
        self.limits=limits or DocumentToolLimits()

    def find(self,document_id,query,**kwargs)->FindResponse:
        return self.execute(dict(document_id=document_id,query=query,**kwargs))

    def execute(self,payload)->FindResponse:
        result=self._execute(payload)
        validate_access(self.repository)
        return result

    def _execute(self,payload)->FindResponse:
        req=request_model(FindRequest,payload,'INVALID_FIND_REQUEST')
        limits=self.limits
        maximum=req.max_matches or limits.max_matches_per_call
        context=limits.default_context_lines if req.context_lines is None else req.context_lines
        if maximum>limits.max_matches_per_call or context>limits.max_context_lines or len(req.query)>limits.max_query_characters:
            raise DocumentToolError('INVALID_FIND_REQUEST',document_id=req.document_id)
        cursor=req.cursor
        if cursor and (cursor.document_id!=req.document_id or cursor.query!=req.query or cursor.case_sensitive!=req.case_sensitive):
            raise DocumentToolError('INVALID_FIND_REQUEST',document_id=req.document_id)
        content=load_content(self.repository,req.document_id,cursor.artifact_sha256 if cursor else None,
            cursor.expected_reference if cursor else None)
        if req.expected_reference is not None and req.expected_reference!=content.document_reference:
            raise DocumentToolError('DOCUMENT_VERSION_CHANGED',document_id=req.document_id)
        lines=content.text.splitlines()
        raw=content.text.splitlines(keepends=True)
        offset=cursor.match_offset if cursor else 0
        matches=[]
        used_chars=used_lines=0
        more=False
        seen=0
        for ordinal,(line,start_column,end_column,text) in enumerate(literal_matches(lines,req.query,req.case_sensitive)):
            seen=ordinal+1
            if ordinal<offset:continue
            if len(matches)>=maximum:
                more=True
                break
            context_start=max(1,line-context)
            context_end=min(len(lines),line+context)
            context_text=''.join(raw[context_start-1:context_end])
            cost=len(context_text)+len(text)
            count=context_end-context_start+1
            if used_chars+cost>limits.max_chars_per_call or used_lines+count>limits.max_lines_per_call:
                if not matches:raise DocumentToolError('FIND_OUTPUT_LIMIT_EXCEEDED',document_id=req.document_id)
                more=True
                break
            matches.append(FindMatch(start_line=line,end_line=line,start_column=start_column,end_column=end_column,
                matched_text=text,context_start_line=context_start,context_end_line=context_end,context_text=context_text))
            used_chars+=cost
            used_lines+=count
        if offset>seen:raise DocumentToolError('INVALID_FIND_REQUEST',document_id=req.document_id)
        next_cursor=FindCursor(document_id=req.document_id,artifact_sha256=content.artifact_sha256,
            query=req.query,case_sensitive=req.case_sensitive,match_offset=offset+len(matches),
            expected_reference=content.document_reference if content.document_reference.published else None) if more else None
        return FindResponse(document_reference=content.document_reference,artifact_sha256=content.artifact_sha256,
            query=req.query,case_sensitive=req.case_sensitive,total_lines=len(lines),matches=matches,has_more=more,
            next_cursor=next_cursor,output_chars=used_chars,output_context_lines=used_lines)
