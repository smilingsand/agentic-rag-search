"""Bounded Agent-only candidate projection; full references stay in Repository.

Search candidates are never evidence. Exact document_id is the existing opaque
Read/Find handle in the pinned KB; no replacement ID or authority is minted here.
"""
from urllib.parse import urlsplit
import ipaddress

from agentic_rag.tools.models import SearchDocumentsResponse


def source_link(locator, safe):
    """Optional display URL only: never a path, credential, query or partial URL."""
    if not isinstance(locator,str) or not locator.lower().startswith(('https://','http://')):
        return None
    if len(locator)>240 or any(c.isspace() or ord(c)<32 for c in locator) or safe.clean(locator)!=locator:
        return None
    try:
        url=urlsplit(locator)
        if (not url.hostname or url.username is not None or url.password is not None
                or url.query or url.fragment or url.hostname.lower()=='localhost'
                or url.hostname.lower().endswith(('.localhost','.local'))):
            return None
        url.port  # Reject malformed ports without making any network request.
        try:
            address=ipaddress.ip_address(url.hostname)
        except ValueError:
            if '.' not in url.hostname:return None
        else:
            if not address.is_global:return None
    except ValueError:
        return None
    return locator


def bounded_search_payload(data, *, safe, max_chars):
    response = SearchDocumentsResponse.model_validate(data)
    hits = response.results
    if (response.top_k < 1 or response.total < len(hits) or len(hits) > response.top_k
            or len({h.document_id for h in hits}) != len(hits)):
        raise ValueError('Invalid candidate collection')
    scopes = set()
    for hit in hits:
        ref = hit.document_reference
        if ref.published is None:
            raise ValueError('Published candidate reference required')
        pub = ref.published
        scopes.add((pub.kb_id,pub.publication_id,pub.generation_id,pub.session_id,pub.manifest_sha256))
        # Never redact an identity into a different, unusable Read/Find handle.
        identities=(hit.document_id,)
        if any(safe.clean(value) != value for value in identities):
            raise ValueError('Candidate identity cannot be safely displayed')
    if len(scopes) > 1:
        raise ValueError('Mixed publication candidates')

    def render(count, title_limit, preview_limit, show_identity=True, show_links=True):
        rows=[]; shortened=False
        for hit in hits[:count]:
            ref=hit.document_reference;pub=ref.published
            title=ref.title[:title_limit]
            row=dict(document_id=hit.document_id,rank=hit.rank,score=hit.score)
            if title_limit:
                row.update(title=title,source_type=ref.source_type)
            else:
                shortened=True
            if show_identity:
                row.update(unit_id=pub.unit.unit_id,version_id=pub.unit.version.version_id)
            else:
                shortened=True
            link=source_link(ref.source_path,safe)
            if link is not None and show_links:
                row['source_url']=link
            elif link is not None or ref.source_path.lower().startswith(('https://','http://')):
                if title_limit:row['source_link_omitted']=True
                shortened=True
            title_short=len(title) < len(ref.title)
            if title_short and title_limit:row['title_truncated']=True
            shortened |= title_short
            if hit.classification_preview is not None:
                original=hit.classification_preview.summary
                if preview_limit:
                    row['snippet']=original[:preview_limit]
                    row['snippet_source']='classification_preview'
                snippet_short=len(original) > preview_limit
                if snippet_short and title_limit:row['snippet_truncated']=True
                shortened |= snippet_short
            rows.append(row)
        value=dict(result_kind='candidate_documents',is_evidence=False,
                   top_k=response.top_k,total=response.total,available=len(hits),
                   returned=len(rows),truncated=len(rows)<len(hits),
                   metadata_truncated=shortened,identity_in_backend=True,results=rows)
        # Scope once, not one full Publication/Unit/asset graph per candidate.
        if hits and show_identity:
            pub=hits[0].document_reference.published
            value['scope']=dict(kb_id=pub.kb_id,publication_id=pub.publication_id,
                                generation_id=pub.generation_id)
        if show_identity:
            identity_values=[value['scope'][k] for k in value.get('scope',{})]
            identity_values += [row[k] for row in rows for k in ('unit_id','version_id')]
            if any(safe.clean(v)!=v for v in identity_values):return None
        return dict(ok=True,data=value)

    # Prefer retaining all candidates. Previews/titles shrink before dropping a
    # rank-ordered suffix; never slice JSON or shorten an opaque identifier.
    levels=((240,160,True,True),(120,80,False,True),(48,0,False,False),(0,0,False,False))
    for options in levels:
        value=render(len(hits),*options)
        if value is not None and len(safe.json(value)) <= max_chars:
            return value
    for count in range(len(hits)-1,0,-1):
        value=render(count,0,0,False,False)
        if len(safe.json(value)) <= max_chars:
            return value
    return None
