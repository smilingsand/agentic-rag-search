"""Bounded whole-line Read modes over the existing checked Repository."""
import re
import unicodedata

from agentic_rag.repository import DocumentPosition,DocumentRepository
from .document_errors import DocumentToolError
from .document_models import DocumentToolLimits,ReadRequest,ReadResponse
from .document_utils import load_content,repository_call,request_model,sections,section_version,validate_access


def _title_language(headings):
    # Derived only from actual titles, never from the question or filename.
    han=latin=0
    for heading in headings:
        for c in heading.title:
            if '\u3400' <= c <= '\u9fff': han+=1
            elif ('a' <= c.lower() <= 'z'): latin+=1
    total=han+latin
    if not total: return 'unknown'
    if han and latin and min(han,latin)/total >= 0.05: return 'mixed'
    return 'zh' if han>latin else 'en'


def _title_samples(headings):
    # Whole exact titles only; omit controls and long titles rather than altering them.
    eligible=[h for h in headings if isinstance(h.title,str) and 0<len(h.title)<=100
              and all(c.isprintable() for c in h.title)]
    if not eligible:return []
    level=min(h.level for h in eligible)
    chapters=[h.title for h in eligible if h.level==level]
    indexes=sorted({0, len(chapters)//2, len(chapters)-1})
    return [chapters[i] for i in indexes]


def _heading_matches(headings, query):
    # NFKC and casefold support Unicode without language-specific synonyms.
    def words(value):
        return re.findall(r'[^\W_]+', unicodedata.normalize('NFKC', value).casefold())
    tokens=list(dict.fromkeys(words(query)))
    if not tokens:
        return []
    phrase=' '.join(tokens)
    ranked=[]
    for position, heading in enumerate(headings):
        title_words=words(heading.title)
        normalized=' '.join(title_words)
        hits=sum(any(token in word for word in title_words) for token in tokens)
        if hits:
            ranked.append((-(phrase in normalized), -hits, position, heading))
    return [item[3] for item in sorted(ranked, key=lambda item:item[:3])]


def _chapters(headings):
    if not headings:
        return []
    level=min(h.level for h in headings)
    roots=[h for h in headings if h.level==level]
    # A single enclosing document title is not a chapter when it has children.
    if len(roots)==1:
        children=[h for h in headings if h.level>level]
        if children:
            level=min(h.level for h in children)
    return [h for h in headings if h.level==level and
            h.title.strip().casefold() not in {'\u76ee\u5f55', '\u76ee\u9304', 'table of contents', 'contents'}]


class ReadDocumentTool:
    def __init__(self,repository:DocumentRepository,*,limits:DocumentToolLimits|None=None):
        self.repository=repository
        self.limits=limits or DocumentToolLimits()

    def read(self,document_id,mode='lines',**kwargs)->ReadResponse:
        return self.execute(dict(document_id=document_id,mode=mode,**kwargs))

    def execute(self,payload)->ReadResponse:
        result=self._execute(payload)
        validate_access(self.repository)
        return result

    def execute_published_page(self,payload)->ReadResponse:
        """Clamp a published page's end after the normal authenticated load."""
        result=self._execute(payload,clamp_end=True)
        validate_access(self.repository)
        return result

    def _execute(self,payload,*,clamp_end=False)->ReadResponse:
        req=request_model(ReadRequest,payload,'INVALID_READ_REQUEST')
        limits=self.limits
        if (req.max_lines is not None and req.max_lines>limits.max_lines_per_call
                or req.max_headings is not None and req.max_headings>limits.max_headings_per_call):
            raise DocumentToolError('INVALID_READ_REQUEST',document_id=req.document_id)
        content=load_content(self.repository,req.document_id,req.expected_sha256,req.expected_reference)
        lines=content.text.splitlines()
        raw=content.text.splitlines(keepends=True)
        if (clamp_end and content.document_reference.published is not None
                and req.mode=='lines' and req.stop_line is not None and lines
                and (req.start_line or 1)<=len(lines) and req.stop_line>len(lines)):
            req=req.model_copy(update={'stop_line':len(lines)})
        common=dict(document_reference=content.document_reference,artifact_sha256=content.artifact_sha256,
                    mode=req.mode,total_lines=len(lines),total_chars=len(content.text))
        if req.mode=='overview':
            headings=sections(content)
            total_headings=len(headings)
            all_headings=headings
            chapters=_chapters(all_headings)
            chapter_ids={h.section_id for h in chapters}
            chapter_positions=[i for i,h in enumerate(all_headings) if h.section_id in chapter_ids]
            chapter_base=0
            if req.heading_query is None:
                while chapter_base<len(chapter_positions) and chapter_positions[chapter_base]<(req.heading_offset or 0):
                    chapter_base+=1
            if req.heading_query is not None:headings=_heading_matches(headings,req.heading_query)
            offset=req.heading_offset or 0
            if offset>len(headings):raise DocumentToolError('INVALID_READ_REQUEST',document_id=req.document_id)
            selected=[]
            used=0
            for heading in headings[offset:]:
                if len(selected)>=(req.max_headings or limits.max_headings_per_call):break
                if used+len(heading.title)>limits.max_chars_per_call:break
                selected.append(heading)
                used+=len(heading.title)
            more=offset+len(selected)<len(headings)
            if more and not selected:raise DocumentToolError('READ_OUTPUT_LIMIT_EXCEEDED',document_id=req.document_id)
            continuation=ReadRequest(document_id=req.document_id,mode='overview',heading_offset=offset+len(selected),
                max_headings=req.max_headings,heading_query=req.heading_query,expected_sha256=content.artifact_sha256,
                expected_reference=content.document_reference if content.document_reference.published else None) if more else None
            return ReadResponse(**common,headings=selected,total_headings=total_headings,has_sections=bool(total_headings),
                                heading_query=req.heading_query,match_kind='normalized_title_tokens' if req.heading_query is not None else None,
                                matched_total=len(headings) if req.heading_query is not None else None,
                                title_language_hint=_title_language(all_headings) if req.heading_query is not None and not headings else None,
                                title_samples=_title_samples(all_headings) if req.heading_query is not None and not headings else [],
                                chapter_index=chapters[chapter_base:chapter_base+101],chapter_total=len(chapters),
                                chapter_offsets=chapter_positions[chapter_base:chapter_base+101],chapter_index_offset=chapter_base,
                                has_more=more,continuation=continuation,output_chars=used)
        section=None
        if req.mode=='section':
            parsed=re.fullmatch(r'([0-9a-f]{64}):heading-line-([1-9][0-9]*)',req.section_id)
            if not parsed:raise DocumentToolError('SECTION_NOT_FOUND',document_id=req.document_id)
            if parsed[1]!=section_version(content):
                raise DocumentToolError('DOCUMENT_VERSION_CHANGED',document_id=req.document_id)
            section=next((h for h in sections(content) if h.section_id==req.section_id),None)
            if section is None:raise DocumentToolError('SECTION_NOT_FOUND',document_id=req.document_id)
            start,stop=section.start_line,section.end_line
        else:start,stop=req.start_line or 1,req.stop_line or len(lines)
        if not lines:
            if start!=1 or req.stop_line is not None:raise DocumentToolError('INVALID_DOCUMENT_POSITION',document_id=req.document_id)
            return ReadResponse(**common,text='',has_more=False,output_chars=0)
        if not 1<=start<=stop<=len(lines):
            raise DocumentToolError('INVALID_DOCUMENT_POSITION',document_id=req.document_id,start_line=start,end_line=stop)
        cap=req.max_lines or limits.max_lines_per_call
        base=len(section.title) if section else 0
        raw_chars=0
        excerpt_chars=0
        end=start-1
        for index in range(start-1,stop):
            if end-start+1>=cap:break
            next_raw=raw_chars+len(raw[index])
            next_excerpt=excerpt_chars+len(lines[index])+(1 if end>=start else 0)
            if base+next_raw+next_excerpt>limits.max_chars_per_call:break
            raw_chars,excerpt_chars=next_raw,next_excerpt
            end=index+1
        if end<start or req.mode=='full' and end<stop and not (clamp_end and content.document_reference.published is not None):
            raise DocumentToolError('READ_OUTPUT_LIMIT_EXCEEDED',document_id=req.document_id,start_line=start,end_line=stop)
        text=''.join(raw[start-1:end])
        position=DocumentPosition(document_id=req.document_id,start_line=start,end_line=end)
        evidence=repository_call(self.repository.create_evidence,position,document_id=req.document_id)
        if (evidence.artifact_sha256!=content.artifact_sha256 or evidence.document_reference!=content.document_reference
                or evidence.position!=position or evidence.excerpt!='\n'.join(lines[start-1:end])):
            raise DocumentToolError('DOCUMENT_VERSION_CHANGED',document_id=req.document_id)
        more=end<stop
        continuation=ReadRequest(document_id=req.document_id,mode='lines',start_line=end+1,stop_line=stop,
            max_lines=req.max_lines,expected_sha256=content.artifact_sha256,
            expected_reference=content.document_reference if content.document_reference.published else None) if more else None
        return ReadResponse(**common,text=text,start_line=start,end_line=end,has_more=more,
            next_start_line=end+1 if more else None,continuation=continuation,evidence=evidence,section=section,
            section_complete=not more if section else None,output_chars=base+raw_chars+excerpt_chars)
