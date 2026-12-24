"""Minimal published-KB research using the existing native Agent and Lite Ledger.

No pre-search or forced tool plan. Reuse Lite validation and the existing bounded
User Presentation; raw research/presentation records never become public output.
"""
from .debug_run import diagnostic_run
import re


class ResearchDisabled(Exception):pass


def remote_provider_factory():
    """Administrator-only gate; browser input never selects endpoints or keys."""
    from agentic_rag.llm.config import load_llm_config
    from agentic_rag.llm.providers import DeepSeekAdapter
    config=load_llm_config().model_copy(deep=True)
    if not config.enabled:raise ResearchDisabled('AGENT_DISABLED')
    key=config.execution_key()
    def create():
        provider=DeepSeekAdapter(config.model_copy(deep=True))
        provider._query_secrets=(key,)
        return provider
    return create


def public_text(text,secrets=()):
    from agentic_rag.llm.debug_trace import sanitize
    value=sanitize(text)
    for secret in secrets:value=sanitize(value,secret)
    return re.sub(r'(?i)\b[A-Z]:[\\/][^\s<>"\n]+|(?<![:\w])/(?:home|Users|tmp|var|mnt)/[^\s<>"\n]+',
                  '[local path redacted]',value)


class PublishedResearch:
    def __init__(self,query,*,provider_factory=None):
        self.query=query
        self.provider_factory=provider_factory

    @diagnostic_run()
    def answer(self,question,*,answer_mode="structured"):
        from agentic_rag.agent.runtime import DocumentAgent, only_recoverable_errors
        from agentic_rag.agent.assembly import published_dispatcher
        from agentic_rag.agent.models import load_agent_settings
        from agentic_rag.lite_answer import fallback, structured, checked_result
        from agentic_rag.cli_presentation import heading_language
        from agentic_rag.user_answer import create_user_answer
        failure=dict(status='failed',answer_text=None,sources=[],failure_code='AGENT_UNAVAILABLE')
        if answer_mode not in {'structured','user'}:
            return {**failure,'failure_code':'INVALID_ANSWER_MODE'}
        if not isinstance(question,str) or not question.strip():
            return {**failure,'failure_code':'INVALID_QUESTION'}
        from agentic_rag.query_debug import QueryDebug
        if isinstance(self.query.debug,QueryDebug):self.query.debug.bind_run()
        provider=None
        try:
            limits=load_agent_settings()
            if len(question)>limits.max_question_chars:
                return {**failure,'failure_code':'INVALID_QUESTION'}
            factory=self.provider_factory or remote_provider_factory()
            self.query.repository.validate_access()  # no model call for a stale Session
            provider=factory()
            secrets=getattr(provider,'_query_secrets',())
            dispatcher=published_dispatcher(self.query,max_result_chars=limits.max_tool_result_chars,
                document_limits=limits.document_limits)
            from agentic_rag.agent.safety import SafeData
            dispatcher.safe=SafeData(secrets)
            # Published evidence, read-only capability scope and summary-only
            # diagnostics are platform invariants, not alternate user modes.
            limits=limits.model_copy(update=dict(trace_enabled=False,
                evidence=limits.evidence.model_copy(update={'enabled':True}),
                retrieval_strategy=limits.retrieval_strategy.model_copy(update=dict(enabled=True,
                    query_guidance_enabled=False,per_run_tool_result_reuse=False,
                    repeated_read_detection=False,compact_search_presentation=False))))
            result=DocumentAgent(provider,dispatcher,limits,secrets=secrets,provider_max_retries=0,
                trace_dir=None,research_protocol='semantic-lite-v1',answer_language='auto').run(question)
            # The final answer has its own citation check. A mistaken range or an
            # over-long read on the way to it must not discard it.
            accepted_run=(result.status=='completed' or result.status=='completed_with_tool_errors'
                          and only_recoverable_errors(result.errors))
            client=getattr(provider,'client',provider)
            capture_status=getattr(client,'debug_status',{})
            self.query.debug.record_tool('agent_tool','ok' if accepted_run else 'failed',
                elapsed_ms=int(result.elapsed_seconds*1000),tool_calls=result.executed_tool_calls,
                model_calls=result.llm_attempts,evidence_count=(result.evidence_report.get('ledger') or {}).get('item_count',0),
                stop_reason=result.stop_reason,diagnostic_id=result.run_id,capture_id=capture_status.get('run_id'))
            if not accepted_run:
                return {**failure,'failure_code':'AGENT_RUN_REJECTED','stop_reason':result.stop_reason,
                    'usage':usage_summary(result),'diagnostic_id':result.run_id}
            research=result.evidence_report.get('research_result')
            if not research:raise ValueError('Missing validated Lite result')
            language=heading_language('auto',question)
            accepted=dict(status='completed',run_id=result.run_id,research_protocol='semantic-lite-v1',
                research_result=research,answer_language='auto',presentation_language=language,
                token_usage=result.token_usage.model_dump(mode='json'),usage_complete=result.usage_complete,
                estimated_cost_usd=None,elapsed_seconds=result.elapsed_seconds,llm_attempts=result.llm_attempts)
            checked_result(accepted)
            text=structured(research,answer_language=language)
            _,citations=fallback(research,answer_language=language)
            sources=self._verified_sources(citations,secrets)
            presentation_status='not_requested'
            presentation=None
            if answer_mode=='user':
                if sources:
                    # Only accepted, freshly verified research is sent to the existing
                    # no-tools Presentation protocol. No raw audit files are written.
                    presentation=create_user_answer(accepted,factory,max_run_total_tokens=(
                        result.retrieval_statistics.get('budget_package', {}).get('allowance', {}).get(
                            'max_run_total_tokens', limits.max_run_total_tokens)),
                        max_output_tokens=limits.presentation_max_output_tokens,
                        max_input_chars=limits.presentation_max_input_chars,
                        timeout_seconds=limits.presentation_timeout_seconds)
                    presentation_status=presentation['presentation_status']
                    self.query.debug.record_tool('presentation',
                        'ok' if presentation_status=='success' else 'failed',
                        stop_reason=presentation.get('reason'),
                        elapsed_ms=int(presentation['elapsed_seconds']*1000),tool_calls=0)
                    if presentation.get('reason') in {'RUN_TOKEN_LIMIT_EXCEEDED','RUN_TOKEN_USAGE_UNAVAILABLE'}:
                        return {**failure,'failure_code':presentation['reason'],
                            'usage':usage_summary(result,presentation),'diagnostic_id':result.run_id}
                    if presentation_status=='success':text=presentation['answer_text']
                    # A Session expiring during Presentation invalidates the whole answer.
                    sources=self._verified_sources(citations,secrets)
                else:
                    presentation_status='not_needed'
                    text,_=fallback(research,answer_language=language)
            source_coverage=result.evidence_report.get('source_coverage',[])
            source_coverage=[{**row, 'title':public_text(row['title'],secrets) if row['title'] else None}
                             for row in source_coverage]
            return dict(status='completed',diagnostic_id=result.run_id,answer_text=public_text(text,secrets),sources=sources,
                source_coverage=source_coverage,
                failure_code=None,reference_validity=research['validation']['reference_validity'],
                answer_semantics_verified=False,coverage_verified=False,abstained=not bool(sources),
                protocol='semantic-lite-v1',tool_calls=result.executed_tool_calls,
                answer_mode=answer_mode,presentation_status=presentation_status,
                recovered_tool_errors=[e['code'] for e in result.errors],
                usage=usage_summary(result,presentation))
        except ValueError as exc:
            if str(exc).startswith('AGENT_CONFIG_INVALID:'):
                return {**failure,'failure_code':'AGENT_CONFIG_INVALID'}
            self.query.debug.fault('agent_tool',exc)
            return failure
        except ResearchDisabled:
            return {**failure,'failure_code':'AGENT_DISABLED'}
        except Exception as exc:
            self.query.debug.fault('agent_tool',exc)
            return failure
        finally:
            if provider is not None:
                try:provider.close()
                except Exception:pass

    def _verified_sources(self,citations,secrets):
        from agentic_rag.repository.models import DocumentPosition,DocumentReference
        sources=[]
        # Neither model IDs nor previously accepted receipts grant fresh access.
        with self.query.repository.query_operation():
            for cite in citations:
                ref=DocumentReference.model_validate(cite['document_reference'])
                self.query.validate_reference(ref)
                current=self.query.repository.create_evidence(DocumentPosition(document_id=ref.document_id,
                    start_line=cite['start_line'],end_line=cite['end_line']))
                if current.document_reference!=ref or current.artifact_sha256!=cite['artifact_sha256']:
                    raise ValueError('Citation changed')
                published=ref.published
                if published is None:raise ValueError('Published evidence required')
                unit=published.unit
                sources.append(dict(citation_id=cite['citation_id'],evidence_id=cite['evidence_id'],
                    document_id=ref.document_id,title=public_text(re.split(r'[/\\]',ref.title)[-1],secrets),
                    start_line=cite['start_line'],end_line=cite['end_line'],excerpt=public_text(current.excerpt[:1600],secrets),
                    excerpt_truncated=len(current.excerpt)>1600,
                    kb_id=published.kb_id,publication_id=published.publication_id,generation_id=published.generation_id,
                    unit_id=unit.unit_id,version_id=unit.version.version_id,revision_id=unit.content_revision_id,
                    asset_sha256=current.artifact_sha256,source_sha256=ref.source_sha256))
        return sources


