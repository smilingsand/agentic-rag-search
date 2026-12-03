"""Opt-in, content-free M4 diagnostics using the existing bounded debug writer.

Only fixed categories and structural numbers reach DebugTrace._write. Never
pass requests, full results, exceptions, references or document text to it.
Agent and Presentation use the same content-free observation hooks.
"""
import re
from datetime import datetime,timezone
from pathlib import Path
from time import perf_counter

from agentic_rag.agent.registration_diagnostics import registration_reason,READ_MODES,REGISTRATION_METRICS
from agentic_rag.query_timing import TIMES, COUNTS, collect, metrics as timing_metrics
from agentic_rag.config import ConfigurationError, runtime_value, configuration_root

PROJECT_ROOT=Path(__file__).resolve().parents[2]
from agentic_rag.debug_run import DEBUG_ROOT, current_run
OUTPUT_DIR=DEBUG_ROOT
ACTIONS=frozenset({'open','search','read','find','status','renew','close','input','web',
                   'search_documents','read_document','find_in_document','follow_document_links','agent_tool','presentation'})
METRICS=frozenset({'elapsed_ms','query_chars','total','result_count','match_count','start_line','end_line',
                   'output_chars','has_more','tool_calls','failure_count','model_calls','evidence_count',
                   'known_total_tokens','prompt_token_reserve','remaining_completion_tokens','tool_failure_count','payload_chars','context_compactions','context_before_chars','context_after_chars',
                   'prompt_reserve_before','prompt_reserve_after','evidence_dropped_items','evidence_registration_probes','receipt_count','registration_skip_total','output_limited',
                   'prompt_wire_bytes','prompt_message_bytes','prompt_tool_bytes','prompt_overhead_tokens','usage_anchor_used','actual_prompt_tokens','closing_evidence_count','closing_candidate_count','closing_min_prompt_reserve','closing_min_chars','closing_budget_rejections','closing_char_rejections','prompt_token_estimate','upper_uncertainty','guidance_count','guidance_chars','remaining','continuation_reserve','closing_reserve','completion_floor'}) | TIMES | COUNTS | REGISTRATION_METRICS
ERROR_TYPES=frozenset({'ValueError','TypeError','ValidationError','RepositoryError','DocumentToolError',
    'SearchToolError','KBScopeViolation','StaleQuerySession','SessionConflict','QueryWebError',
    'ConfigurationError','IndexNotVerified','M3AHTTPError','OSError','TimeoutError'})

ERROR_CODES=frozenset({'TOOL_EXECUTION_FAILED','TOOL_RESULT_LIMIT_EXCEEDED','TOKEN_LIMIT',
    'TOOL_ERRORS_WITH_TOKEN_LIMIT','INVALID_READ_REQUEST','INVALID_FIND_REQUEST',
    'INVALID_DOCUMENT_POSITION','DOCUMENT_TOO_LARGE','READ_OUTPUT_LIMIT_EXCEEDED',
    'FIND_OUTPUT_LIMIT_EXCEEDED','DOCUMENT_READ_FAILED','DOCUMENT_INTEGRITY_FAILED',
    'SECTION_NOT_FOUND','DOCUMENT_VERSION_CHANGED','DOCUMENT_NOT_FOUND',
    'SEARCH_RESPONSE_INVALID','RETRIEVAL_UNAVAILABLE','EVIDENCE_REFERENCE_INVALID',
    'EVIDENCE_PROVENANCE_INVALID','EVIDENCE_STALE_OR_INVALID','EVIDENCE_TEXT_MISMATCH',
    'EVIDENCE_PRESENTATION_LIMIT','EVIDENCE_RECEIPT_PAYLOAD_LIMIT','DUPLICATE_SEARCH'})


def debug_enabled(value=None):
    """DEBUG reads project .env with process override; absent/blank is False."""
    value=runtime_value('DEBUG','False') if value is None else value
    if not isinstance(value,str):raise ConfigurationError('DEBUG must be True/False or On/Off')
    flag=value.strip().casefold()
    if flag in ('true','on'):return True
    if flag in ('false','off',''):return False
    raise ConfigurationError('DEBUG must be True/False or On/Off')


