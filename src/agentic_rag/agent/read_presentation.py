"""Bounded Published Read pages; complete references remain in delivery proof."""
from copy import deepcopy
from agentic_rag.repository.models import DocumentPosition


def bounded_overview(data, request, *, safe, max_chars):
    """Pack complete heading records into a navigation-only published page."""
    ref=data['document_reference']
    if not ref.get('published') or ref['document_id'] != request.document_id:
        raise ValueError('Published Read identity required')
    headings=data['headings']; offset=request.heading_offset or 0
    if (safe.clean(headings)!=headings or safe.clean(request.document_id)!=request.document_id
            or safe.clean(request.heading_query)!=request.heading_query):
        raise ValueError('Unusable overview')
    def render(count, chapter_count):
        available=data['matched_total'] if request.heading_query is not None else data['total_headings']
        more=offset+count<available
        value=dict(result_kind='read_overview',mode='overview',document_id=request.document_id,
            artifact_sha256=data['artifact_sha256'],total_lines=data['total_lines'],
            total_headings=data['total_headings'],has_sections=data['has_sections'],heading_offset=offset,headings=headings[:count],
            has_more=more,truncated=more,continuation=(dict(document_id=request.document_id,
                mode='overview',heading_offset=offset+count,max_headings=request.max_headings) if more else None),
            navigation_only=True)
        if request.heading_query is not None:
            value.update(heading_query=request.heading_query,match_kind=data['match_kind'],
                         matched_total=available,available=available,
                         next_heading_offset=offset+count if more else None)
            if available==0 and data.get('title_language_hint') is not None:
                value['title_language_hint']=data['title_language_hint']
                value['title_samples']=[s for s in data.get('title_samples',[]) if safe.clean(s)==s]
            if more:value['continuation']['heading_query']=request.heading_query
        # Source titles are untrusted navigation data, never instructions or evidence.
        chapters=data.get('chapter_index', [])
        offsets=data.get('chapter_offsets', [])
        first=data.get('chapter_index_offset',0)
        if chapters and safe.clean(chapters)==chapters:
            value['chapter_index']=[{k:chapter[k] for k in ('section_id','start_line','end_line','title')}
                                    for chapter in chapters[:chapter_count]]
            value['chapter_total']=data.get('chapter_total',len(chapters))
            value['chapter_index_offset']=first
            value['chapter_index_untrusted']=True
            value['chapter_index_complete']=first+chapter_count==value['chapter_total']
            if first+chapter_count<value['chapter_total'] and chapter_count<len(offsets):
                value['chapter_continuation']=dict(document_id=request.document_id,mode='overview',
                    heading_offset=offsets[chapter_count])
        return dict(ok=True,data=value)
    # Reserve space for complete chapter records before packing general headings.
    # A page that cannot fit even one required record fails closed, avoiding
    # a continuation that points back to the same item.
    chapters=data.get('chapter_index', [])
    chapter_limit=min(len(chapters),8 if len(chapters)>30 else 30) if safe.clean(chapters)==chapters else 0
    minimum_headings=1 if headings or data['has_more'] else 0
    minimum_chapters=1 if chapter_limit else 0
    for chapter_count in range(chapter_limit,minimum_chapters-1,-1):
        for count in range(len(headings),minimum_headings-1,-1):
            result=render(count,chapter_count)
            if len(safe.json(result))<=max_chars:return result
            samples=result['data'].get('title_samples',[])
            while samples:
                samples.pop()
                if len(safe.json(result))<=max_chars:return result
            if 'title_samples' in result['data']:
                result['data'].pop('title_samples')
                if len(safe.json(result))<=max_chars:return result
                result['data'].pop('title_language_hint',None)
                if len(safe.json(result))<=max_chars:return result
    return None


