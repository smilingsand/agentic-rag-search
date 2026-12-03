"""Four read-only A4 bindings; reparse raw arguments and revalidate A4 requests."""
from time import monotonic
from contextlib import nullcontext
import hashlib
from copy import deepcopy
import json
from types import MappingProxyType

from pydantic import BaseModel, ValidationError

from agentic_rag.llm.chat import parse_arguments
from agentic_rag.llm.tool_schemas import a4_function_tools
from agentic_rag.retrieval.providers import SearchRequest
from agentic_rag.tools.document_models import ReadRequest, FindRequest, DocumentToolLimits
from agentic_rag.tools.link_models import FollowLinksRequest
from agentic_rag.tools.errors import SearchToolError
from .models import ToolResult
from agentic_rag.domain.contracts import ContractError
from .safety import SafeData, fingerprint
from agentic_rag.query_timing import tool_span, metrics, stage
from .tool_validation import model_issues, policy_issues

REQUEST_MODELS = MappingProxyType(dict(search_documents=SearchRequest, read_document=ReadRequest,
    find_in_document=FindRequest, follow_document_links=FollowLinksRequest))


class ToolDispatcher:
    def __init__(self, tools, *, max_result_chars=12000, secrets=(), clock=monotonic,
                 allowed_tools=None, operation=None, debug=None, bind_evidence=False, bounded_search=False):
        allowed=frozenset(REQUEST_MODELS) if allowed_tools is None else frozenset(allowed_tools)
        if not allowed or not allowed<=set(REQUEST_MODELS) or set(tools)!=allowed or not 1024 <= max_result_chars <= 100000:
            raise ValueError('INVALID_DISPATCHER_CONFIGURATION')
        self._tools = MappingProxyType(dict(tools))
        self.max_result_chars = max_result_chars
        self.safe = SafeData(secrets)
        self.clock = clock
        self.operation,self.debug=operation,debug
        self.validate_delivery=self._validate_delivery if bind_evidence else None
        self._deliveries={}
        self._delivery_call_ids=set()
        self.bounded_search=bounded_search

    @property
    def schemas(self):
        tools = [tool for tool in a4_function_tools(find_limits=self.document_limits('find_in_document'),
                                 read_limits=self.document_limits('read_document')) if tool.name in self._tools]
        if self.bounded_search:
            from agentic_rag.llm.tool_schemas import published_tool_schema
            tools = [published_tool_schema(tool) for tool in tools]
        return tools

    def document_limits(self, name):
        return getattr(self._tools[name], 'limits', DocumentToolLimits())

    def invalid(self, call, code, issues):
        result = self.reject(call, code)
        payload = dict(ok=False, error=dict(code=code, **issues[0], details=issues))
        return result.model_copy(update={'payload_json':self.safe.json(payload)})

    def reject(self, call, code, *, executed=False, summary=None, validation='rejected'):
        payload = dict(ok=False, error=dict(code=code), retry_hint=(
            'Request a smaller page/range. If one heading or line cannot fit, ask an administrator to adjust the output limit; no evidence text was returned.' if code in {'TOOL_RESULT_LIMIT_EXCEEDED','READ_OUTPUT_LIMIT_EXCEEDED'}
            else 'Use valid public tool arguments within the remaining budget.'))
        if summary:
            payload['location'] = {k:v for k,v in summary.items() if k in
                {'document_id','artifact_sha256','mode','start_line','end_line','has_more'}}
        return ToolResult(call_id=call.id, name=call.name, status='rejected' if not executed else 'error',
            executed=executed, validation_status=validation, error_code=code,
            summary=summary or {}, payload_json=self.safe.json(payload))

    def argument_summary(self, call):
        parsed, error = parse_arguments(call.arguments) if len(call.arguments)<=20000 else (None,'INVALID_JSON')
        if error: return dict(arguments=fingerprint(call.arguments), valid_json=False)
        summary = {k:v for k,v in parsed.items() if k in {'document_id','mode','start_line','stop_line',
            'max_lines','max_matches','max_links','top_k','heading_offset','context_lines','link_scope'}
            and isinstance(v,(str,int,bool,type(None)))}
        if 'query' in parsed: summary['query'] = fingerprint(str(parsed['query']))
        return self.safe.clean(summary)

    def for_run(self, strategy, *, question, record, safe):
        from .retrieval_session import RetrievalSession
        return RetrievalSession(self, strategy, question=question, record=record, safe=safe)

    @tool_span
    def dispatch(self, call, *, presentation=None):
        start = self.clock()
        if self.validate_delivery:
            if call.id in self._delivery_call_ids:return self.reject(call,'TOOL_CALL_ID_INVALID')
            self._delivery_call_ids.add(call.id)
        try:
            with self.operation() if self.operation else nullcontext():
                result = self._dispatch(call, presentation=presentation)
        except Exception:
            result=self.reject(call,'TOOL_EXECUTION_FAILED',executed=True)
        if self.validate_delivery and result.status=='success':
            request,error=self.prepare(call)
            if error is None:
                self._deliveries[call.id]=(call.name,request.model_dump(mode='json'),
                    self._data_hash(json.loads(result.payload_json)['data']),
                    deepcopy(result._read_delivery), result._delivery_unredacted)
        parsed, parse_error = parse_arguments(call.arguments) if len(call.arguments) <= 20000 else (None, True)
        value = parsed.get('max_headings') if not parse_error else None
        if (call.name == 'read_document' and not parse_error and parsed.get('mode') == 'overview'
                and type(value) is int and value > 50 and self.prepare(call)[1] is None):
            result = result.model_copy(update={'summary': {**result.summary,
                'max_headings_normalized_from': value, 'max_headings_normalized_to': 50}})
        if (call.name == 'read_document' and not parse_error and parsed.get('mode') == 'section'
                and type(parsed.get('max_lines')) is int and 1 <= parsed['max_lines'] <= self.document_limits(call.name).max_lines_per_call
                and self.prepare(call)[1] is None):
            result = result.model_copy(update={'summary': {**result.summary,
                'section_max_lines_adapted_from': parsed['max_lines'], 'section_max_lines_ignored': True,
                'section_server_max_lines': self.document_limits(call.name).max_lines_per_call}})
            if result.status == 'success':
                payload=json.loads(result.payload_json)
                payload['agent_argument_adaptation']='section max_lines ignored; section uses server limits, not the requested count.'
                encoded=self.safe.json(payload)
                if len(encoded)<=self.max_result_chars:
                    result=result.model_copy(update={'payload_json':encoded})
        if self.debug:
            self.debug.record_tool(call.name,'ok' if result.status=='success' else 'failed',
                phase='dispatcher',error_code=result.error_code,payload_chars=len(result.payload_json),
                elapsed_ms=int(max(0,self.clock()-start)*1000),tool_calls=1,
                dispatcher_ms=int(max(0,self.clock()-start)*1000),**metrics())
        return result.model_copy(update={'elapsed_seconds':max(0,self.clock()-start)})

    @staticmethod
    def _data_hash(data):
        return hashlib.sha256(json.dumps(data,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

    def _validate_delivery(self,call,data):
        from .evidence_models import EvidenceError
        proof=self._deliveries.pop(call.id,None)
        request,error=self.prepare(call)
        if (proof is None or error is not None or proof[:3]!=(call.name,request.model_dump(mode='json'),self._data_hash(data))):
            raise EvidenceError('EVIDENCE_PROVENANCE_INVALID')
        return deepcopy(proof[3]), proof[4]

    def prepare(self, call):
        """Reuse the same authoritative validation before strategy decisions."""
        if call.name not in self._tools:
            return None, self.reject(call,'UNKNOWN_TOOL')
        if len(call.arguments)>20000:
            return None, self.reject(call,'TOOL_ARGUMENT_LIMIT_EXCEEDED')
        parsed, error = parse_arguments(call.arguments)
        if error: return None, self.reject(call,error)
        from agentic_rag.tools.read import ReadDocumentTool
        if (call.name == 'read_document' and isinstance(self._tools[call.name], ReadDocumentTool)
                and parsed.get('mode') == 'section' and type(parsed.get('max_lines')) is int
                and 1 <= parsed['max_lines'] <= self.document_limits(call.name).max_lines_per_call):
            parsed = {k:v for k,v in parsed.items() if k != 'max_lines'}
        # Agent-only adaptation; public ReadRequest/tool validation remains strict.
        value = parsed.get('max_headings')
        if (call.name == 'read_document' and parsed.get('mode') == 'overview'
                and type(value) is int and value > 50):
            candidate = {**parsed, 'max_headings': 50}
            try:
                checked = ReadRequest.model_validate(candidate)
                if not policy_issues(call.name, checked, self.document_limits(call.name)):
                    parsed = candidate
            except (ValidationError, ValueError, TypeError):
                pass
        try:
            request = REQUEST_MODELS[call.name].model_validate(parsed)
        except ValidationError as exc:
            return None, self.invalid(call, 'TOOL_REQUEST_INVALID', model_issues(call.name, parsed, exc))
        except (ValueError, TypeError):
            return None, self.reject(call,'TOOL_REQUEST_INVALID')
        if call.name in {'find_in_document', 'read_document'}:
            issues = policy_issues(call.name, request, self.document_limits(call.name))
            if issues:
                code = 'INVALID_FIND_REQUEST' if call.name == 'find_in_document' else 'INVALID_READ_REQUEST'
                return None, self.invalid(call, code, issues)
        return request, None

    def _dispatch(self, call, *, presentation=None):
        request, error = self.prepare(call)
        if error is not None: return error
        # The provider's parsed_arguments is not trusted or used for execution.
        try:
            tool=self._tools[call.name]
            from agentic_rag.tools.read import ReadDocumentTool
            if self.bounded_search and call.name=='read_document' and isinstance(tool,ReadDocumentTool):
                response=tool.execute_published_page(request)
            else:
                response=tool.execute(request)
            read_delivery = None
            with stage('response_build_ms'):
                data = response.model_dump(mode='json') if isinstance(response,BaseModel) else response
                if not isinstance(data,dict): raise ValueError
                unredacted = self.safe.clean(data)==data
                summary = self._summary(data)
                payload = self.safe.json(dict(ok=True,data=data))
                original_chars = len(payload)
                search_projected = self.bounded_search and call.name == 'search_documents'
                if search_projected:
                    from .search_presentation import bounded_search_payload
                    try:
                        bounded=bounded_search_payload(data,safe=self.safe,max_chars=self.max_result_chars)
                    except (ValueError,TypeError,KeyError,ContractError):
                        return self.reject(call,'SEARCH_RESPONSE_INVALID',executed=True,validation='valid')
                    if bounded is None:
                        refused=self.reject(call,'TOOL_RESULT_LIMIT_EXCEEDED',executed=True,validation='valid')
                        message=dict(ok=False,error=dict(code='TOOL_RESULT_LIMIT_EXCEEDED'),
                            returned=0,available=len(data.get('results',[])),truncated=True,
                            retry_hint='Minimal Search response cannot fit the output limit. Narrow the query or ask the administrator to inspect metadata size; never invent document IDs or evidence.')
                        return refused.model_copy(update=dict(payload_json=self.safe.json(message),
                            original_payload_chars=original_chars,output_limited=True))
                    payload=self.safe.json(bounded)
                    summary=self._summary(bounded['data'])
                    summary.update({k:bounded['data'][k] for k in ('returned','available','truncated','metadata_truncated')})
                if self.bounded_search and call.name=='read_document' and data.get('text'):
                    from agentic_rag.tools.read import ReadDocumentTool
                    from .read_presentation import bounded_read
                    if isinstance(self._tools[call.name],ReadDocumentTool):
                        bounded=bounded_read(data,request,repository=self._tools[call.name].repository,
                            safe=self.safe,max_chars=self.max_result_chars,
                            line_limit=self._tools[call.name].limits.max_lines_per_call)
                        if bounded is None:
                            return self.reject(call,'READ_OUTPUT_LIMIT_EXCEEDED',executed=True,validation='valid')
                        shown,read_delivery=bounded
                        payload=self.safe.json(shown)
                        summary=self._summary(read_delivery)
                if self.bounded_search and call.name=='read_document' and data.get('mode')=='overview':
                    from .read_presentation import bounded_overview
                    bounded=bounded_overview(data,request,safe=self.safe,max_chars=self.max_result_chars)
                    if bounded is None:
                        return self.reject(call,'READ_OUTPUT_LIMIT_EXCEEDED',executed=True,validation='valid')
                    payload=self.safe.json(bounded)
                    read_delivery=data
                if call.name == 'find_in_document' and original_chars > self.max_result_chars:
                    from agentic_rag.tools.find import FindInDocumentTool
                    from .find_presentation import bounded_find_payload
                    if isinstance(self._tools[call.name], FindInDocumentTool):
                        bounded = bounded_find_payload(data, request, safe=self.safe,
                            max_chars=self.max_result_chars, call_id=call.id)
                        if bounded is not None:
                            data = bounded['data']
                            payload = self.safe.json(bounded)
                            summary = self._summary(data)
                            summary.update(truncated=True, returned_matches=len(data['matches']))
                if presentation is not None and not search_projected and read_delivery is None:
                    rendered = self.safe.json(presentation(call.name, data))
                    if len(rendered) < len(payload): payload = rendered
                if len(payload)>self.max_result_chars:
                    return self.reject(call,'TOOL_RESULT_LIMIT_EXCEEDED',executed=True,summary=summary,validation='valid').model_copy(
                        update=dict(original_payload_chars=original_chars,output_limited=True))
                result=ToolResult(call_id=call.id,name=call.name,status='success',executed=True,
                    validation_status='valid',payload_json=payload,summary=summary,original_payload_chars=original_chars,
                    presentation_chars_saved=original_chars-len(payload))
                result._read_delivery=read_delivery
                result._delivery_unredacted=unredacted
                return result
        except SearchToolError as exc:
            # Safe A4 code only; no raw exception or backend text.
            return self.reject(call,exc.code,executed=True,validation='valid')
        except Exception:
            return self.reject(call,'TOOL_EXECUTION_FAILED',executed=True,validation='valid')

    @staticmethod
    def _summary(data):
        result = {k:data[k] for k in ['artifact_sha256','registry_sha256','mode','start_line','end_line',
            'has_more','total','total_lines','total_navigation_targets'] if k in data}
        ref = data.get('document_reference') or {}
        if ref: result['document_id'] = ref.get('document_id')
        if data.get('evidence'):
            e=data['evidence']
            result['read_evidence_observed'] = dict(document_id=ref.get('document_id'),
                artifact_sha256=e.get('artifact_sha256'),position=e.get('position'))
        if 'results' in data:
            result['candidate_ids']=[r['document_id'] for r in data['results']]
        if 'matches' in data:
            result['match_count']=len(data['matches'])
        if 'links' in data:
            result['target_ids']=[r.get('target_document_id') for r in data['links']]
        return result