def usage_summary(result,presentation=None):
    """Counts only, preserving unknown usage; never expose provider audit data."""
    from agentic_rag.user_answer import combined_usage
    def stage(usage,attempts,complete,seconds):
        return dict(llm_attempts=attempts,usage_complete=complete,elapsed_seconds=seconds,
            token_usage={k:(usage or {}).get(k) for k in ('prompt_tokens','completion_tokens','total_tokens')})
    research=stage(result.token_usage.model_dump(mode='json'),result.llm_attempts,result.usage_complete,result.elapsed_seconds)
    if presentation is None:
        display=stage(dict(prompt_tokens=0,completion_tokens=0,total_tokens=0),0,True,0)
        total=research.copy()
    else:
        display=stage(presentation.get('token_usage'),presentation['llm_attempts'],presentation['usage_complete'],presentation['elapsed_seconds'])
        total=combined_usage(dict(**research,estimated_cost_usd=None),presentation)
        total.pop('estimated_cost_usd',None)
    return dict(research=research,presentation=display,total=total)


def web_answer(result):
    """Explicit public projection: no research JSON, raw model/audit text or paths."""
    return dict(status=result['status'],failure_code=result.get('failure_code'),
        stop_reason=result.get('stop_reason'),diagnostic_id=result.get('diagnostic_id'),
        answer_text=result.get('answer_text'),presentation_status=result.get('presentation_status'),
        abstained=result.get('abstained',False),usage=result.get('usage'),
        recovered_tool_errors=len(result.get('recovered_tool_errors',[])),
        sources=[{key:s[key] for key in ('citation_id','title','start_line','end_line','excerpt','excerpt_truncated')} for s in result.get('sources',[])])
