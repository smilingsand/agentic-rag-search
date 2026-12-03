"""Read-only metadata extraction. No project imports, services, writes or raw output."""
import argparse
from collections import Counter
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re

DIAGNOSTIC = re.compile(r'a52-[0-9a-f]{32}')
RUN = re.compile(r'run_[0-9]{8}T[0-9]{6}_[0-9a-f]{32}')
TOOLS = {'search_documents', 'read_document', 'find_in_document'}
TIMING_KEYS={'provider_ms','backend_search_ms','backend_http_ms','repository_validation_ms','reference_validation_ms',
 'response_build_ms','dispatcher_ms','asset_read_ms','asset_validation_ms','asset_hash_ms','storage_path_validation_ms',
 'session_auth_ms','session_lock_ms','backend_round_trips','asset_read_count','asset_read_bytes',
 'scope_validation_calls','scope_resolutions','backend_search_calls','session_auth_checks'}
REGISTRATION_SKIP_REASONS={'READ_OVERVIEW','READ_EMPTY_TEXT','FIND_NO_MATCHES','RESULT_OUTPUT_LIMITED',
 'UNSUPPORTED_TOOL','RESULT_NOT_SUCCESS','SEARCH_CANDIDATE','EMPTY_EXCERPT','EXCERPT_LIMIT',
 'TOTAL_EXCERPT_LIMIT','ITEM_LIMIT','RECEIPT_PAYLOAD_LIMIT','PROTOCOL_REJECTED','EVIDENCE_DISABLED','OTHER'}
EVENT_METRICS=TIMING_KEYS|{'known_total_tokens','prompt_token_reserve','remaining_completion_tokens',
 'tool_failure_count','payload_chars','context_compactions','context_before_chars','context_after_chars',
 'prompt_reserve_before','prompt_reserve_after','evidence_dropped_items','evidence_registration_probes',
 'receipt_count','registration_skip_total','read_text_chars','find_match_count',
 'evidence_registration_probes_delta','evidence_count_delta','evidence_dropped_items_delta',
 'prompt_wire_bytes','prompt_message_bytes','prompt_tool_bytes','prompt_overhead_tokens','usage_anchor_used','actual_prompt_tokens','closing_evidence_count','closing_candidate_count','closing_min_prompt_reserve','closing_min_chars','closing_budget_rejections','closing_char_rejections','prompt_token_estimate','upper_uncertainty','guidance_count','guidance_chars'}
FINISH = {'stop', 'tool_calls', 'length', 'content_filter', 'aborted', 'insufficient_system_resource'}
STATES = {'completed', 'failed', 'budget_exhausted', 'ok', 'success', 'error', 'rejected',
          'COMPLETE', 'INCOMPLETE', 'PASSED', 'INVALID_JSON', 'SCHEMA_INVALID', 'REJECTED'}
KNOWN_CODES = {'TOKEN_LIMIT','PROMPT_ESTIMATE_EXCEEDED','TOKEN_USAGE_UNAVAILABLE','WALL_TIME_LIMIT','CONTEXT_LIMIT',
    'LITE_FORMAT_INVALID','LITE_EVIDENCE_UNKNOWN','LITE_RESEARCH_METADATA_INVALID',
    'LITE_EVIDENCE_INVALID','TOOL_CALL_LIMIT','REPEATED_TOOL_CALL_LIMIT',
    'REPEATED_INVALID_TOOL_ARGUMENT','LLM_ATTEMPT_LIMIT','LLM_ROUND_LIMIT',
    'LLM_HTTP_ERROR','LLM_TIMEOUT','LLM_RESPONSE_INVALID','LLM_USAGE_INCONSISTENT',
    'AGENT_RUN_REJECTED','HTTP_ERROR','TIMEOUT','NETWORK_ERROR','RESPONSE_INVALID',
    'OUTPUT_INCOMPLETE','REQUEST_INVALID','RESPONSE_FORMAT_UNSUPPORTED',
    'DOCUMENT_NOT_FOUND','SEARCH_FAILED','INVALID_ARGUMENTS','INVALID_TOOL_ARGUMENTS',
    'SESSION_CLOSED','SESSION_EXPIRED','INTERNAL_ERROR',
    'TOOL_ERRORS_WITH_TOKEN_LIMIT','TOOL_EXECUTION_FAILED','TOOL_RESULT_LIMIT_EXCEEDED',
    'INVALID_READ_REQUEST','INVALID_FIND_REQUEST','INVALID_DOCUMENT_POSITION',
    'DOCUMENT_TOO_LARGE','READ_OUTPUT_LIMIT_EXCEEDED','FIND_OUTPUT_LIMIT_EXCEEDED',
    'DOCUMENT_READ_FAILED','DOCUMENT_INTEGRITY_FAILED','SECTION_NOT_FOUND','DOCUMENT_VERSION_CHANGED',
    'SEARCH_RESPONSE_INVALID','RETRIEVAL_UNAVAILABLE','EVIDENCE_REFERENCE_INVALID',
    'EVIDENCE_PROVENANCE_INVALID','EVIDENCE_STALE_OR_INVALID','EVIDENCE_TEXT_MISMATCH',
    'EVIDENCE_PRESENTATION_LIMIT','EVIDENCE_RECEIPT_PAYLOAD_LIMIT','DUPLICATE_SEARCH'}


