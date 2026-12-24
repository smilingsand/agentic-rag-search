"""One published question, one owned Session; never write raw Agent transcripts."""
from .debug_run import diagnostic_run
import json
import sys
from .research import PublishedResearch, remote_provider_factory, ResearchDisabled
from .llm.errors import LLMError


@diagnostic_run(fresh=True)
def run(config, question, *, kb_id=None, kb_name=None, provider_factory=None, application_factory=None, stdout=None, answer_mode="user", output="json"):
    stdout=stdout or sys.stdout
    app=None
    result=dict(status='failed',failure_code='AGENT_UNAVAILABLE',answer_text=None,sources=[])
    try:
        if output not in {'text','json'} or answer_mode not in {'structured','user'}:
            raise ValueError('Invalid display option')
        if sum(v is not None for v in (config, kb_id, kb_name)) != 1:
            raise ValueError('Select one query target')
        if kb_name is not None:
            from .kb_catalog import load_catalog, resolve_kb_name, resolve_kb_config
            catalog = load_catalog()
            kb_id = resolve_kb_name(kb_name, catalog=catalog)
            config = resolve_kb_config(kb_id, catalog=catalog)
        elif kb_id is not None:
            from .kb_catalog import resolve_kb_config
            config=resolve_kb_config(kb_id)
        factory=provider_factory or remote_provider_factory()
        if not isinstance(question,str) or not question.strip():
            result['failure_code']='INVALID_QUESTION'
        else:
            if application_factory is None:
                from .query_cli import open_application
                application_factory=open_application
            app=application_factory(config,ttl_seconds=3600,
                                    **({'expected_kb_id':kb_id} if kb_id is not None else {}))
            result=PublishedResearch(app,provider_factory=factory).answer(question,answer_mode=answer_mode)
    except LLMError as exc:
        result['failure_code']='LLM_'+exc.code
    except ResearchDisabled:result['failure_code']='AGENT_DISABLED'
    except Exception as exc:
        from .kb_catalog import CatalogError
        if isinstance(exc,CatalogError):result['failure_code']=exc.code
    finally:
        if app is not None:
            try:app.close()
            except Exception:
                result=dict(status='failed',failure_code='SESSION_CLOSE_FAILED',answer_text=None,sources=[])
    if output=='json':stdout.write(json.dumps(result,ensure_ascii=False)+'\n')
    else:render_text(result,stdout)
    return 0 if result['status']=='completed' else 1


def render_text(result,stdout):
    """Human display only; raw research, provider records and paths stay private."""
    if result['status']!='completed':
        stdout.write('Answer unavailable: '+result.get('failure_code','AGENT_UNAVAILABLE')+'\n')
        return
    stdout.write(result['answer_text']+'\n')
    for cite in result['sources']:
        stdout.write(f"[{cite['citation_id']}] {cite['title']}, lines {cite['start_line']}–{cite['end_line']}\n")
    if result.get('presentation_status')=='fallback':
        stdout.write('Presentation unavailable; showing the accepted deterministic answer.\n')
    recovered=len(result.get('recovered_tool_errors') or [])
    if recovered:
        stdout.write(f'Note: {recovered} document lookup(s) were refused and retried differently; citations were still verified.\n')
    total=(result.get('usage') or {}).get('total') or {}
    tokens=(total.get('token_usage') or {}).get('total_tokens')
    stdout.write(f"Status: completed | model requests: {total.get('llm_attempts','unknown')} | tokens: {tokens if tokens is not None else 'unknown'}\n")
