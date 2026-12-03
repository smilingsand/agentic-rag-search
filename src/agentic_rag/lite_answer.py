"""Deterministic Lite projection/rendering, shared by Session, CLI and Web."""
from copy import deepcopy

from agentic_rag.output_adapter.research_lite import PROTOCOL


def status_notice(status, *, answer_language):
    if status == 'PARTIAL':
        return ('Answer Status: 回答未完全覆盖问题。' if answer_language == 'zh'
                else 'Answer Status: The question is not fully covered by this answer.')
    if status not in ('COMPLETE', 'UNANSWERABLE'):
        return ('Answer Status: 回答的覆盖情况尚未确认。' if answer_language == 'zh'
                else 'Answer Status: Answer coverage has not been confirmed.')
    return ''


def checked_result(run):
    result = run.get('research_result')
    if (run.get('status') != 'completed' or not result or result.get('version') != PROTOCOL
            or result['validation'].get('structure') != 'passed'
            or result['validation'].get('reference_validity') not in {'valid', 'no_evidence'}):
        raise ValueError('RESEARCH_NOT_ACCEPTED')
    return result


def projection(result, *, answer_language):
    """Preserve each text exactly; never invent semantic-v3 facts or answer types."""
    refs = {r['evidence_id']: r for r in result['evidence_ledger_refs']}
    ids = list(dict.fromkeys(e for c in result['conclusions'] for e in c['evidence_ids']))
    mapping = {eid: 'C'+str(i+1) for i, eid in enumerate(ids)}
    citations = [dict(citation_id=mapping[eid], evidence_id=eid,
        document_reference=deepcopy(refs[eid]['document_reference']), artifact_sha256=refs[eid]['artifact_sha256'],
        start_line=refs[eid]['start_line'], end_line=refs[eid]['end_line']) for eid in ids]
    data = dict(research_protocol=PROTOCOL, answer_language=answer_language,
        requirements=deepcopy(result['requirements']), requirement_coverage='unverified',
        answer_status=result['validation'].get('answer_status', 'UNKNOWN'),
        conclusions=[dict(conclusion_id=c['conclusion_id'], statement=c['text'],
                          citation_ids=[mapping[e] for e in c['evidence_ids']]) for c in result['conclusions']],
        source_facts=[], citations=citations)
    return data


def fallback(result, *, answer_language='en'):
    data = projection(result, answer_language=answer_language)
    text = '\n\n'.join(c['statement'] + ((' '+' '.join('['+cid+']' for cid in c['citation_ids']))
        if c['citation_ids'] else '') for c in data['conclusions'])
    notice = status_notice(data['answer_status'], answer_language=answer_language)
    if notice:
        text += '\n\n'+notice
    return text, data['citations']


def structured(result, *, answer_language='en', include_status=True):
    data = projection(result, answer_language=answer_language)
    lines = [c['conclusion_id']+'. '+c['statement'] +
             ((' '+' '.join('['+cid+']' for cid in c['citation_ids'])) if c['citation_ids'] else '')
             for c in data['conclusions']]
    notice = status_notice(data['answer_status'], answer_language=answer_language) if include_status else ''
    if notice:
        lines.append(notice)
    for r in result['requirements']:
        lines.append(r['requirement_id']+': '+r['description'])
    for c in data['citations']:
        lines.append(f"[{c['citation_id']}] {c['document_reference']['title']}, lines {c['start_line']}–{c['end_line']}")
    return '\n\n'.join(lines)