def number(value):
    return value if type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 10**12 else None


def code(value):
    return value if isinstance(value, str) and value in KNOWN_CODES else 'OTHER_ERROR' if value else None


def timestamp(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).isoformat()
    except ValueError:
        return None


def tool_counts(calls):
    return dict(Counter(c.get('function', {}).get('name') if
                        isinstance(c, dict) and isinstance(c.get('function'), dict) and
                        c['function'].get('name') in TOOLS else 'other' for c in calls))


def inspect_run(root, diagnostic_id, *, metadata_only=False):
    """Correlate by exact IDs, never by proximity of timestamps or file mtimes."""
    result = dict(format='agent-run-metadata-v1', diagnostic_id=diagnostic_id, matched=False,
                  access_denied=0, unreadable=0, invalid_json=0, oversized=0,
                  traversal_skipped=0, scan_truncated=False, runs=[])
    paths = []

    def walk_error(error):
        result['access_denied' if isinstance(error, PermissionError) else 'unreadable'] += 1

    def linked(path):
        try:
            return path.is_symlink() or bool(getattr(path.lstat(), 'st_file_attributes', 0) & 0x400)
        except OSError:
            result['unreadable'] += 1
            return True

    # A user must run this as the log owner; no permission changes or bypasses.
    if linked(root):
        result['traversal_skipped'] += 1
        return result
    for parent, directories, files in os.walk(root, onerror=walk_error):
        safe = []
        for name in directories:
            if linked(Path(parent) / name):
                result['traversal_skipped'] += 1
            else:
                safe.append(name)
        directories[:] = safe
        for name in files:
            if name.endswith('.json'):
                if metadata_only and not (name.startswith(('run_summary_', 'event_')) or name == 'manifest.json'):
                    continue
                path = Path(parent) / name
                if not linked(path):
                    paths.append(path)
        if len(paths) > 20000:
            result['scan_truncated'] = True
            break

    def read(path):
        try:
            if path.stat().st_size > 12 * 1024 * 1024:
                result['oversized'] += 1
                return {}
            value = json.loads(path.read_text(encoding='utf-8-sig'))
            return value if isinstance(value, dict) else {}
        except OSError as error:
            walk_error(error)
        except (ValueError, RecursionError):
            result['invalid_json'] += 1
        return {}

    matched_ids = set()
    metadata = {}
    for path in paths:
        if not (path.name.startswith(('run_summary_', 'event_')) or path.name == 'manifest.json'):
            continue
        item = read(path)
        metadata[path] = item
        if diagnostic_id not in (item.get('diagnostic_id'), item.get('agent_run_id')):
            continue
        result['matched'] = True
        for value in (item.get('run_id'), item.get('capture_id'), item.get('capture_run_id')):
            if isinstance(value, str) and RUN.fullmatch(value):
                matched_ids.add(value)
        # Legacy platform events have a capture_id, rather than a run_id.
        for part in path.parts:
            if RUN.fullmatch(part):
                matched_ids.add(part)

    for run_id in sorted(matched_ids):
        entry = dict(run_id=run_id, manifests=[], agent=[], events=[], calls=[], validations=[], provider_diagnostics=[])
        calls = {}
        for path in paths:
            if run_id not in path.parts:
                continue
            item = metadata.get(path)
            if item is None:
                item = read(path)
            if path.name == 'manifest.json':
                entry['manifests'].append(dict(
                    channel='platform' if path.parent.name == 'platform' else 'llm' if path.parent.name == 'llm' else 'legacy',
                    integrity_status=item.get('integrity_status') if item.get('integrity_status') in STATES else None,
                    request_count=number(item.get('request_count')), response_count=number(item.get('response_count'))))
            elif path.name.startswith('run_summary_'):
                if item.get('agent_run_id') != diagnostic_id:
                    continue
                entry['agent'].append(dict(timestamp=timestamp(item.get('timestamp')),
                    status=item.get('status') if item.get('status') in STATES else None,
                    stop_reason=code(item.get('stop_reason')), model_calls=number(item.get('model_calls')),
                    tool_calls=number(item.get('tool_calls')), evidence_count=number(item.get('evidence_count')),
                    limits={k: number(v) for k, v in (item.get('limits') or {}).items() if
                            k in {'max_llm_rounds','max_llm_attempts','max_tool_calls','max_wall_time_seconds','max_total_tokens','max_tool_result_chars'}},
                    error_codes=[code(c) for c in item.get('error_codes', [])[:16]],
                    token_admission={k:(int(v) if k=='refused' and type(v) is bool else number(v)) for k,v in (item.get('token_admission') or {}).items()
                        if k in {'known_total_tokens','prompt_token_reserve','remaining_completion_tokens','refused'}},
                    tool_errors=[dict(tool=e.get('tool') if e.get('tool') in TOOLS else 'other',code=code(e.get('code')))
                        for e in item.get('tool_errors',[])[:16] if isinstance(e,dict)]))
            elif path.name.startswith('event_'):
                action=item.get('action')
                entry['events'].append(dict(timestamp=timestamp(item.get('timestamp')),
                    action=action if action in TOOLS | {'open','close','search','read','find','renew','status','agent_tool','presentation'} else 'other',
                    outcome=item.get('outcome') if item.get('outcome') in STATES else None,
                    stop_reason=code(item.get('stop_reason')),
                    error_code=code(item.get('error_code')),
                    phase=item.get('phase') if item.get('phase') in {'dispatcher','agent_pipeline','budget_admission','context_window','evidence_guidance'} else None,
                    budget_stage=item.get('budget_stage') if isinstance(item.get('budget_stage'),str) and item['budget_stage'] in {'before_compaction','after_compaction','closing','closing_refused','selected','actual_usage'} else None,
                    estimator_mode=item.get('estimator_mode') if isinstance(item.get('estimator_mode'),str) and item['estimator_mode'] in {'wire_bound','prefix_bound','observed_overlap','observed_close'} else None,
                    anchor_status=item.get('anchor_status') if isinstance(item.get('anchor_status'),str) and item['anchor_status'] in {'unavailable','controls_changed','history_rewritten','exact_prefix','rewritten_overlap','close_calibration'} else None,
                    read_mode=item.get('read_mode') if isinstance(item.get('read_mode'),str) and item['read_mode'] in {'overview','lines','full','section'} else None,
                    output_limited=item.get('output_limited') if type(item.get('output_limited')) is bool else None,
                    **{k:number(item.get(k)) for k in ('model_calls','tool_calls','evidence_count','elapsed_ms')},
                    registration_skip_reason=(item.get('registration_skip_reason') if
                        isinstance(item.get('registration_skip_reason'),str) and item['registration_skip_reason'] in REGISTRATION_SKIP_REASONS
                        else 'OTHER' if item.get('registration_skip_reason') is not None else None),
                    **{k:number(item[k]) for k in EVENT_METRICS if k in item}))
            elif path.name.startswith('validation_'):
                entry['validations'].append(dict(sequence=number(int(path.stem.split('_')[-1])) if path.stem.split('_')[-1].isdigit() else None,
                    phase=item.get('phase') if item.get('phase') in {'research','final','finalization','presentation'} else None,
                    status=item.get('status') if item.get('status') in STATES else None,
                    error_code=code(item.get('error_code')),
                    json_error_type=item.get('json_error_type') if item.get('json_error_type') in {'JSONDecodeError','ValueError','TypeError','RecursionError'} else None))
            elif path.name.startswith('diagnostics_'):
                entry['provider_diagnostics'].append(dict(sequence=number(item.get('sequence')),
                    http_status=number(item.get('http_status')),
                    parser_status=item.get('parser_status') if item.get('parser_status') in {'FAILED','PARSED'} else None,
                    transport_status=item.get('transport_status') if item.get('transport_status') in {'RECEIVED','TIMEOUT','NETWORK_ERROR'} else None,
                    json_error_type=item.get('json_error_type') if item.get('json_error_type') in {'JSONDecodeError','ValueError','TypeError','RecursionError'} else None,
                    schema_error_count=number(item.get('schema_error_count')),error_code=code(item.get('error_code'))))
            elif re.fullmatch(r'(request|response)_[0-9]+\.json', path.name):
                seq=int(path.stem.split('_')[-1]); row=calls.setdefault(seq, dict(sequence=seq))
                body=item.get('body') or {}
                if not isinstance(body, dict):
                    continue
                if path.name.startswith('request_'):
                    messages=body.get('messages') or []
                    messages=[m for m in messages if isinstance(m, dict)] if isinstance(messages,list) else []
                    errors=[]
                    for message in messages:
                        if message.get('role') != 'tool' or not isinstance(message.get('content'), str):
                            continue
                        try:
                            payload=json.loads(message['content'])
                            if isinstance(payload,dict):
                                err=payload.get('error')
                                errors.append(code(payload.get('error_code') or (err.get('code') if isinstance(err,dict) else None)))
                        except (ValueError,RecursionError):
                            pass
                    row['request']=dict(timestamp=timestamp(item.get('timestamp')),
                        message_count=len(messages),
                        roles=dict(Counter(m.get('role') if m.get('role') in {'system','user','assistant','tool'} else 'other' for m in messages)),
                        content_chars=sum(len(m['content']) for m in messages if isinstance(m.get('content'),str)),
                        tools_available=len(body.get('tools',[])) if isinstance(body.get('tools',[]),list) else None,
                        max_output_tokens=number(body.get('max_tokens',body.get('max_completion_tokens'))),
                        historical_tool_errors=[c for c in errors if c])
                else:
                    choices=body.get('choices') or []; choice=choices[0] if isinstance(choices,list) and choices and isinstance(choices[0],dict) else {}
                    message=choice.get('message') or {}; message=message if isinstance(message,dict) else {}
                    actions=message.get('tool_calls') or []; actions=actions if isinstance(actions,list) else []
                    usage=body.get('usage') or {}; usage=usage if isinstance(usage,dict) else {}
                    row['response']=dict(http_status=number(item.get('http_status')),
                        elapsed_seconds=number(item.get('elapsed_seconds')),
                        finish_reason=choice.get('finish_reason') if choice.get('finish_reason') in FINISH else None,
                        usage={k:number(usage.get(k)) for k in ('prompt_tokens','completion_tokens','total_tokens')},
                        tool_calls=len(actions),tool_actions=tool_counts(actions),
                        content_chars=len(message['content']) if isinstance(message.get('content'),str) else 0)
        entry['calls']=[calls[k] for k in sorted(calls)]
        result['runs'].append(entry)
    return result


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--diagnostic-id',required=True)
    parser.add_argument('--metadata-only',action='store_true',help='Read only manifest, platform event and run summary JSON; never request/response bodies')
    parser.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[1]/'output/debug')
    args=parser.parse_args(argv)
    if not DIAGNOSTIC.fullmatch(args.diagnostic_id):
        parser.error('diagnostic-id must be a52- followed by 32 lowercase hex digits')
    try:
        report=inspect_run(args.root,args.diagnostic_id,metadata_only=args.metadata_only)
    except (TypeError,ValueError,KeyError,AttributeError,RecursionError):
        # Malformed log schemas must never cause raw values or exception messages to escape.
        print(json.dumps(dict(format='agent-run-metadata-v1',error='LOG_SCHEMA_INVALID')))
        return 2
    print(json.dumps(report,ensure_ascii=True,indent=2))
    return 0 if report['matched'] else 1


if __name__=='__main__':
    raise SystemExit(main())
