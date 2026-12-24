"""Sequential bounded tool-calling loop over the existing LLMProvider protocol."""
from datetime import datetime, timezone
import json
from pathlib import Path
import time
import uuid

from pydantic import ValidationError

from agentic_rag.llm.chat import ChatRequest, ChatResponse, ChatTokenUsage, Message, parse_arguments
from agentic_rag.llm.errors import LLMError
from .models import AgentRunResult, AgentSettings
from .prompts import SYSTEM_PROMPT, FINALIZATION_PROMPT
from .safety import SafeData, fingerprint
from .diagnostics import context_statistics
from .strategy_prompts import STRATEGY_PROMPT


# A refusal by size, position or argument shape carries no unverified evidence,
# so an independently verified answer may stand. Integrity, version, scope and
# execution failures are deliberately absent.
RECOVERABLE_TOOL_ERRORS = frozenset({'TOOL_RESULT_LIMIT_EXCEEDED', 'READ_OUTPUT_LIMIT_EXCEEDED',
    'FIND_OUTPUT_LIMIT_EXCEEDED', 'INVALID_DOCUMENT_POSITION', 'SECTION_NOT_FOUND',
    'INVALID_READ_REQUEST', 'INVALID_FIND_REQUEST', 'TOOL_REQUEST_INVALID'})
RETRY_DELAY_SECONDS = 2.0
MAX_RETRY_DELAY_SECONDS = 20.0


def only_recoverable_errors(errors):
    return bool(errors) and all(e.get('kind') == 'tool' and e.get('code') in RECOVERABLE_TOOL_ERRORS for e in errors)