class QueryDebug:
    def __init__(self,enabled=False,*,root=PROJECT_ROOT):
        self._trace=None
        self.enabled=enabled
        self.root=Path(root)
        self.bind_run()

    def bind_run(self):
        self._trace=None
        enabled=self.enabled
        root=self.root
        if enabled:
            # Reuse atomic replacement, quota, private ACL, path/link checks and
            # best-effort failure semantics. Raw LLM capture remains disabled.
            from agentic_rag.llm.diagnostic_policy import TracePolicy
            from agentic_rag.llm.debug_trace import trace_for_run
            config=TracePolicy(enabled=True,local_development=True,output_dir=OUTPUT_DIR,
                capture_requests=False,capture_responses=False,capture_validation_errors=False,
                max_file_size_mb=1,max_total_size_mb=5)
            try:self._trace=trace_for_run(config,Path(root),'query','no_llm','')
            except Exception:pass

    @classmethod
    def from_environment(cls):return cls(debug_enabled(),root=configuration_root())

    def record_tool(self,action,outcome,*,error_type=None,error_code=None,phase=None,budget_stage=None,registration_skip_reason=None,read_mode=None,stop_reason=None,diagnostic_id=None,capture_id=None,**metrics):
        """Whitelist hook: arbitrary tool payloads/keys are never serialized."""
        if self._trace is None:return
        event=dict(format='query-debug-v1',action=action if isinstance(action,str) and action in ACTIONS else 'invalid',
                   outcome=outcome if isinstance(outcome,str) and outcome in ('ok','failed') else 'failed')
        if registration_skip_reason is not None:event['registration_skip_reason']=registration_reason(registration_skip_reason)
        if phase=='agent_pipeline':
            event['registration_skip_reason']=registration_reason(registration_skip_reason) if registration_skip_reason is not None else None
            event['read_mode']=read_mode if isinstance(read_mode,str) and read_mode in READ_MODES else None
        if error_code is not None:event['error_code']=error_code if isinstance(error_code,str) and error_code in ERROR_CODES else 'OTHER_ERROR'
        if isinstance(phase,str) and phase in {'dispatcher','agent_pipeline','budget_admission','context_window','evidence_guidance','guidance_delivery'}:event['phase']=phase
        if isinstance(budget_stage,str) and budget_stage in {'before_compaction','after_compaction','closing','closing_refused','selected','actual_usage','continuation_decision'}:event['budget_stage']=budget_stage
        for key, allowed in {
            'estimator_mode': {'wire_bound','prefix_bound','observed_overlap','observed_close'},
            'anchor_status': {'unavailable','controls_changed','history_rewritten','exact_prefix','rewritten_overlap','close_calibration'},
            'guidance_stage': {'created','sent','dropped'},
            'selection_stage': {'candidates','matched_headings','unfiltered_overviews','progressive_overview','navigation','coverage'},
            'decision': {'two_requests','one_bounded_continuation','close'},
            'reason': {'closing_request_not_guaranteed','budget'},
        }.items():
            if isinstance(metrics.get(key),str) and metrics[key] in allowed:event[key]=metrics[key]
        event['timestamp']=datetime.now(timezone.utc).isoformat()
        event['run_id']=self._trace.run_id
        event['diagnostic_id']=self._trace.run_context.diagnostic_id
        if isinstance(stop_reason,str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,79}',stop_reason):event['stop_reason']=stop_reason
        if isinstance(diagnostic_id,str) and re.fullmatch(r'a52-[0-9a-f]{32}',diagnostic_id):event['diagnostic_id']=diagnostic_id
        if isinstance(capture_id,str) and re.fullmatch(r'run_[0-9]{8}T[0-9]{6}_[0-9a-f]{32}',capture_id):event['capture_id']=capture_id
        if error_type is not None:
            event['error_type']=error_type if isinstance(error_type,str) and error_type in ERROR_TYPES else 'Exception'
        for name in METRICS:
            value=metrics.get(name)
            if name in {'has_more','output_limited'}:
                if type(value) is bool:event[name]=value
            elif type(value) is int and 0<=value<=10**12:event[name]=value
        try:
            with self._trace._mutex:
                if self._trace.event_sequence>=256:return
                self._trace.event_sequence+=1
                self._trace._write(f'event_{self._trace.event_sequence:04d}.json',event)
        except Exception:
            pass  # diagnostics must never alter the query result or emit paths

    def fault(self,action,exc):
        self.record_tool(action,'failed',error_type=type(exc).__name__)

    def observe(self,action,operation,*,payload=None):
        if self._trace is None:return operation()
        start=perf_counter()
        metrics={}
        if isinstance(payload,dict) and isinstance(payload.get('query'),str):
            metrics['query_chars']=len(payload['query'])
        try:
            with collect(True) as timing:
                result=operation()
        except Exception as exc:
            self.record_tool(action,'failed',error_type=type(exc).__name__,
                elapsed_ms=int((perf_counter()-start)*1000),**metrics,**timing.metrics())
            raise
        metrics.update(timing.metrics())
        metrics['elapsed_ms']=int((perf_counter()-start)*1000)
        try:
            for name in ('total','start_line','end_line','output_chars','has_more'):
                value=getattr(result,name,None)
                if type(value) in (int,bool):metrics[name]=value
            for name,target in (('results','result_count'),('matches','match_count')):
                value=getattr(result,name,None)
                if isinstance(value,(list,tuple)):metrics[target]=len(value)
        except Exception:pass
        self.record_tool(action,'ok',**metrics)
        return result
