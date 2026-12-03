"""Single-run navigation around A4; no query generator or evidence verifier."""
from collections import OrderedDict
from copy import deepcopy
import json

from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.retrieval.providers import validate_request
from agentic_rag.tools.errors import SearchToolError
from .safety import fingerprint


def normalize_query(query):
    # Detection only. Preserve case and forward original text to A4 unchanged.
    return ' '.join(query.split())


class RetrievalSession:
    def __init__(self, dispatcher, strategy, *, question, record, safe):
        self.base, self.settings = dispatcher, strategy
        self.record, self.safe = record, safe
        self.question_summary = fingerprint(question)
        self.queries, self.search_results = set(), OrderedDict()
        self.candidates, self.visited = set(), set()
        self.read_ranges, self.find_requests, self.followed_links = [], [], []
        self.cache = OrderedDict()
        self.signatures, self.last_query = set(), None
        self.counts = dict(search_calls=0,duplicate_queries=0,reformulations=0,
            repeated_tool_calls=0,reused_tool_results=0,cache_validation_probes=0,
            cache_invalidations=0,duplicate_read_refusals=0,actual_tool_executions=0,
            total_tool_result_chars=0,presentation_chars_saved=0,repeated_candidates=0,cache_peak_chars=0)

    def __getattr__(self, name):
        return getattr(self.base, name)

    def compact_search(self, name, data):
        value=deepcopy(data)
        inherited=set()
        for hit in value.get('results', []):
            for field in ('score_type','retrieval_method'):
                if field in hit and hit[field]==value.get(field):
                    del hit[field]; inherited.add(field)
            if hit.get('classification_preview', 'absent') is None: del hit['classification_preview']
        envelope=dict(ok=True,data=value)
        if inherited: envelope['presentation']=dict(inherited_hit_fields=sorted(inherited),removed_null_preview=True)
        return envelope

    def _refusal(self, call, code, prior_id):
        result=self.base.reject(call,code)
        payload=dict(ok=False,error=dict(code=code),previous_call_id=prior_id,historical_result_only=True,
            hint='Avoid redundant work. Inspect earlier context or change query/range for a specific gap; earlier results are historical, not freshly re-executed.')
        return result.model_copy(update=dict(payload_json=self.safe.json(payload)))

    def _key(self, call, request):
        tool=self.base._tools[call.name]
        policy=tool.limits.model_dump(mode='json') if isinstance(tool,(ReadDocumentTool,FindInDocumentTool)) else None
        # Do not redact identity keys: two distinct inputs must never collide because
        # one contains a known secret. Keys are memory-only and never enter Trace.
        return (call.name,json.dumps(request.model_dump(mode='json'),sort_keys=True,ensure_ascii=False),
                json.dumps(policy,sort_keys=True))

    def _fresh(self, call, entry):
        """Revalidate current access, source and Markdown before every reuse."""
        tool=self.base._tools[call.name]
        if not isinstance(tool,(ReadDocumentTool,FindInDocumentTool)) or tool.repository is not entry['repository']: return False
        self.counts['cache_validation_probes']+=1
        try:
            repo=tool.repository
            record=repo.get_document(entry['reference']['document_id'])
            content=repo.get_markdown(entry['reference']['document_id'])
            return (record.document_reference.model_dump(mode='json')==entry['reference']
                and content.document_reference.model_dump(mode='json')==entry['reference']
                and content.source_integrity=='verified' and content.markdown_integrity=='verified'
                and content.artifact_sha256==entry['artifact_sha256'])
        except Exception:
            # Never return cached content on an exception. Let A4 report its error.
            return False

    def _store(self, call, key, result):
        if not (self.settings.per_run_tool_result_reuse or self.settings.repeated_read_detection): return
        tool=self.base._tools[call.name]
        if not isinstance(tool,(ReadDocumentTool,FindInDocumentTool)) or result.output_limited: return
        data=json.loads(result.payload_json)['data']
        ref, version=data.get('document_reference'),data.get('artifact_sha256')
        if not ref or not version or len(result.payload_json)>self.settings.max_cached_result_chars: return
        if not self.settings.max_cached_results: return
        self.cache[key]=dict(result=result,reference=ref,artifact_sha256=version,repository=tool.repository)
        self.cache.move_to_end(key)
        def chars(): return sum(len(e['result'].payload_json) for e in self.cache.values())
        while len(self.cache)>self.settings.max_cached_results or chars()>self.settings.max_cached_result_chars:
            self.cache.popitem(last=False)
        self.counts['cache_peak_chars']=max(self.counts['cache_peak_chars'],chars())

    def dispatch(self, call):
        start=self.base.clock()
        request,error=self.base.prepare(call)
        if error is not None: return error
        tool=self.base._tools[call.name]
        if call.name=='search_documents' and isinstance(tool,SearchDocumentsTool):
            try:
                request=validate_request(request,tool.provider.limits,tool.provider.supported_strategies)
            except SearchToolError:
                # Keep A4's exact validation/error behavior, never hide it as a duplicate.
                return self._finish(self.base.dispatch(call),start)
        key=self._key(call,request)
        if key in self.signatures: self.counts['repeated_tool_calls']+=1
        self.signatures.add(key)
        query_event=None
        if call.name=='search_documents':
            normalized=normalize_query(request.query)
            search_key=(request.query,request.top_k,request.strategy)
            duplicate=search_key in self.queries
            self.counts['search_calls']+=1; self.counts['duplicate_queries']+=int(duplicate)
            reformulated=self.last_query is not None and normalized!=self.last_query
            self.counts['reformulations']+=int(reformulated)
            query_event=dict(event='query_navigation',call_id=call.id,retrieval_step=self.counts['search_calls'],
                question_summary=self.question_summary,query_summary=fingerprint(request.query),
                normalized_query_summary=fingerprint(normalized),reformulation=reformulated,
                reason_code='INITIAL_SEARCH' if self.last_query is None else 'ALTERNATE_PHRASING' if reformulated else 'FOLLOWUP_SEARCH',
                reason_source='structural_diagnostic_not_semantic_inference',
                constraints_preserved='NOT_SEMANTICALLY_VERIFIED',duplicate=duplicate)
            if self.settings.record_search_queries: query_event['query']=self.safe.clean(request.query)
            self.queries.add(search_key); self.last_query=normalized
            if self.settings.repeated_query_detection and search_key in self.search_results:
                entry=self.search_results[search_key]
                repo=getattr(tool,'repository',None)
                try:
                    # A pinned scope and a live access check are mandatory on reuse.
                    from contextlib import ExitStack
                    with ExitStack() as stack:
                        if self.base.operation: stack.enter_context(self.base.operation())
                        stack.enter_context(repo.query_operation())
                        scope=repo._scope
                        identity=tuple(getattr(scope,k) for k in ('kb_id','publication_id','generation_id','session_id','manifest_sha256'))
                        if repo is not entry['repository'] or identity!=entry['scope']:
                            raise ValueError('scope changed')
                    old=entry['result']
                    result=old.model_copy(update=dict(call_id=call.id,executed=False,reused=True,
                        reused_from_call_id=old.call_id,validation_status='valid_reused',presentation_chars_saved=0))
                    self.counts['reused_tool_results']+=1
                    self.record(dict(**query_event,decision='cache_hit',cache_reason='EXACT_REQUEST_SAME_SCOPE'))
                    return self._finish(result,start)
                except Exception:
                    self.search_results.pop(search_key,None)


        reading=call.name in {'read_document','find_in_document'}
        if reading and key in self.cache:
            entry=self.cache[key]
            if self._fresh(call,entry):
                if self.settings.per_run_tool_result_reuse:
                    old=entry['result']; payload=json.loads(old.payload_json)
                    payload['reuse']=dict(previous_call_id=old.call_id,version_revalidated=True)
                    result=old.model_copy(update=dict(call_id=call.id,name=call.name,executed=False,
                        reused=True,reused_from_call_id=old.call_id,validation_status='valid_reused',
                        payload_json=self.safe.json(payload),presentation_chars_saved=0))
                    self.counts['reused_tool_results']+=1; self._observe(call,request,result)
                    return self._finish(result,start)
                if self.settings.repeated_read_detection:
                    self.counts['duplicate_read_refusals']+=1
                    return self._finish(self._refusal(call,'DUPLICATE_DOCUMENT_OPERATION',entry['result'].call_id),start)
            else:
                del self.cache[key]; self.counts['cache_invalidations']+=1
                self.record(dict(event='cache_invalidated',call_id=call.id,name=call.name,
                                 reason_code='IDENTITY_OR_CONTENT_REVALIDATION_FAILED'))
        presentation=self.compact_search if self.settings.compact_search_presentation and call.name=='search_documents' else None
        result=self.base.dispatch(call,presentation=presentation)
        if query_event is not None:
            self.record(dict(**query_event,decision='executed',status=result.status))
            if result.status=='success' and not result.output_limited and self.settings.max_cached_results:
                try:
                    repo=tool.repository; scope=repo._scope
                    identity=tuple(getattr(scope,k) for k in ('kb_id','publication_id','generation_id','session_id','manifest_sha256'))
                    if len(result.payload_json)<=self.settings.max_cached_result_chars:
                        self.search_results[search_key]=dict(result=result,repository=repo,scope=identity)
                        while (len(self.search_results)>self.settings.max_cached_results or
                               sum(len(e['result'].payload_json) for e in self.search_results.values())>self.settings.max_cached_result_chars):
                            self.search_results.popitem(last=False)
                except (AttributeError,TypeError):
                    pass
        if result.status=='success':
            self._observe(call,request,result)
            if reading: self._store(call,key,result)
        return self._finish(result,start)

    def _finish(self, result, start):
        self.counts['actual_tool_executions']+=int(result.executed)
        self.counts['total_tool_result_chars']+=len(result.payload_json)
        self.counts['presentation_chars_saved']+=result.presentation_chars_saved
        return result.model_copy(update=dict(elapsed_seconds=max(0,self.base.clock()-start)))

    def _observe(self, call, request, result):
        data=json.loads(result.payload_json)['data']
        if call.name=='search_documents':
            ids={h['document_id'] for h in data.get('results',[])}; repeated=ids & self.candidates
            self.counts['repeated_candidates']+=len(repeated); self.candidates.update(ids)
            self.record(dict(event='candidate_navigation',call_id=call.id,
                candidate_document_ids=[h['document_id'] for h in data.get('results',[])],
                repeated_candidate_ids=sorted(repeated),candidate_evidence=False))
            return
        ref=data.get('document_reference') or {}
        if ref.get('document_id'): self.visited.add(ref['document_id'])
        if call.name=='read_document' and data.get('start_line') is not None:
            begin,end=data['start_line'],data['end_line']
            overlap=max((max(0,min(end,r['end_line'])-max(begin,r['start_line'])+1)/(end-begin+1)
                for r in self.read_ranges if r['document_id']==request.document_id
                and r['artifact_sha256']==data['artifact_sha256'] and r['mode']==request.mode),default=0)
            item=dict(document_id=request.document_id,artifact_sha256=data['artifact_sha256'],mode=request.mode,
                start_line=begin,end_line=end,maximum_prior_range_overlap_ratio=overlap,call_id=call.id,reused=result.reused)
            self.read_ranges.append(item); self.record(dict(event='reading_navigation',**item))
        elif call.name=='find_in_document':
            item=dict(document_id=request.document_id,artifact_sha256=data['artifact_sha256'],
                query_summary=fingerprint(request.query),match_count=len(data.get('matches',[])),call_id=call.id,reused=result.reused)
            self.find_requests.append(item); self.record(dict(event='find_navigation',**item))
        elif call.name=='follow_document_links':
            item=dict(document_id=request.document_id,registry_sha256=data['registry_sha256'],
                target_document_ids=[v['target_document_id'] for v in data.get('links',[]) if v.get('target_document_id')],call_id=call.id)
            self.followed_links.append(item); self.record(dict(event='link_navigation',**item))

    def statistics(self):
        return dict(**self.counts,unique_queries=len({q[0] for q in self.queries}),unique_search_requests=len(self.queries),
            candidate_document_ids=sorted(self.candidates),visited_document_ids=sorted(self.visited),
            unique_documents_visited=len(self.visited),read_ranges=self.read_ranges,find_requests=self.find_requests,
            followed_links=self.followed_links,cached_results=len(self.cache),
            cache_chars=sum(len(e['result'].payload_json) for e in self.cache.values()),question_summary=self.question_summary,
            semantic_relevance_steps='NOT_EVALUATED_A5_4_BOUNDARY')
