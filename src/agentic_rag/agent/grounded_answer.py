"""Render only validated links and explicitly labelled model-authored claims."""
from .evidence_models import Support


def citation(item):
    ref=item.reference
    # Titles are data; prevent title text from introducing Markdown links/lines.
    title=' '.join(ref.document_reference.title.split())
    title=title.replace('[','(').replace(']',')')
    return f'[{title}, lines {ref.position.start_line}–{ref.position.end_line}]'


def render_grounded_answer(assessment):
    out=assessment.output
    lines=[]
    for claim in out.claims:
        prefix=('Unresolved source difference: ' if claim.semantic_support==Support.potential_conflict else
                'Unconfirmed: ' if claim.semantic_support==Support.unsupported else
                'Inference: ' if claim.kind=='inference' else
                'Partially supported: ' if claim.semantic_support==Support.partially_supported else '')
        if not prefix and any(a.requirement_id in claim.requirement_ids and a.semantic_support==Support.partially_supported for a in out.assessments):
            prefix='Supported portion: '
        citations=' '.join(citation(assessment.ledger.items[eid]) for eid in claim.evidence_ids)
        lines.append(prefix+claim.statement+(' '+citations if citations else ''))
    # Even omitted assessments/claims cannot silently erase a known required gap.
    for req in assessment.unresolved:
        r=assessment.requirements[req]
        a=next((v for v in out.assessments if v.requirement_id==req),None)
        if a and a.semantic_support==Support.potential_conflict:
            cites=' '.join(citation(assessment.ledger.items[eid]) for eid in a.evidence_ids)
            lines.append(f'Unresolved source difference — {r.description}. Do not assume it is resolved. {cites}')
        else:
            detail=a.missing_information if a and a.missing_information else 'No complete supported claim was established.'
            lines.append(f'Cannot fully confirm — {r.description}: {detail}')
    return '\n\n'.join(lines)