class DocumentAgent:
    def __init__(self, llm, tools, settings=None, *, provider_max_retries=0,
                 secrets=(), trace_dir=None, clock=time.monotonic, answer_language='auto', research_protocol=None,
                 sleep=time.sleep):
        from .answer_context import validate_answer_language
        self.answer_language = validate_answer_language(answer_language)
        self.llm = llm
        self.tools = tools
        self.settings = settings or AgentSettings()
        if self.settings.max_run_total_tokens is not None and self.settings.max_total_tokens is None:
            self.settings = self.settings.model_copy(update={"max_total_tokens": self.settings.max_run_total_tokens})
        if research_protocol not in {None, 'semantic-lite-v1'}:
            raise ValueError('RESEARCH_PROTOCOL_INVALID')
        self.lite = research_protocol == 'semantic-lite-v1'
        if type(provider_max_retries) is not int or not 0<=provider_max_retries<=5:
            raise ValueError('INVALID_PROVIDER_RETRY_BOUND')
        if self.lite:
            if not self.settings.evidence.enabled:
                raise ValueError('LITE_REQUIRES_EVIDENCE')
            if provider_max_retries:
                raise ValueError('LITE_RETRIES_FORBIDDEN')
        self.retry_bound = provider_max_retries
        self.safe = SafeData(secrets)
        self.trace_dir = Path(trace_dir) if trace_dir is not None else None
        self.clock = clock
        self.sleep = sleep

    def run(self, question):
        settings = self.settings
        from agentic_rag.debug_run import current_run
        diagnostic_context=current_run()
        run_id = diagnostic_context.diagnostic_id if diagnostic_context else 'a52-'+uuid.uuid4().hex
        start = self.clock()
        deadline = start+settings.max_wall_time_seconds
        started_at = datetime.now(timezone.utc).isoformat()
        events, errors, warnings = [], [], []
        status, stop, answer = 'failed', 'INTERNAL_ERROR', None
        rounds = attempts = executed = requested = known_tokens = 0
        research_rounds = finalization_requests = 0
        navigation_calls = navigation_refusals = charged_calls = 0
        finalizing, finalized_from = False, None
        usage_fields = ChatTokenUsage.model_fields
        totals = {k:0 for k in usage_fields}
        missing = set()
        seen_ids, repeated = set(), {}
        invalid_roots = {}
        tool_errors = False
        repair_safe_rejections = set()
        messages = []
        tools = self.tools
        retrieval = None
        evidence = None
        reading = None
        tool_result_chars = 0
        presentation_chars_saved = reused_results = 0
        prompt_anchor = None
        admission = {}
        history = None
        history_stats = {}
        context_closing = False
        closing_evidence_ids = None
        acquisition = None
        coverage = None
        repair_request = None
        unreserved_continuation_used = False
        fresh_last_round_evidence = False
        goal_compact_used = False
        from .budget_package import BudgetPackage
        packages = BudgetPackage(settings, enabled=self.lite and self.retry_bound == 0
                                 and getattr(self.tools, 'bounded_search', False))

        def budget(reason):
            if reason=='TOKEN_LIMIT' and tool_errors:reason='TOOL_ERRORS_WITH_TOKEN_LIMIT'
            return 'budget_exhausted', reason

        def close_errors_safe():
            return all(e.get('kind')!='tool' or e.get('code') in RECOVERABLE_TOOL_ERRORS for e in errors)

        def record(event):
            if settings.trace_enabled: events.append(self.safe.clean(event))

        def observe_budget(request,stage,anchor=None,**extra):
            from .token_budget import prompt_components
            values=prompt_components(request,anchor,allow_rewrite=True,allow_close=stage=='closing')
            try:
                debug=getattr(self.tools,'debug',None)
                if debug:debug.record_tool('agent_tool','ok',phase='budget_admission',budget_stage=stage,
                    known_total_tokens=known_tokens,**values,**extra)
            except Exception:pass

        def can_finalize(reason=None):
            if self.lite and (reason not in {'LLM_ROUND_LIMIT', 'TOOL_CALL_LIMIT',
                    'REPEATED_TOOL_CALL_LIMIT', 'REPEATED_INVALID_TOOL_ARGUMENT'}
                    or tool_errors or (evidence and evidence.validation_status == 'invalid')):
                return False  # Budgeted close only; no Lite format/length repair or tool-error recovery.
            mandatory = self.lite and reason == 'LLM_ROUND_LIMIT' and fresh_last_round_evidence
            if mandatory:
                return finalization_requests == 0
            return settings.allow_finalization and finalization_requests < settings.max_finalization_requests

        def finalization_prompt(reason):
            if self.lite and evidence:
                return evidence.finalization_prompt(reason)
            prompt=FINALIZATION_PROMPT
            if evidence:
                from .evidence_prompts import finalization_evidence_prompt
                prompt+='\n'+finalization_evidence_prompt(question,compact=True)+'\nTrigger: '+reason
                prompt+='\nEstablished requirements: '+self.safe.json([
                    r.model_dump() for r in evidence.requirements.values()])
            return prompt

        def start_finalization(reason):
            messages.append(Message(role='system', content=finalization_prompt(reason)))
            record(dict(event='finalization_started', reason=reason,
                        kind='recovery_length' if reason=='RESEARCH_OUTPUT_LENGTH' else
                             'recovery_json' if reason.startswith('FINAL_OUTPUT_') else 'budget',
                        json_mode_requested=bool(evidence)))

        def validate_evidence(content):
            from .evidence_models import EvidenceError
            from .final_json import diagnostic, correlate_debug
            error=None
            try:
                evidence.validate_final_evidence_output(content,finalization=finalizing,
                    **({'allowed_evidence_ids':closing_evidence_ids} if context_closing else {}))
            except EvidenceError as exc:
                error=exc
            values=evidence.diagnostic(content,error) if self.lite else diagnostic(content,error)
            phase='finalization' if finalizing else 'final'
            request_id,wire=correlate_debug(self.llm,phase=phase,values=values,record=record)
            record(dict(event='final_output_validation',phase=phase,round=rounds,
                        request_phase='finalization' if finalizing else 'research',
                        request_id=request_id or response.request_id,debug_request_id=request_id,
                        provider_request_id=response.request_id,
                        finalization_trigger=finalized_from,
                        json_mode_requested=request.response_format is not None,
                        json_mode_sent=(wire.get('response_format')=={'type':'json_object'}) if wire else None,
                        evidence_validation_result='passed' if error is None else 'rejected',
                        grounded_answer_status='ready_to_render' if error is None else 'not_produced',
                        finalization_requests=finalization_requests,**values))
            if error is not None: raise error

        def start_lite_repair(reason):
            nonlocal repair_request, finalizing, finalized_from, messages, context_closing, closing_evidence_ids
            if not self.lite:
                return False
            remaining = None if settings.max_total_tokens is None else settings.max_total_tokens-known_tokens
            if remaining is not None and settings.max_run_total_tokens is not None:
                remaining=min(remaining,settings.max_run_total_tokens-known_tokens)
            details=dict(reason=reason, attempts=attempts, max_llm_attempts=settings.max_llm_attempts,
                finalization_requests=finalization_requests, max_finalization_requests=settings.max_finalization_requests,
                max_lite_repair_attempts=settings.max_lite_repair_attempts, remaining_tokens=remaining,
                receipt_count=len(ledger.items), remaining_seconds=max(0,deadline-self.clock()))
            rejection = ('REPAIR_ALREADY_USED' if repair_request is not None else
                'FINALIZATION_TRIGGER_UNSUPPORTED' if finalizing and reason not in {'EMPTY_FINAL_ANSWER', 'LITE_ANSWERS_INVALID', 'LITE_FORMAT_INVALID'} else
                'REPAIR_DISABLED' if not settings.max_lite_repair_attempts else
                'LLM_ATTEMPT_LIMIT' if attempts+self.retry_bound+1>settings.max_llm_attempts else
                'PRIOR_TOOL_OR_EVIDENCE_ERROR' if (tool_errors and reason != 'LITE_ANSWERS_INVALID' and not
                    (reason == 'LITE_FORMAT_INVALID' and all(e.get('kind') == 'tool' and e.get('call_id') in repair_safe_rejections for e in errors))) or not close_errors_safe() or evidence.validation_status=='invalid' else
                'TOKEN_USAGE_UNAVAILABLE' if remaining is None or 'total_tokens' in missing else
                'WALL_TIME_LIMIT' if details['remaining_seconds']<=0 else None)
            if rejection:
                record(dict(event='lite_repair_decision',decision='rejected',rejection_reason=rejection,**details))
                return False
            from .lite_repair import build_lite_repair
            from .evidence_models import EvidenceError
            try:
                repair_request,ids=build_lite_repair(request,ledger,evidence.requirements,self.safe,
                    reason=reason,remaining=remaining,max_chars=settings.max_context_chars,anchor=prompt_anchor,
                    coverage=coverage.snapshot(ledger) if coverage else None)
            except EvidenceError:
                record(dict(event='lite_repair_decision',decision='rejected',rejection_reason='EVIDENCE_INVALID',**details))
                raise
            if repair_request is None:
                record(dict(event='lite_repair_unavailable',reason=reason))
                record(dict(event='lite_repair_decision',decision='rejected',rejection_reason='BUDGET_OR_CONTEXT_LIMIT',**details))
                return False
            finalizing=True; finalized_from=reason; context_closing=True; continuation_selected=False; closing_evidence_ids=ids
            messages=repair_request.messages
            record(dict(event='lite_repair_started',reason=reason,selected_evidence_count=len(ids)))
            record(dict(event='lite_repair_decision',decision='accepted',selected_evidence_count=len(ids),**details))
            return True

        try:
            if not isinstance(question,str) or not question.strip() or len(question)>settings.max_question_chars:
                stop='INVALID_QUESTION'
            else:
                question = self.safe.clean(question)
                if self.lite:
                    from .lite_runtime import LITE_SYSTEM_PROMPT
                    prompt = LITE_SYSTEM_PROMPT
                else:
                    prompt=SYSTEM_PROMPT
                strategy=settings.retrieval_strategy
                if settings.evidence.enabled:
                    from .reading_presentation import ReadingPresentation
                    reading=ReadingPresentation(tools,record=record)
                    tools=reading
                    from .evidence_ledger import EvidenceLedger
                    from .evidence_assessment import EvidenceAssessment
                    from .evidence_prompts import evidence_prompt
                    from .receipt_presentation import ReceiptPresentation
                    receipt_presentation=ReceiptPresentation(safe=self.safe,record=record)
                    ledger=EvidenceLedger(tools._tools,settings.evidence,run_id=run_id,safe=self.safe,
                                          record=receipt_presentation.ledger_event,
                                          delivery_validator=getattr(tools,'validate_delivery',None),compact_receipts=self.lite)
                    if self.lite:
                        from .lite_runtime import ResearchLiteState, lite_prompt
                        evidence=ResearchLiteState(question,ledger,settings.evidence,record=record,
                                                   max_answer_chars=settings.max_answer_chars)
                        prompt+='\n'+lite_prompt(question,settings.evidence)
                        if evidence.goal_discovery_guidance():
                            prompt=prompt.replace('During tool calls omit content or provide only JSON {"requirements":["additional question to answer"]}.',
                                'During tool calls omit content or provide the optional goals or goal_states JSON described below.')
                            if evidence.goals:
                                prompt+='\n'+evidence.goal_guidance()
                            prompt+='\n'+evidence.goal_discovery_guidance()
                        record(dict(event='semantic_runtime_mode',mode='semantic-lite-v1',
                            research_limit=settings.max_llm_rounds,attempt_limit=settings.max_llm_attempts,
                            tool_limit=settings.max_tool_calls,payload_limit=settings.max_tool_result_chars))
                    else:
                        evidence=EvidenceAssessment(question,ledger,settings.evidence,record=record)
                        prompt+='\n'+evidence_prompt(settings.evidence,question=question)
                    strategy=strategy.model_copy(update={'enabled':True})
                if strategy.enabled:
                    retrieval=tools.for_run(strategy,question=question,record=record,safe=self.safe)
                    tools=retrieval
                    if strategy.query_guidance_enabled: prompt+='\n'+STRATEGY_PROMPT
                messages = [Message(role='system',content=prompt),Message(role='user',content=question)]
                if self.lite:
                    from .history_window import HistoryWindow
                    history=HistoryWindow(ledger,self.safe)
                    if getattr(self.tools,'bounded_search',False):
                        from .evidence_acquisition import EvidenceAcquisition
                        acquisition=EvidenceAcquisition()
                        from .evidence_acquisition import SourceCoverage
                        coverage=SourceCoverage(question,self.tools)
                while True:
                    continuation_selected=False
                    remaining = deadline-self.clock()
                    if remaining<=0:
                        status,stop=budget('WALL_TIME_LIMIT'); break
                    # Try one compact, tool-capable request before a token-pressure
                    # package decision can force close. Never spend the close reserve.
                    if (self.lite and not finalizing and not goal_compact_used and evidence.goals
                            and any(g['status'] in {'PENDING', 'INCOMPLETE'} for g in evidence.goals.values())
                            and packages.candidates and ledger.items and not tool_errors
                            and not ({'prompt_tokens','completion_tokens','total_tokens'} & missing)
                            and research_rounds + 1 < settings.max_llm_rounds
                            and attempts + 1 < settings.max_llm_attempts and charged_calls < settings.max_tool_calls
                            and settings.max_total_tokens is not None):
                        from .budget_close import bounded_close, research_continuation
                        from .token_budget import prompt_envelope
                        probe = ChatRequest(messages=messages, tools=tools.schemas, response_format='json_object',
                            max_output_tokens=settings.max_output_tokens, timeout_seconds=min(600, remaining))
                        floor = settings.budget_packages.closing_completion_tokens
                        remaining_budget = settings.max_total_tokens-known_tokens
                        if settings.max_run_total_tokens is not None:
                            remaining_budget = min(remaining_budget, settings.max_run_total_tokens-known_tokens-
                                                   settings.budget_packages.answer_reserve_tokens)
                        close, _ = bounded_close(probe, ledger, evidence.requirements, self.safe,
                            prompt_budget=remaining_budget-floor, max_chars=settings.max_context_chars, anchor=prompt_anchor)
                        if close is not None:
                            close_cost = prompt_envelope(close, prompt_anchor, allow_close=True)
                            original_cost = prompt_envelope(probe, prompt_anchor, allow_rewrite=True)
                            if original_cost + close_cost + 2*floor > remaining_budget:
                                compact = research_continuation(probe, ledger, evidence.requirements, self.safe,
                                    coverage=None, max_chars=settings.max_context_chars,
                                    goal_guidance=evidence.goal_guidance(), candidate_ids=packages.candidates)
                                if compact is not None:
                                    compact_cost = prompt_envelope(compact)
                                    if compact_cost < original_cost and compact_cost + close_cost + 2*floor <= remaining_budget:
                                        ledger.validate_all()
                                        messages = compact.messages
                                        goal_compact_used = True
                                        record(dict(event='goal_compact_continuation', research_reserve=compact_cost,
                                            closing_reserve=close_cost, remaining=remaining_budget))
                    token_pressure = False
                    if not finalizing and packages.enabled and ledger.items:
                        from .token_budget import prompt_envelope
                        probe = ChatRequest(messages=messages, tools=tools.schemas,
                            response_format='json_object', max_output_tokens=settings.max_output_tokens,
                            timeout_seconds=min(600, remaining))
                        floor = settings.budget_packages.closing_completion_tokens
                        from .budget_close import bounded_close
                        final_cap = packages.caps['max_total_tokens']
                        close_probe, _ = bounded_close(probe, ledger, evidence.requirements, self.safe,
                            prompt_budget=final_cap-known_tokens-floor,
                            max_chars=settings.max_context_chars, anchor=prompt_anchor)
                        close_estimate = (prompt_envelope(close_probe, prompt_anchor, allow_close=True)
                                          if close_probe is not None else 0)
                        token_pressure = (prompt_envelope(probe, prompt_anchor, allow_rewrite=True)
                            + close_estimate + 2*floor >= settings.max_total_tokens-known_tokens)
                    near_limit = (not finalizing and packages.enabled and
                        (token_pressure or research_rounds >= settings.max_llm_rounds or
                         attempts + 1 >= settings.max_llm_attempts or
                         charged_calls >= settings.max_tool_calls - 1))
                    if near_limit:
                        from .budget_close import bounded_close
                        from .token_budget import prompt_envelope
                        preview_schemas = tools.schemas
                        if acquisition:
                            from agentic_rag.llm.tool_schemas import acquisition_tool_schemas
                            preview_schemas = acquisition_tool_schemas(preview_schemas,
                                find_cursor_available=acquisition.find_cursor_available)
                        preview = ChatRequest(messages=messages, tools=preview_schemas,
                            response_format='json_object', max_output_tokens=settings.max_output_tokens,
                            timeout_seconds=min(600, remaining))
                        reserve_ok = False
                        package_research_reserve = package_close_reserve = None
                        close = None
                        close_ids = frozenset()
                        proposed_cap = (packages.levels[packages.packages]['max_total_tokens']
                            if packages.packages < len(packages.levels) else settings.max_total_tokens)
                        floor = settings.budget_packages.closing_completion_tokens
                        if ledger.items and not tool_errors and not ({'prompt_tokens','completion_tokens','total_tokens'} & missing):
                            close, close_ids = bounded_close(preview, ledger, evidence.requirements, self.safe,
                                prompt_budget=proposed_cap-known_tokens-floor,
                                max_chars=settings.max_context_chars, anchor=prompt_anchor)
                            if close is not None:
                                package_research_reserve = prompt_envelope(preview, prompt_anchor, allow_rewrite=True)
                                package_close_reserve = prompt_envelope(close, prompt_anchor, allow_close=True)
                                reserve_ok = (package_research_reserve + floor +
                                    package_close_reserve + floor
                                    <= proposed_cap-known_tokens and remaining > settings.budget_packages.min_remaining_seconds)
                        previous = settings
                        settings = packages.decide(settings, receipt_count=len(ledger.items),
                            reserve_ok=reserve_ok, healthy=not tool_errors and
                            evidence.validation_status != 'invalid' and not ({'prompt_tokens','completion_tokens','total_tokens'} & missing))
                        packages.events[-1].update(known_total_tokens=known_tokens,
                            research_budget=settings.max_total_tokens, run_budget=settings.max_run_total_tokens,
                            research_reserve=package_research_reserve, closing_reserve=package_close_reserve)
                        record(dict(event='budget_package', research_reserve=package_research_reserve,
                            closing_reserve=package_close_reserve, remaining_tokens=settings.max_total_tokens-known_tokens,
                            known_total_tokens=known_tokens, token_pressure=token_pressure,
                            **{k:v for k,v in packages.events[-1].items() if k not in {'known_total_tokens','research_reserve','closing_reserve'}}))
                        if (settings is previous and attempts < settings.max_llm_attempts
                                and not tool_errors and evidence.validation_status != 'invalid'):
                            # Use the reserved request for an answer, not a rejected tool batch.
                            finalizing, finalized_from = True, 'PACKAGE_LIMIT'
                            close, close_ids = bounded_close(preview, ledger, evidence.requirements, self.safe,
                                prompt_budget=settings.max_total_tokens-known_tokens-floor,
                                max_chars=settings.max_context_chars, anchor=prompt_anchor) if ledger.items else (None, frozenset())
                            if close is not None:
                                ledger.validate_all()
                                messages = close.messages
                                context_closing = True
                                closing_evidence_ids = close_ids
                                record(dict(event='budget_reserved_for_closing', reason='PACKAGE_LIMIT',
                                    selected_evidence_count=len(close_ids)))
                            else:
                                start_finalization(finalized_from)
                    if not finalizing and research_rounds>=settings.max_llm_rounds:
                        if can_finalize('LLM_ROUND_LIMIT'):
                            finalizing, finalized_from = True, 'LLM_ROUND_LIMIT'
                            start_finalization(finalized_from)
                        else:
                            status,stop=budget('LLM_ROUND_LIMIT'); break
                    if attempts+self.retry_bound+1>settings.max_llm_attempts:
                        status,stop=budget('LLM_ATTEMPT_LIMIT'); break
                    message_chars=len(self.safe.json([m.wire() for m in messages]))
                    token_cap = (settings.evidence.finalization_max_output_tokens
                                 if evidence and finalizing else
                                 settings.evidence.research_max_output_tokens
                                 if evidence and settings.evidence.research_max_output_tokens is not None
                                 else settings.max_output_tokens)
                    if settings.max_total_tokens is not None:
                        token_cap=min(token_cap,settings.max_total_tokens-known_tokens)
                        if token_cap<=0:
                            status,stop=budget('TOKEN_LIMIT'); break
                    schemas=tools.schemas
                    if acquisition:
                        from agentic_rag.llm.tool_schemas import acquisition_tool_schemas
                        schemas=acquisition_tool_schemas(schemas,find_cursor_available=acquisition.find_cursor_available)
                    request = ChatRequest(messages=messages,tools=[] if self.lite and finalizing else schemas,
                        tool_choice='none' if finalizing else None,
                        response_format='json_object' if self.lite or (evidence and finalizing) else None,
                        max_output_tokens=token_cap,timeout_seconds=min(600,remaining))
                    if self.lite and repair_request is not None and finalizing:
                        from .token_budget import prompt_envelope, prompt_components
                        request=repair_request.model_copy(update={'timeout_seconds':min(600,remaining)})
                        estimate=prompt_envelope(request,prompt_anchor,allow_close=True)
                        available=min(settings.max_total_tokens-known_tokens,
                            (settings.max_run_total_tokens-known_tokens) if settings.max_run_total_tokens is not None
                            else settings.max_total_tokens-known_tokens)-estimate
                        final_reserve=min(token_cap,settings.budget_packages.closing_completion_tokens)
                        if available<final_reserve:
                            record(dict(event='lite_repair_decision',decision='rejected',reason=finalized_from,
                                rejection_reason='COMPLETION_RESERVE',remaining_tokens=available,
                                completion_reserve=final_reserve,receipt_count=len(ledger.items)))
                            stop=finalized_from; break
                        token_cap=min(token_cap,available)
                        request=request.model_copy(update={'max_output_tokens':token_cap})
                        message_chars=len(self.safe.json([m.wire() for m in request.messages]))
                        admission=dict(method='prompt_reserve',**prompt_components(request,prompt_anchor,allow_close=True),
                            known_total_tokens=known_tokens,remaining_completion_tokens=token_cap,refused=False,refusal_reason=None)
                    elif self.lite and settings.max_total_tokens is not None:
                        from .token_budget import prompt_envelope, prompt_anchor_for
                        estimate = prompt_envelope(request, prompt_anchor, allow_rewrite=True)
                        from .history_window import compact_consumed_searches
                        compacted = compact_consumed_searches(messages, self.safe)
                        proposed = request.model_copy(update={'messages': compacted})
                        proposed_estimate = prompt_envelope(proposed, prompt_anchor, allow_rewrite=True)
                        if proposed_estimate < estimate:
                            messages = compacted
                            request = proposed
                            estimate = proposed_estimate
                            message_chars=len(self.safe.json([m.wire() for m in messages]))
                        closing_source=request
                        observe_budget(request,'before_compaction',prompt_anchor)
                        before_estimate=estimate
                        before_chars=message_chars
                        available = settings.max_total_tokens-known_tokens-estimate
                        final_reserve=min(token_cap,settings.budget_packages.closing_completion_tokens)
                        reserve_pressure=False
                        if ledger.items and not finalizing and close_errors_safe() and evidence.validation_status!='invalid':
                            from .budget_close import bounded_close
                            close_preview,_=bounded_close(closing_source,ledger,evidence.requirements,self.safe,
                                prompt_budget=settings.max_total_tokens-known_tokens-final_reserve,
                                max_chars=settings.max_context_chars,anchor=prompt_anchor)
                            if close_preview is not None:
                                close_cost=prompt_envelope(close_preview,prompt_anchor,allow_close=True)
                                reserve_pressure=(estimate+close_cost+2*final_reserve>
                                                  settings.max_total_tokens-known_tokens)
                        if available<final_reserve or message_chars>settings.max_context_chars or reserve_pressure:
                            from .history_window import compact_recent_navigation
                            for heading_cap in (8,4,1):
                                reduced,count=compact_recent_navigation(messages,self.safe,max_headings=heading_cap)
                                proposal=request.model_copy(update={'messages':reduced})
                                reduced_estimate=prompt_envelope(proposal,prompt_anchor,allow_rewrite=True)
                                if count and reduced_estimate<estimate:
                                    messages=reduced;request=proposal;estimate=reduced_estimate
                                    message_chars=len(self.safe.json([m.wire() for m in messages]))
                                    available=settings.max_total_tokens-known_tokens-estimate
                                    record(dict(event='navigation_history_compacted',pages=count,
                                        heading_cap=heading_cap,prompt_reserve_after=estimate))
                                    observe_budget(request,'navigation_compacted',prompt_anchor,navigation_pages=count)
                                if (available>=final_reserve and message_chars<=settings.max_context_chars and
                                    (not reserve_pressure or estimate+close_cost+2*final_reserve<=settings.max_total_tokens-known_tokens)):
                                    break
                            if (available<final_reserve or message_chars>settings.max_context_chars or
                                reserve_pressure and estimate+close_cost+2*final_reserve>settings.max_total_tokens-known_tokens):
                                from copy import deepcopy
                                previous_messages=messages
                                previous_history={k:(v if k in {"ledger", "safe", "archive"} else deepcopy(v))
                                                  for k,v in history.__dict__.items()}
                                messages,window=history.compact(messages,ledger,evidence.requirements,
                                    max_chars=min(16000,settings.max_context_chars//2))
                                if window.get('changed') and prompt_envelope(request.model_copy(update={'messages':messages}),prompt_anchor,allow_rewrite=True)>=estimate:
                                    messages=previous_messages;history.__dict__.update(previous_history)
                                    window=dict(changed=False,pending=False)
                            else:
                                window=dict(changed=False,pending=False)
                            if window.get('pending'):
                                stop='HISTORY_TOOL_RESULTS_PENDING';break
                            if window.get('changed'):
                                request=request.model_copy(update={'messages':messages})
                                message_chars=len(self.safe.json([m.wire() for m in messages]))
                                estimate=prompt_envelope(request,prompt_anchor,allow_rewrite=True)
                                available=settings.max_total_tokens-known_tokens-estimate
                            observe_budget(request,'after_compaction',prompt_anchor)
                            # A finite, trusted target gap can justify a smaller ordinary
                            # research request, with real tool pairs and Ledger excerpts.
                            if (not unreserved_continuation_used and coverage and any(row['state']=='discovered_unread' for row in coverage.snapshot(ledger))
                                    and ledger.items and not finalizing and close_errors_safe()
                                    and evidence.validation_status!='invalid'):
                                from .budget_close import research_continuation
                                continuation=research_continuation(closing_source,ledger,evidence.requirements,
                                    self.safe,coverage=coverage,max_chars=settings.max_context_chars)
                                if continuation is not None:
                                    candidate_estimate=prompt_envelope(continuation)  # full wire-byte bound
                                    if candidate_estimate<estimate:
                                        request=continuation;messages=request.messages;estimate=candidate_estimate
                                        continuation_selected=True
                                        available=settings.max_total_tokens-known_tokens-estimate
                                        message_chars=len(self.safe.json([m.wire() for m in messages]))
                                        record(dict(event='research_continuation_selected',prompt_reserve=estimate,
                                            estimator_mode='wire_bound',coverage_guidance='included'))
                            # This is an ordinary budgeted Research round, not an
                            # extra repair/finalization request. No new evidence is made.
                            if (available<final_reserve and ledger.items and not finalizing and not context_closing
                                      and close_errors_safe() and evidence.validation_status!='invalid'):
                                from .budget_close import bounded_close
                                closing_stats={}
                                proposed,selected_ids=bounded_close(closing_source,ledger,evidence.requirements,self.safe,
                                    prompt_budget=settings.max_total_tokens-known_tokens-final_reserve,
                                    max_chars=settings.max_context_chars,stats=closing_stats,anchor=prompt_anchor)
                                if proposed is not None:
                                    close_estimate=prompt_envelope(proposed,prompt_anchor,allow_close=True)
                                    observe_budget(proposed,'closing',prompt_anchor,closing_evidence_count=len(selected_ids),**closing_stats)
                                    messages=proposed.messages;request=proposed;estimate=close_estimate
                                    available=settings.max_total_tokens-known_tokens-estimate
                                    message_chars=len(self.safe.json([m.wire() for m in messages]))
                                    context_closing=True;continuation_selected=False;closing_evidence_ids=selected_ids
                                else:
                                    observe_budget(request,'closing_refused',prompt_anchor,closing_evidence_count=0,**closing_stats)
                            history_stats=dict(compactions=history.compactions,before_chars=before_chars,
                                after_chars=message_chars,prompt_reserve_before=before_estimate,
                                prompt_reserve_after=estimate,closed_for_answer=int(context_closing))
                            record(dict(event='context_window',**history_stats))
                            debug=getattr(self.tools,'debug',None)
                            if debug:debug.record_tool('agent_tool','ok' if available>=final_reserve else 'failed',
                                phase='context_window',context_compactions=history.compactions,
                                context_before_chars=before_chars,context_after_chars=message_chars,
                                prompt_reserve_before=before_estimate,prompt_reserve_after=estimate)
                        # Keep a complete verified excerpt and a minimum closing completion
                        # before spending another request on exploration. Projection never
                        # makes a sufficiency decision on behalf of the model.
                        if (ledger.items and not finalizing and not context_closing
                                  and close_errors_safe() and evidence.validation_status != 'invalid'):
                            from .budget_close import bounded_close
                            closing_stats={}
                            close, ids=bounded_close(closing_source,ledger,evidence.requirements,self.safe,
                                prompt_budget=settings.max_total_tokens-known_tokens-final_reserve,
                                max_chars=settings.max_context_chars,stats=closing_stats,anchor=prompt_anchor)
                            if close is not None:
                                close_estimate=prompt_envelope(close,prompt_anchor,allow_close=True)
                                remaining_budget=settings.max_total_tokens-known_tokens
                                two_requests=estimate+final_reserve+close_estimate+final_reserve<=remaining_budget
                                allow_one=(continuation_selected and not unreserved_continuation_used
                                    and estimate+final_reserve<=remaining_budget
                                    and research_rounds+1<settings.max_llm_rounds
                                    and attempts+1<settings.max_llm_attempts
                                    and charged_calls<settings.max_tool_calls)
                                decision=('two_requests' if two_requests else
                                    'one_bounded_continuation' if allow_one else 'close')
                                reason=('closing_request_not_guaranteed' if allow_one and not two_requests else 'budget')
                                record(dict(event='continuation_reserve_decision',remaining=remaining_budget,
                                    continuation_reserve=estimate,closing_reserve=close_estimate,
                                    completion_floor=final_reserve,decision=decision,reason=reason))
                                debug=getattr(self.tools,'debug',None)
                                if debug:debug.record_tool('agent_tool','ok',phase='budget_admission',
                                    budget_stage='continuation_decision',remaining=remaining_budget,
                                    continuation_reserve=estimate,closing_reserve=close_estimate,
                                    completion_floor=final_reserve,decision=decision,reason=reason)
                                if allow_one and not two_requests:
                                    ledger.validate_all()
                                    unreserved_continuation_used=True
                                    # Future requests are independently admitted; if no close fits,
                                    # return budget exhaustion with evidence, never fabricate an answer.
                                elif not two_requests:
                                    ledger.validate_all()
                                    request=close; messages=close.messages; estimate=close_estimate
                                    available=remaining_budget-estimate
                                    message_chars=len(self.safe.json([m.wire() for m in messages]))
                                    context_closing=True; continuation_selected=False; closing_evidence_ids=ids
                                    finalized_from='RESERVED_FOR_CLOSING'
                                    record(dict(event='budget_reserved_for_closing',closing_prompt_reserve=estimate,
                                        closing_completion_reserve=final_reserve,known_total_tokens=known_tokens))
                                    observe_budget(close,'closing',prompt_anchor,closing_evidence_count=len(ids),**closing_stats)
                                    debug=getattr(self.tools,'debug',None)
                                    if debug:debug.record_tool('agent_tool','ok',phase='budget_admission',
                                        budget_stage='closing',stop_reason='RESERVED_FOR_CLOSING')
                                else:
                                    # Limit exploratory completion too, preserving the closing reserve.
                                    available=min(available,remaining_budget-estimate-close_estimate-final_reserve)
                            elif closing_stats.get('closing_candidate_count',0):
                                # Verified evidence exists but no complete excerpt fits.
                                observe_budget(request,'closing_refused',prompt_anchor,closing_evidence_count=0,**closing_stats)
                                reason=('TOKEN_LIMIT' if closing_stats.get('closing_min_prompt_reserve',0) >
                                        settings.max_total_tokens-known_tokens-final_reserve else 'CONTEXT_LIMIT')
                                status,stop=budget(reason); break
                        from .token_budget import prompt_components
                        components=prompt_components(request, None if continuation_selected else prompt_anchor, allow_rewrite=True, allow_close=context_closing)
                        admission = dict(method='prompt_reserve', **components, known_total_tokens=known_tokens,
                            remaining_completion_tokens=max(0, available), refused=available<final_reserve,
                            refusal_reason='completion_floor' if available<final_reserve else None)
                        record(dict(event='token_budget_admission', **admission))
                        if available < final_reserve:
                            status,stop=budget('TOKEN_LIMIT')
                            debug=getattr(self.tools,'debug',None)
                            if debug:debug.record_tool('agent_tool','failed',phase='budget_admission',
                                stop_reason=stop,known_total_tokens=known_tokens,prompt_token_reserve=estimate,
                                remaining_completion_tokens=0,
                                tool_failure_count=sum(e.get('kind')=='tool' for e in errors))
                            break
                        request=request.model_copy(update={'max_output_tokens':min(token_cap,available)})
                        token_cap=request.max_output_tokens
                        observe_budget(request,'selected',None if continuation_selected else prompt_anchor,
                            remaining_completion_tokens=token_cap)
                    elif settings.max_run_total_tokens is not None:
                        # Non-Lite callers share the cumulative limit too; without a
                        # calibrated anchor use the conservative serialized-wire bound.
                        from .token_budget import prompt_envelope
                        available=settings.max_total_tokens-known_tokens-prompt_envelope(request)
                        if available < 1:
                            status,stop=budget('TOKEN_LIMIT'); break
                        token_cap=min(token_cap,available)
                        request=request.model_copy(update={'max_output_tokens':token_cap})
                    if message_chars>settings.max_context_chars:
                        status,stop=budget('CONTEXT_LIMIT'); break
                    rounds += 1
                    if finalizing: finalization_requests += 1
                    else: research_rounds += 1
                    record(dict(event='llm_request', round=rounds,
                        phase='finalization' if finalizing else 'research',
                        json_mode_requested=request.response_format is not None,
                        finalization_trigger=finalized_from if finalizing else None,
                        max_output_tokens=token_cap,
                        serialized_message_chars=message_chars,
                        function_schema_chars=len(self.safe.json([t.wire() for t in request.tools])),
                        remaining_tool_slots=max(0, settings.max_tool_calls-charged_calls),
                        **(dict(tools_disabled=True, tool_choice=request.tool_choice, tool_count=len(request.tools))
                           if self.lite and finalizing else {}),
                        **context_statistics(messages, settings.max_tool_result_chars)))
                    try:
                        if self.lite and finalizing:
                            # Prompt/trace construction also consumes time; count only a sent final request.
                            remaining = deadline-self.clock()
                            if remaining <= 0:
                                record(dict(event='finalization_not_sent', reason='WALL_TIME_LIMIT', planned_round=rounds))
                                rounds -= 1
                                finalization_requests -= 1
                                status,stop=budget('WALL_TIME_LIMIT'); break
                            request=request.model_copy(update=dict(timeout_seconds=min(request.timeout_seconds,remaining)))
                        if acquisition:
                            from .evidence_acquisition import AcquisitionGuidance
                            has_guidance=any(isinstance(m,AcquisitionGuidance) for m in request.messages)
                            had_guidance=any(isinstance(m,AcquisitionGuidance) for m in messages)
                            if has_guidance or had_guidance:
                                stage='sent' if has_guidance else 'dropped'
                                record(dict(event='evidence_guidance',guidance_stage=stage))
                                try:
                                    debug=getattr(self.tools,'debug',None)
                                    if debug:debug.record_tool('agent_tool','ok',phase='guidance_delivery',guidance_stage=stage)
                                except Exception:pass
                        if evidence: evidence.ledger.note_provider_request(request.messages)
                        try:
                            raw = self.llm.complete(request)
                        except LLMError as exc:
                            # One more try per request, only when no completion can
                            # have been produced, and always inside the attempt limit.
                            delay = max(RETRY_DELAY_SECONDS, exc.retry_after or 0)
                            if (not exc.refused_before_completion or delay > MAX_RETRY_DELAY_SECONDS
                                    or attempts+exc.retries+self.retry_bound+2 > settings.max_llm_attempts
                                    or self.clock()+delay >= deadline):
                                raise
                            attempts += exc.retries+1
                            record(dict(event='llm_retry',round=rounds,code=exc.code,
                                        http_status=exc.http_status,delay_seconds=delay))
                            self.sleep(delay)
                            remaining = deadline-self.clock()
                            if remaining <= 0: raise
                            request=request.model_copy(update=dict(
                                timeout_seconds=min(request.timeout_seconds or remaining,remaining)))
                            raw = self.llm.complete(request)
                    except LLMError as exc:
                        attempts += exc.retries+1
                        missing.update(usage_fields)
                        errors.append(dict(kind='llm',code=exc.code,category=exc.category,round=rounds,
                                           retries=exc.retries,http_status=exc.http_status))
                        record(dict(event='llm_error',**errors[-1]))
                        stop='LLM_'+exc.code; break
                    except Exception:
                        attempts += 1
                        missing.update(usage_fields)
                        errors.append(dict(kind='llm',code='PROVIDER_FAILED',round=rounds))
                        stop='LLM_PROVIDER_FAILED'; break
                    # Guidance is valid for exactly the request just sent. It must
                    # never become a historical system claim after new evidence.
                    if acquisition:
                        from .evidence_acquisition import AcquisitionGuidance
                        messages=[m for m in messages if not isinstance(m,AcquisitionGuidance)]
                    try:
                        if not isinstance(raw,ChatResponse): raise ValueError
                        response=ChatResponse.model_validate(raw.model_dump(warnings=False))
                        if (type(response.retries) is not int or response.retries<0
                                or response.elapsed_seconds<0): raise ValueError
                    except (ValueError,TypeError,AttributeError):
                        attempts+=1
                        missing.update(usage_fields)
                        stop='LLM_RESPONSE_INVALID'; break
                    attempts += response.retries+1
                    if evidence:
                        from .final_json import request_metadata
                        debug_request_id,wire=request_metadata(self.llm)
                        record(dict(event='llm_request_correlation',round=rounds,
                            request_phase='finalization' if finalizing else 'research',
                            request_id=debug_request_id or response.request_id,debug_request_id=debug_request_id,
                            provider_request_id=response.request_id,
                            json_mode_requested=request.response_format is not None,
                            json_mode_sent=(wire.get('response_format')=={'type':'json_object'}) if wire else None,
                            finalization_trigger=finalized_from if finalizing else None))
                    for field in usage_fields:
                        value=getattr(response.usage,field) if response.usage is not None else None
                        if value is None: missing.add(field)
                        else: totals[field]+=value
                    if response.usage and response.usage.total_tokens is not None:
                        known_tokens += response.usage.total_tokens
                    record(dict(event='llm_response',round=rounds,model=response.model,
                        request_phase='finalization' if finalizing else 'research',
                        response_phase='finalization' if finalizing else 'final' if response.finish_reason=='stop' and not response.tool_calls else 'research',
                        provider_request_id=response.request_id,
                        response_model=response.response_model,finish_reason=response.finish_reason,
                        elapsed_seconds=response.elapsed_seconds,retries=response.retries,
                        usage=response.usage.model_dump() if response.usage else None,
                        content_summary=fingerprint(response.content or ''),tool_call_count=len(response.tool_calls)))
                    if response.usage and all(getattr(response.usage,k) is not None for k in
                            ['prompt_tokens','completion_tokens','total_tokens']):
                        if response.usage.prompt_tokens+response.usage.completion_tokens!=response.usage.total_tokens:
                            stop='LLM_USAGE_INCONSISTENT'; break
                    if self.lite and settings.max_total_tokens is not None:
                        observe_budget(request,'actual_usage',None if context_closing else prompt_anchor,
                            **({'actual_prompt_tokens':response.usage.prompt_tokens} if response.usage and response.usage.prompt_tokens is not None else {}))
                        prompt_anchor = prompt_anchor_for(request, response.usage.prompt_tokens
                            if response.usage else None)
                    if (self.lite and admission.get('estimator_mode') in {'observed_overlap','observed_close'}
                            and response.usage and response.usage.prompt_tokens is not None
                            and response.usage.prompt_tokens>admission['prompt_token_reserve']):
                        stop='PROMPT_ESTIMATE_EXCEEDED'; break
                    if response.retries>self.retry_bound:
                        stop='PROVIDER_RETRY_BOUND_EXCEEDED'; break
                    if evidence and response.finish_reason=='length':
                        from .final_json import closed_tool_history
                        from .evidence_models import EvidenceError
                        trigger='RESEARCH_OUTPUT_LENGTH'
                        rejection=None
                        ledger_error=None
                        if finalizing: rejection='ALREADY_FINALIZING'
                        elif response.tool_calls: rejection='LENGTH_CONTAINS_TOOL_CALLS'
                        elif response.usage is None or response.usage.completion_tokens!=request.max_output_tokens:
                            rejection='OUTPUT_LIMIT_NOT_CONFIRMED'
                        elif tool_errors or evidence.validation_status=='invalid': rejection='PRIOR_PROTOCOL_OR_TOOL_REJECTION'
                        elif not closed_tool_history(messages): rejection='UNCLOSED_TOOL_CALL_IDS'
                        elif not evidence.ledger.items: rejection='NO_REGISTERED_EVIDENCE'
                        elif not can_finalize(): rejection='FINALIZATION_UNAVAILABLE'
                        elif attempts+self.retry_bound+1>settings.max_llm_attempts: rejection='LLM_ATTEMPT_LIMIT'
                        elif self.clock()>=deadline: rejection='WALL_TIME_LIMIT'
                        elif settings.max_total_tokens is not None and 'total_tokens' in missing:
                            rejection='TOKEN_USAGE_UNAVAILABLE'
                        elif settings.max_total_tokens is not None and known_tokens>=settings.max_total_tokens:
                            rejection='TOKEN_LIMIT'
                        else:
                            proposed=messages+[Message(role='system',content=finalization_prompt(trigger))]
                            if len(self.safe.json([m.wire() for m in proposed]))>settings.max_context_chars:
                                rejection='CONTEXT_LIMIT'
                            else:
                                try: evidence.ledger.validate_all()
                                except EvidenceError as exc:
                                    rejection=exc.code; ledger_error=exc
                                if rejection is None and self.clock()>=deadline: rejection='WALL_TIME_LIMIT'
                        debug_id,_=request_metadata(self.llm)
                        record(dict(event='length_recovery_eligibility',request_id=debug_id or response.request_id,
                            phase='finalization' if finalizing else 'research',round=rounds,
                            max_output_tokens=request.max_output_tokens,finish_reason=response.finish_reason,
                            completion_tokens=response.usage.completion_tokens if response.usage else None,
                            recovery_trigger=trigger,eligible=rejection is None,rejection_reason=rejection,
                            content_summary=fingerprint(response.content or ''),attempts=attempts,
                            finalization_requests=finalization_requests,ledger_items=len(evidence.ledger.items)))
                        if ledger_error is not None: raise ledger_error
                        if rejection is None:
                            # Do not append, parse, repair or trust the truncated content.
                            finalizing,finalized_from=True,trigger
                            start_finalization(trigger)
                            continue
                        if rejection in {'WALL_TIME_LIMIT','CONTEXT_LIMIT','TOKEN_LIMIT','TOKEN_USAGE_UNAVAILABLE'}:
                            status,stop=budget(rejection)
                        else: stop='LLM_FINISH_LENGTH'
                        break
                    if self.clock()>=deadline:
                        status,stop=budget('WALL_TIME_LIMIT'); break
                    if settings.max_total_tokens is not None:
                        if 'total_tokens' in missing:
                            stop='TOKEN_USAGE_UNAVAILABLE'; break
                        if (known_tokens>settings.max_total_tokens or
                                (known_tokens==settings.max_total_tokens and not (packages.enabled and response.tool_calls) and
                                 (settings.max_run_total_tokens is None or response.tool_calls
                                  or response.finish_reason!='stop'))):
                            status,stop=budget('TOKEN_LIMIT'); break
                    calls=response.tool_calls
                    if (finalizing or context_closing) and calls:
                        record(dict(event='finalization_tool_call_rejected',count=len(calls),round=rounds))
                        stop='FINALIZATION_TOOL_CALLS_FORBIDDEN'; break
                    if response.finish_reason=='stop' and not calls:
                        if not response.content or not response.content.strip():
                            if start_lite_repair('EMPTY_FINAL_ANSWER'): continue
                            stop='EMPTY_FINAL_ANSWER'; break
                        if evidence:
                            if self.lite and (context_closing or finalizing):
                                evidence.mark_incomplete()
                            from .grounded_answer import render_grounded_answer
                            from .evidence_models import EvidenceError
                            from .final_json import can_recover_format
                            try:
                                validate_evidence(response.content)
                            except EvidenceError as exc:
                                from agentic_rag.output_adapter.parsing import parse_json_content
                                obj, parse_error, _, _ = parse_json_content(response.content, normalize_controls=True)
                                empty_answers = (exc.code == 'LITE_ANSWERS_INVALID' and not parse_error
                                                 and set(obj) in ({'answers'}, {'answers','answer_status'})
                                                 and obj.get('answers') == [])
                                if (exc.code in {'LITE_UNSOURCED_ANSWER','LITE_FORMAT_INVALID'} or empty_answers) and start_lite_repair(exc.code):
                                    continue
                                recoverable = evidence.can_recover_format(exc) if self.lite else can_recover_format(exc)
                                if not finalizing and recoverable:
                                    reason=('FINAL_OUTPUT_INVALID_JSON' if exc.diagnostic['json_parse_error_category']
                                            else 'FINAL_OUTPUT_SCHEMA_INVALID')
                                    if can_finalize() and attempts+self.retry_bound+1<=settings.max_llm_attempts:
                                        finalizing,finalized_from=True,reason
                                        start_finalization(reason)
                                        continue
                                    record(dict(event='finalization_unavailable',reason=reason,
                                        code='FINALIZATION_BUDGET_EXHAUSTED',attempts=attempts,
                                        finalization_requests=finalization_requests))
                                raise
                            final_text=evidence.assembly.answer if self.lite else render_grounded_answer(evidence)
                            if self.clock()>=deadline:
                                status,stop=budget('WALL_TIME_LIMIT'); break
                        else: final_text=response.content
                        if len(final_text)>settings.max_answer_chars:
                            status,stop=budget('ANSWER_LIMIT'); break
                        answer=self.safe.clean(final_text)
                        safe_format_repair=(self.lite and finalized_from=='LITE_FORMAT_INVALID' and tool_errors
                            and all(e.get('kind') == 'tool' and e.get('call_id') in repair_safe_rejections for e in errors))
                        status='completed_with_tool_errors' if tool_errors and not safe_format_repair else 'completed'
                        if safe_format_repair: warnings.append('PRE_DISPATCH_PARAMETER_REJECTION')
                        stop='FINAL_ANSWER'
                        warnings.append('SEMANTIC_ASSESSMENT_NOT_INDEPENDENT' if evidence else 'ANSWER_NOT_PROGRAMMATICALLY_VERIFIED')
                        if finalizing: warnings.append('FINALIZED_WITHOUT_FURTHER_RESEARCH')
                        if finalizing and finalized_from.startswith('FINAL_OUTPUT_'):
                            warnings.append('RECOVERED_FINAL_OUTPUT_FORMAT')
                        if finalizing and finalized_from=='RESEARCH_OUTPUT_LENGTH':
                            warnings.append('RECOVERED_RESEARCH_OUTPUT_LENGTH')
                        if evidence:
                            record(dict(event='grounded_answer_completed',round=rounds,
                                finalization_requests=finalization_requests,
                                answer_validation_status=evidence.validation_status,
                                answer_verified=False))
                        break
                    if response.finish_reason!='tool_calls' or not calls:
                        stop='LLM_FINISH_'+str(response.finish_reason).upper(); break
                    if any(not c.id.strip() or c.id in seen_ids for c in calls) or len({c.id for c in calls})!=len(calls):
                        stop='TOOL_CALL_ID_INVALID'; break
                    seen_ids.update(c.id for c in calls)
                    messages.append(Message(role='assistant',content=response.content,tool_calls=calls))
                    evidence_before_batch=set(evidence.ledger.items) if self.lite and evidence else set()
                    prior=charged_calls
                    requested+=len(calls)
                    charged_calls+=len(calls)
                    batch_rejected = prior+len(calls)>settings.max_tool_calls
                    terminal = 'TOOL_CALL_LIMIT' if batch_rejected else None
                    if self.lite and batch_rejected:
                        warnings.append('TOOL_BUDGET_BATCH_REJECTED')
                        record(dict(event='tool_budget_batch_rejected', batch_size=len(calls),
                            requested_before=prior, executed_before=executed,
                            remaining_slots=max(0, settings.max_tool_calls-prior),
                            requested_total=requested, partial_execution=False))
                    evidence_protocol_error=None
                    protocol_exception=None
                    if evidence:
                        from .evidence_models import EvidenceError
                        try: evidence.handle_research_content(response.content)
                        except EvidenceError as exc:
                            evidence_protocol_error=exc.code
                            protocol_exception=exc
                            terminal=exc.code
                    if self.lite and evidence:
                        from .final_json import correlate_debug
                        correlate_debug(self.llm,phase='research',
                            values=evidence.diagnostic(response.content,protocol_exception),record=record)
                    for call in calls:
                        safe_parameter_rejection=False
                        # Every pending call gets a result, including budget/time refusals.
                        if terminal:
                            result=tools.reject(call,terminal)
                        elif self.clock()>=deadline:
                            terminal='WALL_TIME_LIMIT'
                            result=tools.reject(call,'WALL_TIME_LIMIT')
                        else:
                            parsed,error=parse_arguments(call.arguments) if len(call.arguments)<=20000 else (None,'INVALID_JSON')
                            signature=(call.name,json.dumps(parsed,sort_keys=True,separators=(',',':'),
                                ensure_ascii=False,allow_nan=False) if not error else call.arguments)
                            repeated[signature]=repeated.get(signature,0)+1
                            is_navigation=(call.name=='search_documents' or
                                call.name=='read_document' and not error and parsed.get('mode')=='overview')
                            # Reserve evidence-capable calls in short research runs. Refusals
                            # do not spend tool quota, but retries are strictly bounded.
                            navigation_blocked=(self.lite and evidence and settings.max_tool_calls>=6
                                and not evidence.ledger.items and navigation_calls>=settings.max_tool_calls-2 and is_navigation)
                            if navigation_blocked:
                                navigation_refusals+=1
                                charged_calls-=1
                                result=tools.reject(call,'NAVIGATION_BUDGET_RESERVED')
                                result=result.model_copy(update={'payload_json':self.safe.json(dict(ok=False,
                                    error=dict(code='NAVIGATION_BUDGET_RESERVED'),
                                    retry_hint='Use read_document mode section or lines with a returned locator, or find_in_document with a literal query. Navigation cannot create evidence.'))})
                            elif repeated[signature]>settings.max_identical_tool_calls and not (retrieval and call.name=='search_documents'):
                                terminal='REPEATED_TOOL_CALL_LIMIT'
                                result=tools.reject(call,'REPEATED_TOOL_CALL_LIMIT')
                            else:
                                if is_navigation: navigation_calls+=1
                                result=tools.dispatch(call)
                                if (result.status=='rejected' and not result.executed and
                                        result.validation_status=='rejected' and result.error_code=='TOOL_REQUEST_INVALID'):
                                    _, prepared_error=tools.prepare(call)
                                    safe_parameter_rejection=(prepared_error is not None and
                                        prepared_error.status=='rejected' and not prepared_error.executed and
                                        prepared_error.error_code=='TOOL_REQUEST_INVALID')
                                # Count the validated failing field/range, not unrelated arguments.
                                error_data=json.loads(result.payload_json).get('error', {})
                                if error_data.get('field'):
                                    root=(call.name, error_data.get('code'), error_data['field'],
                                          error_data.get('maximum'), error_data.get('minimum'),
                                          error_data.get('required_mode'), error_data.get('type'))
                                    invalid_roots[root]=invalid_roots.get(root,0)+1
                                    if invalid_roots[root]>settings.max_identical_tool_calls:
                                        terminal='REPEATED_INVALID_TOOL_ARGUMENT'
                                        record(dict(event='repeated_invalid_arguments', name=call.name,
                                                    field=error_data['field'], count=invalid_roots[root]))
                        if len(result.payload_json)>settings.max_tool_result_chars:
                            original_chars=len(result.payload_json)
                            result=tools.reject(call,'TOOL_RESULT_LIMIT_EXCEEDED',executed=result.executed,
                                summary=result.summary,validation=result.validation_status).model_copy(
                                    update=dict(original_payload_chars=original_chars,output_limited=True))
                        from .registration_diagnostics import registration_snapshot,tool_output_metadata,record_completion
                        registration_ledger=evidence.ledger if evidence else None
                        registration_before=registration_snapshot(registration_ledger)
                        registration_output=tool_output_metadata(call.name,result)
                        package_receipts_before=len(evidence.ledger.items) if self.lite and evidence else 0
                        search_delivery_verified=False
                        if self.lite and call.name=='search_documents' and result.status=='success' and result.executed and not result.reused and not result.output_limited:
                            from .dispatcher import ToolDispatcher
                            from agentic_rag.tools.search import SearchDocumentsTool
                            owner=getattr(evidence.ledger.delivery_validator, '__self__', None)
                            if (type(owner) is ToolDispatcher and type(owner._tools.get('search_documents')) is SearchDocumentsTool
                                    and getattr(evidence.ledger.delivery_validator, '__func__', None) is ToolDispatcher._validate_delivery):
                                try:
                                    data=json.loads(result.payload_json)['data']
                                    owner._validate_delivery(call,data)
                                    search_delivery_verified=True
                                    search_args, search_error = parse_arguments(call.arguments)
                                    if not search_error:
                                        packages.observe_search(data, question=question, query=search_args.get('query'))
                                except Exception:
                                    pass  # No unverified candidate can authorize a package.
                        if acquisition:acquisition.observe(call,result,batch=rounds)
                        if coverage:coverage.observe(call,result,delivery_verified=search_delivery_verified)
                        if evidence and not evidence_protocol_error:
                            from .evidence_models import EvidenceError
                            try:
                                receipt_presentation.begin()
                                ledger_before=len(evidence.ledger.items)
                                registration_call=reading.evidence_call(call,result) if reading else call
                                result=evidence.ledger.decorate(registration_call,result,max_payload_chars=settings.max_tool_result_chars)
                                if coverage and settings.research_priority_guidance:
                                    coverage.observe_verified_overview(call,result,evidence.ledger,self.safe)
                                result=receipt_presentation.present(call,result,
                                    max_payload_chars=settings.max_tool_result_chars,
                                    ledger_before=ledger_before,ledger_after=len(evidence.ledger.items),
                                    request_id=debug_request_id or response.request_id,compact_find=self.lite)
                                from .reading_presentation import compact_verified_read
                                result=compact_verified_read(result,safe=self.safe,record=record)
                                if self.lite:
                                    from .context_presentation import compact_reference_metadata
                                    result=compact_reference_metadata(result,safe=self.safe,record=record)
                            except EvidenceError as exc:
                                # Complete every pending ID, then stop without another provider call.
                                evidence_protocol_error=exc.code; terminal=exc.code
                                result=tools.reject(call,exc.code,executed=result.executed,summary=result.summary)
                        if self.lite and evidence and not evidence_protocol_error:
                            from .dispatcher import ToolDispatcher
                            from agentic_rag.tools.read import ReadDocumentTool
                            from agentic_rag.tools.find import FindInDocumentTool
                            owner = getattr(evidence.ledger.delivery_validator, '__self__', None)
                            trusted = (type(owner) is ToolDispatcher and
                                getattr(evidence.ledger.delivery_validator, '__func__', None) is ToolDispatcher._validate_delivery and
                                type(owner._tools.get(call.name)) is
                                {'read_document': ReadDocumentTool, 'find_in_document': FindInDocumentTool}.get(call.name))
                            packages.observe(call, result, receipt_count=len(evidence.ledger.items),
                                previous_receipt_count=package_receipts_before, trusted=trusted, ledger=evidence.ledger)
                        executed+=int(result.executed)
                        tool_result_chars+=len(self.safe.clean(result.payload_json))
                        presentation_chars_saved+=result.presentation_chars_saved
                        reused_results+=int(result.reused)
                        if result.status!='success' and result.error_code!='NAVIGATION_BUDGET_RESERVED':
                            # Budget refusals remain in warnings/Trace; errors denote actual tool failures.
                            if not (self.lite and batch_rejected and terminal=='TOOL_CALL_LIMIT'
                                    and result.status=='rejected' and not result.executed
                                    and result.error_code=='TOOL_CALL_LIMIT'):
                                tool_errors=True
                                errors.append(dict(kind='tool',name=call.name,call_id=call.id,code=result.error_code))
                                if safe_parameter_rejection and not evidence_protocol_error and result.error_code=='TOOL_REQUEST_INVALID':
                                    repair_safe_rejections.add(call.id)
                        debug=getattr(self.tools,'debug',None)
                        record_completion(debug,call.name,result,registration_ledger,registration_before,
                            output=registration_output,skip_reason='PROTOCOL_REJECTED' if evidence_protocol_error else None)
                        record(dict(event='tool_result',arguments=tools.argument_summary(call),
                            payload_chars=len(result.payload_json), **result.trace_summary()))
                        messages.append(Message(role='tool',content=self.safe.clean(result.payload_json),tool_call_id=call.id))
                    fresh_last_round_evidence = bool(self.lite and evidence and
                        research_rounds == settings.max_llm_rounds and
                        set(evidence.ledger.items) - evidence_before_batch)
                    if acquisition and not terminal and not evidence_protocol_error and not tool_errors:
                        feedback=(coverage.status_guidance(evidence.ledger) if coverage else None)
                        coverage_feedback=(coverage.feedback(evidence.ledger) if coverage else None)
                        if coverage_feedback:
                            from .evidence_acquisition import AcquisitionGuidance
                            feedback=AcquisitionGuidance(role='system',content=feedback.content+'\n'+coverage_feedback.content) if feedback else coverage_feedback
                        receipt_docs={item.reference.document_reference.document_id for item in evidence.ledger.items.values()}
                        navigation=acquisition.feedback(len(evidence.ledger.items), receipt_document_ids=receipt_docs,
                                                        navigation_only=feedback is not None)
                        if feedback and navigation:
                            from .evidence_acquisition import AcquisitionGuidance
                            feedback=AcquisitionGuidance(role='system',content=feedback.content+'\n'+navigation.content)
                        elif navigation:
                            feedback=navigation
                        if feedback:
                            messages.append(feedback)
                            try:
                                debug=getattr(self.tools,'debug',None)
                                if debug:debug.record_tool('agent_tool','ok',phase='evidence_guidance',
                                    guidance_stage='created',selection_stage=acquisition.last_stage or 'coverage',guidance_count=acquisition.feedback_count,guidance_chars=len(feedback.content))
                            except Exception:pass
                        if (settings.research_priority_guidance and coverage and not finalizing
                                and settings.max_total_tokens is not None and charged_calls<settings.max_tool_calls
                                and research_rounds<settings.max_llm_rounds and attempts<settings.max_llm_attempts
                                and self.clock()<deadline):
                            priority=coverage.priority_guidance(evidence.ledger,self.safe)
                            if priority:
                                from .token_budget import prompt_envelope
                                proposed=request.model_copy(update={'messages':messages+[priority]})
                                remaining=settings.max_total_tokens-known_tokens
                                if settings.max_run_total_tokens is not None:
                                    remaining=min(remaining,settings.max_run_total_tokens-known_tokens)
                                if (len(self.safe.json([m.wire() for m in proposed.messages]))<=settings.max_context_chars
                                        and prompt_envelope(proposed,prompt_anchor,allow_rewrite=True)+settings.budget_packages.closing_completion_tokens<=remaining):
                                    messages.append(priority)
                                    coverage.prompted.update(row['document_id'] for row in coverage.snapshot(evidence.ledger))
                                    record(dict(event='research_priority_guidance',decision='queued'))
                    if self.clock()>=deadline: terminal='WALL_TIME_LIMIT'
                    if evidence_protocol_error:
                        evidence.validation_status='invalid'
                        stop=evidence_protocol_error; break
                    if terminal:
                        if terminal in {'TOOL_CALL_LIMIT','REPEATED_TOOL_CALL_LIMIT','REPEATED_INVALID_TOOL_ARGUMENT'} and can_finalize(terminal):
                            if self.lite and terminal=='TOOL_CALL_LIMIT':
                                # Resource refusals are not execution failures; stale evidence still stops here.
                                evidence.ledger.validate_all()
                            finalizing, finalized_from = True, terminal
                            start_finalization(terminal)
                        else:
                            status,stop=budget(terminal); break
        except Exception as exc:
            from .evidence_models import EvidenceError
            stop=exc.code if isinstance(exc,EvidenceError) else 'AGENT_EXECUTION_ERROR'
            if evidence and isinstance(exc,EvidenceError):
                evidence.validation_status='invalid'
                if 'STALE' in exc.code or 'REFERENCE' in exc.code or 'TEXT_MISMATCH' in exc.code:
                    evidence.reference_validity='invalid'
            errors.append(dict(kind='evidence' if isinstance(exc,EvidenceError) else 'agent',code=stop))
        elapsed=max(0,self.clock()-start)
        if stop=='TOOL_ERRORS_WITH_TOKEN_LIMIT':
            errors.append(dict(kind='budget',code='TOKEN_LIMIT'))
        if stop!='FINAL_ANSWER' and not errors:
            errors.append(dict(kind='budget' if status=='budget_exhausted' else 'agent',code=stop))
        usage=ChatTokenUsage(**{k:None if k in missing else totals[k] for k in usage_fields})
        retrieval_statistics=retrieval.statistics() if retrieval else {}
        if self.lite:
            retrieval_statistics['budget_package']=packages.summary(settings, known_total_tokens=known_tokens, admission=admission)
        if history_stats:
            retrieval_statistics['context_window']=history_stats
        if admission:
            retrieval_statistics['token_admission'] = admission
        if retrieval:
            retrieval_statistics['total_tool_result_chars']=tool_result_chars
            retrieval_statistics['actual_tool_executions']=executed
            retrieval_statistics['presentation_chars_saved']=presentation_chars_saved
            retrieval_statistics['cache_hits']=retrieval_statistics['reused_tool_results']
            retrieval_statistics['reused_tool_results']=reused_results
            retrieval_statistics['total_prompt_tokens']=None if 'prompt_tokens' in missing else totals['prompt_tokens']
        if self.lite and evidence and status == 'budget_exhausted':
            evidence.mark_incomplete()
        evidence_report=self.safe.clean(evidence.audit()) if evidence else {}
        if coverage and coverage.targets:
            evidence_report['source_coverage']=self.safe.clean(coverage.snapshot(evidence.ledger))
        result=AgentRunResult(run_id=run_id,status=status,answer=answer,stop_reason=stop,
            executed_tool_calls=executed,requested_tool_calls=requested,llm_rounds=rounds,llm_attempts=attempts,
            research_llm_rounds=research_rounds,finalization_requests=finalization_requests,finalized_from=finalized_from,
            token_usage=usage,usage_complete=not bool({'prompt_tokens','completion_tokens','total_tokens'} & missing),
            known_total_tokens=known_tokens,elapsed_seconds=elapsed,trace_id=run_id,
            errors=self.safe.clean(errors),warnings=warnings,trace=events,
            retrieval_statistics=self.safe.clean(retrieval_statistics),
            evidence_report=evidence_report,
            answer_validation_status=evidence.validation_status if evidence else 'not_assessed')
        try:
            capture_client=getattr(self.llm,'client',self.llm)
            hook=getattr(capture_client,'record_run_diagnostics',None)
            if hook:hook(result,settings)
        except Exception:pass
        if self.trace_dir is not None and settings.trace_enabled:
            try:
                self.trace_dir.mkdir(parents=True,exist_ok=True)
                path=self.trace_dir/(run_id+'.json')
                trace=dict(run_id=run_id,started_at=started_at,question_summary=fingerprint(question) if isinstance(question,str) else None,
                    answer_summary=fingerprint(answer or ''),result=result.model_dump(exclude={'answer'}))
                with path.open('x',encoding='utf-8') as stream: stream.write(self.safe.json(trace)+'\n')
                result=result.model_copy(update={'trace_path':str(path)})
            except OSError:
                result=result.model_copy(update={'status':'failed','stop_reason':'TRACE_WRITE_FAILED',
                    'errors':result.errors+[dict(kind='trace',code='TRACE_WRITE_FAILED')]})
        return result