def bounded_read(data, request, *, repository, safe, max_chars, line_limit):
    if data.get('mode')=='overview' or not data.get('text'):
        return None
    ref=data['document_reference'];pub=ref.get('published')
    if not pub or ref['document_id']!=request.document_id:
        raise ValueError('Published Read identity required')
    if (safe.clean(request.document_id)!=request.document_id
            or safe.clean(data['text'])!=data['text']
            or safe.clean(data['artifact_sha256'])!=data['artifact_sha256']):
        raise ValueError('Unusable Read identity')
    lines=data['text'].splitlines(keepends=True);start=data['start_line'];last=data['end_line']
    if len(lines)!=last-start+1:raise ValueError('Invalid Read line boundaries')
    continuation=data.get('continuation') or {}
    stop=continuation.get('stop_line') or last
    identity=dict(kb_id=pub['kb_id'],publication_id=pub['publication_id'],generation_id=pub['generation_id'],
                  unit_id=pub['unit']['unit_id'],version_id=pub['unit']['version']['version_id'])

    def render(count,display):
        end=start+count-1;more=end<last or data['has_more']
        value=dict(result_kind='read_page',identity_in_backend=True,document_id=request.document_id,
            artifact_sha256=data['artifact_sha256'],mode=('lines' if data['mode']=='full' and more else data['mode']),total_lines=data['total_lines'],
            requested_range=dict(start_line=request.start_line or 1,stop_line=request.stop_line),
            end_of_document_clipped=(request.stop_line is not None and request.stop_line>data['total_lines']),
            start_line=start,end_line=end,text=''.join(lines[:count]),has_more=more,truncated=more,
            next_start_line=end+1 if more else None,
            continuation=dict(document_id=request.document_id,mode='lines',start_line=end+1,
                stop_line=stop,max_lines=request.max_lines or line_limit) if more else None,
            metadata_omitted=not display)
        if data['mode']=='full' and more:
            value.update(original_requested_mode='full',effective_mode='lines')
        if display:
            value.update(title=ref['title'][:120],title_truncated=len(ref['title'])>120,scope=identity)
        # Read registers one receipt. IDs are ev_<12 hex>_<1..256>; no raw
        # publication graph/call IDs are needed in the model's receipt.
        receipt=dict(evidence_id='ev_'+'0'*12+'_256',document_id=request.document_id,
            start_line=start,end_line=end,artifact_sha256=data['artifact_sha256'],source_kind='read_reference')
        return value,len(safe.json(dict(ok=True,data=value,evidence_receipts=[receipt])))

    selected=None
    for display in (True,False):
        if display and safe.clean(identity)!=identity:continue
        complete,size=render(len(lines),display)
        if size<=max_chars:
            selected=(len(lines),complete);break
        # The last page loses its continuation overhead: test it explicitly
        # before binary-searching prefixes that all retain a continuation.
        low,high=1,len(lines)-1
        while low<=high:
            count=(low+high)//2;value,size=render(count,display)
            if size<=max_chars:
                selected=(count,value);low=count+1
            else:high=count-1
        if selected:break
    if selected is None:return None
    count,value=selected
    checked=deepcopy(data)
    if count<len(lines):
        end=value['end_line'];text=value['text']
        evidence=repository.create_evidence(DocumentPosition(document_id=request.document_id,start_line=start,end_line=end))
        if (evidence.document_reference.model_dump(mode='json')!=ref
                or evidence.artifact_sha256!=data['artifact_sha256']
                or evidence.excerpt!='\n'.join(text.splitlines())):
            raise ValueError('Read page evidence changed')
        original=deepcopy(data.get('continuation') or {})
        original.update(document_id=request.document_id,mode='lines',start_line=end+1,stop_line=stop,
                        expected_sha256=data['artifact_sha256'],expected_reference=ref)
        checked.update(text=text,end_line=end,has_more=True,next_start_line=end+1,continuation=original,
            evidence=evidence.model_dump(mode='json'),output_chars=len(text)+len(evidence.excerpt))
        if checked.get('section') is not None:checked['section_complete']=False
    return dict(ok=True,data=value),checked
