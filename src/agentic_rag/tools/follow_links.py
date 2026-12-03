"""Single-hop navigation from registered A1 occurrences to Repository identities."""
import posixpath
from pathlib import PurePosixPath
from urllib.parse import unquote,urlsplit

from agentic_rag.repository import DocumentRepository,DocumentReference,RepositoryError
from agentic_rag.repository.paths import relative_asset
from agentic_rag.repository.link_registry import DocumentLinkRepository,LinkRegistryError
from agentic_rag.repository.link_models import OutgoingLinkSnapshot
from .link_errors import FollowLinksError
from .link_models import (FollowLinksLimits,FollowLinksRequest,FollowLinksCursor,
                          LinkReference,FollowLinksResponse)


class FollowDocumentLinksTool:
    def __init__(self,repository:DocumentRepository,link_repository:DocumentLinkRepository,*,limits:FollowLinksLimits|None=None):
        self.repository=repository
        self.link_repository=link_repository
        self.limits=limits or FollowLinksLimits()

    def _reference(self,doc_id,*,target=False):
        try:
            record=self.repository.get_document(doc_id)
            ref=DocumentReference.model_validate(record.document_reference.model_dump())
            if ref.document_id!=doc_id:raise ValueError
            relative_asset(ref.source_path)
            return ref
        except RepositoryError as exc:
            code=('LINK_TARGET_NOT_FOUND' if target else 'DOCUMENT_NOT_FOUND') if exc.code=='DOCUMENT_NOT_FOUND' else 'DOCUMENT_LOOKUP_FAILED'
            raise FollowLinksError(code,document_id=doc_id) from None
        except Exception:
            raise FollowLinksError('LINK_TARGET_MISMATCH' if target else 'DOCUMENT_LOOKUP_FAILED',document_id=doc_id) from None

    @staticmethod
    def _path_matches(ref,dataset_path):
        return (PurePosixPath(*PurePosixPath(ref.source_path).parts[-2:]).as_posix()==dataset_path
                and PurePosixPath(dataset_path).suffix=='.'+ref.source_type)

    @staticmethod
    def _safe_local_association(row):
        try:
            url=urlsplit(row.raw_url)
            path=unquote(url.path).replace('\\','/')
            return (not url.scheme and not url.netloc and path and not path.startswith('/')
                    and posixpath.normpath(posixpath.join(posixpath.dirname(row.source_file),path))==row.target_file)
        except ValueError:return False

    def follow(self,document_id,**kwargs)->FollowLinksResponse:
        return self.execute(dict(document_id=document_id,**kwargs))

    def execute(self,payload)->FollowLinksResponse:
        # Share strict request conversion, but retain this tool's own error type.
        try:
            req=FollowLinksRequest.model_validate(payload.model_dump(warnings=False) if isinstance(payload,FollowLinksRequest) else payload)
        except (ValueError,TypeError):raise FollowLinksError('INVALID_FOLLOW_LINKS_REQUEST') from None
        maximum=req.max_links or self.limits.default_max_links
        if maximum>self.limits.max_links_per_call:raise FollowLinksError('INVALID_FOLLOW_LINKS_REQUEST')
        cursor=req.cursor
        if cursor and (cursor.document_id!=req.document_id or cursor.link_scope!=req.link_scope):
            raise FollowLinksError('INVALID_FOLLOW_LINKS_REQUEST',document_id=req.document_id)
        source=self._reference(req.document_id)
        try:
            raw=self.link_repository.get_outgoing_links(req.document_id)
            snapshot=OutgoingLinkSnapshot.model_validate(raw.model_dump(warnings=False) if isinstance(raw,OutgoingLinkSnapshot) else raw)
            if snapshot.source_document_id!=req.document_id:raise ValueError
        except LinkRegistryError as exc:raise FollowLinksError(exc.code,document_id=req.document_id) from None
        except (ValueError,TypeError):raise FollowLinksError('LINK_REGISTRY_INVALID',document_id=req.document_id) from None
        except Exception:raise FollowLinksError('LINK_REGISTRY_UNAVAILABLE',document_id=req.document_id) from None
        if cursor and cursor.registry_sha256.lower()!=snapshot.registry_sha256.lower():
            raise FollowLinksError('LINK_REGISTRY_VERSION_CHANGED',document_id=req.document_id)
        targets={}
        groups={}
        filtered=0
        # Validate all outgoing associations before scope/paging, failing closed.
        for row in snapshot.occurrences:
            if not self._path_matches(source,row.source_file):
                raise FollowLinksError('LINK_REGISTRY_INVALID',document_id=req.document_id)
            resolved=row.target_document_id is not None
            if resolved:
                if not self._safe_local_association(row):raise FollowLinksError('LINK_TARGET_MISMATCH',document_id=row.target_document_id)
                if row.target_document_id not in targets:targets[row.target_document_id]=self._reference(row.target_document_id,target=True)
                if not self._path_matches(targets[row.target_document_id],row.target_file):
                    raise FollowLinksError('LINK_TARGET_MISMATCH',document_id=row.target_document_id)
            if req.link_scope!='all' and (req.link_scope=='resolved')!=resolved:continue
            filtered+=1
            key=('local',row.target_document_id) if resolved else ('unresolved',row.raw_url,row.resolution_status)
            groups.setdefault(key,[]).append(row)
        offset=cursor.target_offset if cursor else 0
        ordered=list(groups.values())
        if offset>len(ordered):raise FollowLinksError('INVALID_FOLLOW_LINKS_REQUEST',document_id=req.document_id)

        def response(links):
            more=offset+len(links)<len(ordered)
            continuation=FollowLinksCursor(document_id=req.document_id,registry_sha256=snapshot.registry_sha256,
                link_scope=req.link_scope,target_offset=offset+len(links)) if more else None
            return FollowLinksResponse(document_reference=source,registry_sha256=snapshot.registry_sha256,
                link_scope=req.link_scope,total_source_occurrences=len(snapshot.occurrences),filtered_occurrences=filtered,
                total_navigation_targets=len(ordered),links=links,has_more=more,next_cursor=continuation)

        selected=[]
        for rows in ordered[offset:offset+maximum]:
            first=rows[0]
            anchors=list(dict.fromkeys(row.anchor_text for row in rows))
            details=rows[:self.limits.max_occurrences_per_target]
            ref=LinkReference(source_document_id=req.document_id,target_document_id=first.target_document_id,
                target_document_reference=targets.get(first.target_document_id),resolution_status=first.resolution_status,
                navigable=first.target_document_id is not None,raw_url=first.raw_url,
                anchor_texts=anchors[:self.limits.max_anchor_texts_per_target],total_anchor_texts=len(anchors),
                anchor_texts_has_more=len(anchors)>self.limits.max_anchor_texts_per_target,
                occurrence_count=len(rows),occurrences=details,occurrences_has_more=len(details)<len(rows))
            if len(response(selected+[ref]).model_dump_json())>self.limits.max_response_chars:
                if not selected:raise FollowLinksError('LINK_OUTPUT_LIMIT_EXCEEDED',document_id=req.document_id)
                break
            selected.append(ref)
        result=response(selected)
        if len(result.model_dump_json())>self.limits.max_response_chars:
            raise FollowLinksError('LINK_OUTPUT_LIMIT_EXCEEDED',document_id=req.document_id)
        return result
