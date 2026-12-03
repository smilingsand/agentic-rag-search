"""Only post-dispatch delivered A4 content can create evidence receipts."""
import json
import uuid
from contextlib import nullcontext,ExitStack

from agentic_rag.repository.models import DocumentPosition, EvidenceReference, _EVIDENCE_TOKEN
from agentic_rag.repository.published import PublishedDocumentRepository
from .dispatcher import ToolDispatcher
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.document_models import ReadRequest, FindRequest
from agentic_rag.llm.chat import parse_arguments
from .evidence_models import EvidenceItem, EvidenceError
from .safety import fingerprint
from .registration_diagnostics import registration_reason


class EvidenceLedger:
    def __init__(self, bindings, settings, *, run_id, safe, record,delivery_validator=None,compact_receipts=False):
        self.bindings=dict(bindings)
        self.settings,self.run_id,self.safe,self.record=settings,run_id,safe,record
        self.items={}; self._keys={}; self._repositories={}; self._calls={}
        self._call_kinds={}
        self._verified_records={}
        self._included_calls=set()
        self._namespace=uuid.uuid4().hex[:12]
        self.dropped_items=0
        self.validation_probes=0
        self.registration_validation_probes=0
        self.delivery_validator=delivery_validator
        self.compact_receipts=compact_receipts
        self.registration_skip_reason=None
        self.registration_skip_counts={}

    def _validated(self, tool, data, start, end, text):
        self.registration_validation_probes+=1
        repo=tool.repository
        ref=data['document_reference']; doc_id=ref['document_id']
        position=DocumentPosition(document_id=doc_id,start_line=start,end_line=end)
        md=repo.get_markdown(doc_id)
        if (md.source_integrity!='verified' or md.markdown_integrity!='verified'
            or md.document_reference.model_dump(mode='json')!=ref
            or md.artifact_sha256!=data['artifact_sha256'] or end>md.line_count):
            raise EvidenceError('EVIDENCE_REFERENCE_INVALID')
        if ''.join(md.text.splitlines(keepends=True)[start-1:end])!=text:
            raise EvidenceError('EVIDENCE_TEXT_MISMATCH')
        current=repo.create_evidence(position)
        if (current.artifact_sha256!=md.artifact_sha256 or current.document_reference!=md.document_reference
            or current.excerpt!='\n'.join(md.text.splitlines()[start-1:end])):
            raise EvidenceError('EVIDENCE_REFERENCE_INVALID')
        return current

    def _from_delivery(self, data, start, end, text):
        # Only used after the dispatcher's single-use, in-process delivery check.
        # The exact built-in tool produced these fields from checked asset bytes.
        if (type(start) is not int or type(end) is not int or start < 1 or end < start
                or end > data['total_lines'] or len(text.splitlines()) != end-start+1):
            raise EvidenceError('EVIDENCE_REFERENCE_INVALID')
        return EvidenceReference.model_validate(dict(document_reference=data['document_reference'],
            position=DocumentPosition(document_id=data['document_reference']['document_id'],
                                      start_line=start,end_line=end),
            artifact_sha256=data['artifact_sha256'],excerpt='\n'.join(text.splitlines())),
            context={'verified_evidence':_EVIDENCE_TOKEN})

    def _trusted_dispatch(self, tool):
        owner=getattr(self.delivery_validator, '__self__', None)
        return (type(owner) is ToolDispatcher
                and getattr(self.delivery_validator, '__func__', None) is ToolDispatcher._validate_delivery
                and owner._tools.get(next((k for k,v in self.bindings.items() if v is tool), None)) is tool
                and type(tool) in (ReadDocumentTool, FindInDocumentTool)
                and type(tool.repository) is PublishedDocumentRepository)

    def _skip_registration(self,reason):
        reason=registration_reason(reason)
        self.registration_skip_reason=reason
        self.registration_skip_counts[reason]=self.registration_skip_counts.get(reason,0)+1
        try:self.record(dict(event='evidence_registration_skipped',registration_skip_reason=reason))
        except Exception:pass  # New diagnostics must not change registration semantics.

    def decorate(self, call, result, *, max_payload_chars):
        self.registration_skip_reason=None
        tool=self.bindings.get(call.name)
        if result.status!='success':
            self._skip_registration('RESULT_NOT_SUCCESS');return result
        if result.output_limited:
            self._skip_registration('RESULT_OUTPUT_LIMITED');return result
        if not isinstance(tool,(ReadDocumentTool,FindInDocumentTool)):
            self._skip_registration('SEARCH_CANDIDATE' if call.name=='search_documents' else 'UNSUPPORTED_TOOL')
            return result
        repo=getattr(tool,'repository',None)
        operation=getattr(repo,'query_operation',None)
        trusted=self._trusted_dispatch(tool) and not result.reused
        try:
            with operation() if operation and not trusted else nullcontext():
                if trusted:repo.validate_pinned_lease()
                decorated=self._decorate(call,result,max_payload_chars=max_payload_chars, trusted=trusted)
                if trusted:repo.validate_pinned_lease()
                return decorated
        except EvidenceError:raise
        except Exception:raise EvidenceError('EVIDENCE_STALE_OR_INVALID') from None

    def _decorate(self, call, result, *, max_payload_chars, packing=False, trusted=False):
        if result.status!='success' or result.output_limited: return result
        tool=self.bindings.get(call.name)
        if not isinstance(tool,(ReadDocumentTool,FindInDocumentTool)): return result
        if not result.executed and not result.reused: raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
        try:
            if result.call_id!=call.id or result.name!=call.name: raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
            raw,error=parse_arguments(call.arguments)
            if error: raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
            dispatcher = getattr(self.delivery_validator, '__self__', None)
            if type(dispatcher) is ToolDispatcher:
                request, request_error = dispatcher.prepare(call)
                if request_error is not None: raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
            else:
                request=(ReadRequest if isinstance(tool,ReadDocumentTool) else FindRequest).model_validate(raw)
            payload=json.loads(result.payload_json)
            if payload.get('ok') is not True: raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
            data=payload['data']; staged=[]
            # Packing runs only after this invocation validated the original
            # delivery proof and every original match; proofs are single-use.
            verified=None
            if self.delivery_validator and not packing:
                delivery=self.delivery_validator(call,data)
                if type(getattr(self.delivery_validator,'__self__',None)) is ToolDispatcher:
                    verified, unredacted=delivery
                    trusted=trusted and unredacted
                else:
                    verified=delivery
                    trusted=False
            compact_read=verified is not None
            if compact_read:data=verified
            if data['document_reference']['document_id']!=request.document_id:
                raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
            if isinstance(tool,ReadDocumentTool):
                if data['mode']!=request.mode: raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
                if data['mode']=='overview':
                    self._skip_registration('READ_OVERVIEW');return result
                if not data.get('text'):
                    self._skip_registration('READ_EMPTY_TEXT');return result
                ref=(self._from_delivery(data,data['start_line'],data['end_line'],data['text']) if trusted
                     else self._validated(tool,data,data['start_line'],data['end_line'],data['text']))
                if ref.model_dump(mode='json')!=data['evidence']: raise EvidenceError('EVIDENCE_REFERENCE_INVALID')
                staged=[(ref,'read_reference')]
            else:
                if data['query']!=request.query or data['case_sensitive']!=request.case_sensitive:
                    raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
                if not data['matches']:self._skip_registration('FIND_NO_MATCHES')
                for match in data['matches']:
                    start,end=match['context_start_line'],match['context_end_line']
                    ref=(self._from_delivery(data,start,end,match['context_text']) if trusted
                         else self._validated(tool,data,start,end,match['context_text']))
                    line=match['start_line']
                    lines=(match['context_text'].splitlines() if trusted else
                           tool.repository.get_markdown(ref.document_reference.document_id).text.splitlines())
                    index=line-start if trusted else line-1
                    if (type(line) is not int or type(match['start_column']) is not int
                        or type(match['end_column']) is not int or not start<=line==match['end_line']<=end
                        or match['start_column']<1 or not match['start_column']<=match['end_column']<=len(lines[index])
                        or lines[index][match['start_column']-1:match['end_column']]!=match['matched_text']):
                        raise EvidenceError('EVIDENCE_TEXT_MISMATCH')
                    staged.append((ref,'find_context'))
            diagnostics=(self.dropped_items,self.registration_skip_reason,dict(self.registration_skip_counts))
            updates={}; new_keys={}; receipts=[]; total=sum(len(i.reference.excerpt) for i in self.items.values())
            for ref,kind in staged:
                if not ref.excerpt.strip():
                    self.dropped_items+=1
                    self._skip_registration('EMPTY_EXCERPT');continue
                key=(id(tool.repository),ref.document_reference.document_id,ref.document_reference.source_sha256,
                     ref.artifact_sha256,ref.position.start_line,ref.position.end_line,
                     ref.document_reference.published.model_dump_json() if ref.document_reference.published else None)
                eid=self._keys.get(key) or new_keys.get(key)
                if result.reused:
                    if not eid or eid not in self._calls.get(result.reused_from_call_id,set()):
                        # Cache content not previously delivered to this ledger is not independent evidence.
                        raise EvidenceError('EVIDENCE_REUSE_ORIGIN_INVALID')
                if eid:
                    item=updates.get(eid) or self.items[eid]
                    item=item.model_copy(update={'observed_call_ids':tuple(dict.fromkeys((*item.observed_call_ids,call.id)))})
                else:
                    reason=('EXCERPT_LIMIT' if len(ref.excerpt)>self.settings.max_excerpt_chars else
                            'TOTAL_EXCERPT_LIMIT' if total+len(ref.excerpt)>self.settings.max_total_excerpt_chars else
                            'ITEM_LIMIT' if len(self.items)+len(new_keys)>=self.settings.max_items else None)
                    if reason:
                        self.dropped_items+=1;self._skip_registration(reason);continue
                    eid=f'ev_{self._namespace}_{len(self.items)+len(new_keys)+1}'
                    item=EvidenceItem(evidence_id=eid,reference=ref,source_kind=kind,
                        source_tool_call_id=call.id,observed_call_ids=(call.id,),run_id=self.run_id)
                    new_keys[key]=eid; total+=len(ref.excerpt)
                updates[eid]=item
                receipts.append(dict(evidence_id=eid,document_id=ref.document_reference.document_id,
                    start_line=ref.position.start_line,end_line=ref.position.end_line,
                    artifact_sha256=ref.artifact_sha256,source_kind=item.source_kind,
                    origin_call_id=item.source_tool_call_id,observed_call_id=call.id))
                if compact_read:
                    receipts[-1].pop('origin_call_id',None);receipts[-1].pop('observed_call_id',None)
                if ref.document_reference.published and not compact_read:
                    receipts[-1]['published']=ref.document_reference.published.model_dump(mode='json')
            if not receipts:
                if packing:return None
                self.record(dict(event='evidence_registration',registered=0,dropped=self.dropped_items))
                return result
            # Deduplicate matching occurrences/context without inventing independent sources.
            payload['evidence_receipts']=list({v['evidence_id']:v for v in receipts}.values())
            encoded=self.safe.json(payload)
            projected=result.model_copy(update={'payload_json':encoded})
            if self.compact_receipts and len(encoded)>max_payload_chars:
                # Content/provenance is already verified above; only exact duplicate
                # presentation fields may be aliased before atomic registration.
                from .reading_presentation import compact_verified_read
                from .context_presentation import compact_reference_metadata
                projected=compact_verified_read(projected,safe=self.safe,record=self.record)
                projected=compact_reference_metadata(projected,safe=self.safe,record=self.record)
                encoded=projected.payload_json
            if len(encoded)>max_payload_chars:
                if packing:return None
                if isinstance(tool,FindInDocumentTool) and len(data['matches'])>1:
                    # Validate the entire original page before attempting any prefix.
                    # Each trial stages receipts without committing; measure the exact
                    # serialized payload and commit only the first fitting prefix.
                    from .find_presentation import find_prefix_payload
                    for count in range(len(data['matches'])-1,0,-1):
                        self.dropped_items,self.registration_skip_reason,self.registration_skip_counts = diagnostics[0],diagnostics[1],dict(diagnostics[2])
                        prefix=find_prefix_payload(payload,request,count)
                        prefix.pop('evidence_receipts',None)
                        trial=result.model_copy(update={'payload_json':self.safe.json(prefix)})
                        packed=self._decorate(call,trial,max_payload_chars=max_payload_chars,packing=True,trusted=trusted)
                        if packed is not None:return packed
                    self.dropped_items,self.registration_skip_reason,self.registration_skip_counts = diagnostics[0],diagnostics[1],dict(diagnostics[2])
                self.dropped_items+=len(updates)
                self._skip_registration('RECEIPT_PAYLOAD_LIMIT')
                self.record(dict(event='evidence_receipt_limit',items_not_registered=len(updates)))
                return result
            self.items.update(updates); self._keys.update(new_keys)
            for eid in updates:
                self._repositories[eid]=tool.repository
                if trusted or eid in self._verified_records:self._verified_records[eid]=updates[eid].model_dump_json()
            self._calls[call.id]=set(updates)
            self._call_kinds[call.id]='read_reference' if isinstance(tool,ReadDocumentTool) else 'find_context'
            self.record(dict(event='evidence_registration',call_id=call.id,
                evidence_ids=sorted(updates),reused=result.reused,total_items=len(self.items),
                receipt_chars=len(encoded)-len(result.payload_json),dropped=self.dropped_items))
            return projected.model_copy(update={'payload_json':encoded})
        except EvidenceError: raise
        except Exception: raise EvidenceError('EVIDENCE_REFERENCE_INVALID') from None

    def validate_all(self):
        try:
            with ExitStack() as stack:
                for repo in {id(r):r for r in self._repositories.values()}.values():
                    repo_items=[eid for eid,r in self._repositories.items() if r is repo]
                    if repo_items and all(eid in self._verified_records for eid in repo_items):
                        repo.validate_pinned_lease()
                    else:
                        operation=getattr(repo,'query_operation',None)
                        if operation:stack.enter_context(operation())
                return self._validate_all()
        except EvidenceError:raise
        except Exception:raise EvidenceError('EVIDENCE_STALE_OR_INVALID') from None

    def _validate_all(self):
        for eid,item in self.items.items():
            self.validation_probes+=1
            try:
                repo=self._repositories[eid]
                if eid in self._verified_records:
                    if item.run_id!=self.run_id or item.model_dump_json()!=self._verified_records[eid]:raise ValueError
                    continue
                current=repo.create_evidence(item.reference.position)
                if (item.run_id!=self.run_id or current.model_dump()!=item.reference.model_dump()
                    or repo.get_document(current.document_reference.document_id).document_reference!=current.document_reference):
                    raise ValueError
            except Exception: raise EvidenceError('EVIDENCE_STALE_OR_INVALID') from None

    def note_provider_request(self, messages):
        # A provider invocation is observable; remote receipt/understanding is not.
        self._included_calls.update(m.tool_call_id for m in messages if m.role=='tool' and m.tool_call_id in self._calls)

    def audit(self, links=None):
        return dict(item_count=len(self.items),registration_skip_counts=dict(self.registration_skip_counts),total_excerpt_chars=sum(len(i.reference.excerpt) for i in self.items.values()),
            dropped_items=self.dropped_items,final_validation_probes=self.validation_probes,
            registration_validation_probes=self.registration_validation_probes,
            items=[dict(evidence_id=eid,document_reference=i.reference.document_reference.model_dump(mode='json'),
                artifact_sha256=i.reference.artifact_sha256,start_line=i.reference.position.start_line,
                end_line=i.reference.position.end_line,source_kind=i.source_kind,source_tool_call_id=i.source_tool_call_id,
                observed_call_ids=list(i.observed_call_ids),excerpt_summary=fingerprint(i.reference.excerpt),
                source_events=[dict(call_id=cid,source_kind=self._call_kinds[cid]) for cid in i.observed_call_ids],
                record_status='included_in_provider_request' if set(i.observed_call_ids)&self._included_calls else 'obtained_not_yet_in_provider_request',
                included_call_ids=[cid for cid in i.observed_call_ids if cid in self._included_calls],
                requirement_ids=sorted((links or {}).get(eid,set()))) for eid,i in self.items.items()])
