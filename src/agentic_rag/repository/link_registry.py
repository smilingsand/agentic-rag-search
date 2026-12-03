"""Bounded read-only A1 Links adapter; URLs are opaque data, never opened."""
import hashlib
import json
from typing import Protocol,runtime_checkable
from pydantic import TypeAdapter
from agentic_rag.classification.models import DocumentId
from agentic_rag.config import Settings
from .link_models import LinkOccurrence,OutgoingLinkSnapshot


class LinkRegistryError(ValueError):
    def __init__(self,code):
        self.code=code
        super().__init__(code)


@runtime_checkable
class DocumentLinkRepository(Protocol):
    def get_outgoing_links(self,source_document_id:str)->OutgoingLinkSnapshot: ...


class LocalJsonDocumentLinkRepository:
    def __init__(self,settings:Settings,*,max_registry_bytes:int=4*1024*1024,max_records:int=10000):
        if type(max_registry_bytes) is not int or max_registry_bytes<1 or type(max_records) is not int or max_records<1:
            raise ValueError('Positive registry limits required')
        self.settings=settings
        self.max_registry_bytes=max_registry_bytes
        self.max_records=max_records
        self._physical_root=settings.output_dir.resolve()/'ingestion/tangerine'

    def get_outgoing_links(self,source_document_id:str)->OutgoingLinkSnapshot:
        try:TypeAdapter(DocumentId).validate_python(source_document_id)
        except ValueError:raise LinkRegistryError('LINK_REGISTRY_INVALID') from None
        try:
            path=self.settings.output_dir/'ingestion/tangerine/document_links.json'
            if not path.resolve().is_relative_to(self._physical_root):raise ValueError
            with path.open('rb') as stream:data=stream.read(self.max_registry_bytes+1)
        except (OSError,RuntimeError):raise LinkRegistryError('LINK_REGISTRY_UNAVAILABLE') from None
        except ValueError:raise LinkRegistryError('LINK_REGISTRY_INVALID') from None
        try:
            if len(data)>self.max_registry_bytes:raise ValueError
            def unique_keys(pairs):
                result={}
                for key,value in pairs:
                    if key in result:raise ValueError
                    result[key]=value
                return result
            rows=json.loads(data.decode('utf-8-sig'),object_pairs_hook=unique_keys)
            if not isinstance(rows,list) or len(rows)>self.max_records:raise ValueError
            index={}
            keys={'source_file','anchor_text','href','target_file','link_status',
                  'source_document_id','target_document_id','link_id','source_link_ordinal'}
            for row in rows:
                if not isinstance(row,dict) or set(row)!=keys:raise ValueError
                item=LinkOccurrence.model_validate(dict(source_file=row['source_file'],target_file=row['target_file'],
                    source_document_id=row['source_document_id'],target_document_id=row['target_document_id'],
                    raw_url=row['href'],anchor_text=row['anchor_text'],resolution_status=row['link_status'],
                    link_id=row['link_id'],source_link_ordinal=row['source_link_ordinal']))
                bucket=index.setdefault(item.source_document_id,[])
                if item.source_link_ordinal!=len(bucket)+1:raise ValueError
                bucket.append(item)
            return OutgoingLinkSnapshot(source_document_id=source_document_id,
                registry_sha256=hashlib.sha256(data).hexdigest(),occurrences=tuple(index.get(source_document_id,[])))
        except (ValueError,TypeError,KeyError,RecursionError):
            raise LinkRegistryError('LINK_REGISTRY_INVALID') from None
