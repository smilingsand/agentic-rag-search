"""Content-free fixed vocabulary shared by Ledger and platform diagnostics."""
import json

READ_MODES=frozenset({'overview','lines','full','section'})
REGISTRATION_METRICS=frozenset({'read_text_chars','find_match_count',
    'evidence_registration_probes_delta','evidence_count_delta','evidence_dropped_items_delta'})

REGISTRATION_SKIP_REASONS=frozenset({
    'READ_OVERVIEW','READ_EMPTY_TEXT','FIND_NO_MATCHES','RESULT_OUTPUT_LIMITED',
    'UNSUPPORTED_TOOL','RESULT_NOT_SUCCESS','SEARCH_CANDIDATE','EMPTY_EXCERPT',
    'EXCERPT_LIMIT','TOTAL_EXCERPT_LIMIT','ITEM_LIMIT','RECEIPT_PAYLOAD_LIMIT',
    'PROTOCOL_REJECTED','EVIDENCE_DISABLED','OTHER'})


def registration_reason(value):
    return value if isinstance(value,str) and value in REGISTRATION_SKIP_REASONS else 'OTHER'


def registration_snapshot(ledger):
    return (ledger.registration_validation_probes,len(ledger.items),ledger.dropped_items) if ledger else (0,0,0)


def tool_output_metadata(name,result):
    """Observe delivered output, never model arguments; no Repository access."""
    fields=dict(read_mode=None,read_text_chars=0,find_match_count=0,
                output_limited=result.output_limited is True)
    try:
        payload=json.loads(result.payload_json)
        data=payload.get('data',{})
        if result.status!='success' or payload.get('ok') is not True or not isinstance(data,dict):return fields
        if name=='read_document':
            mode=data.get('mode')
            if isinstance(mode,str) and mode in READ_MODES:fields['read_mode']=mode
            if isinstance(data.get('text'),str):fields['read_text_chars']=len(data['text'])
        elif name=='find_in_document' and isinstance(data.get('matches'),list):
            fields['find_match_count']=len(data['matches'])
    except (TypeError,ValueError,AttributeError):pass
    return fields


def completion_metadata(result,ledger,before,*,output,skip_reason=None):
    """Fixed structural counts; receipts per result, probes/items cumulative."""
    probes,items,dropped=registration_snapshot(ledger)
    try:
        receipts=json.loads(result.payload_json).get('evidence_receipts',[])
        receipt_count=len(receipts) if isinstance(receipts,list) else 0
    except (TypeError,ValueError,AttributeError):receipt_count=0
    reason=skip_reason if skip_reason is not None else ledger.registration_skip_reason if ledger else 'EVIDENCE_DISABLED'
    return dict(**output,registration_skip_reason=registration_reason(reason) if reason is not None else None,
        registration_skip_total=sum(ledger.registration_skip_counts.values()) if ledger else 0,
        evidence_registration_probes=probes,evidence_registration_probes_delta=max(0,probes-before[0]),
        evidence_count=items,evidence_count_delta=max(0,items-before[1]),
        evidence_dropped_items=dropped,evidence_dropped_items_delta=max(0,dropped-before[2]),receipt_count=receipt_count)


def record_completion(debug,name,result,ledger,before,*,output,skip_reason=None):
    # An unavailable/custom diagnostic hook cannot change tool semantics.
    try:
        if debug:debug.record_tool(name,'ok' if result.status=='success' else 'failed',
            phase='agent_pipeline',error_code=result.error_code,payload_chars=len(result.payload_json),
            **completion_metadata(result,ledger,before,output=output,skip_reason=skip_reason))
    except Exception:pass
