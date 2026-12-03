"""Small Research wire protocol; only trusted current-run receipts become references."""
from copy import deepcopy
from dataclasses import asdict, dataclass

from agentic_rag.agent.evidence_models import EvidenceError

PROTOCOL = 'semantic-lite-v1'
# Exact, complete messages only. No keyword classifier or inferred answer types.
ABSTENTIONS = ('现有资料不足，无法确定。', 'The available evidence is insufficient to determine an answer.')


@dataclass(frozen=True)
class ResearchResult:
    version: str
    question: str
    requirements: list[dict]
    conclusions: list[dict]
    evidence_ledger_refs: list[dict]
    validation: dict
    run_metadata: dict

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class ResearchLiteContext:
    question: str
    run_id: str
    ledger: object
    requirements: tuple[dict, ...]
    max_answers: int = 16
    max_text_chars: int = 8000
    goals: tuple[dict, ...] = ()


class ResearchLiteProtocol:
    name = PROTOCOL
    normalize_controls = True

    def validate(self, obj, error, context):
        if error or set(obj) not in ({'answers'}, {'answers', 'answer_status'}):
            return 'LITE_FORMAT_INVALID'
        rows = obj['answers']
        if not isinstance(rows, list) or not 1 <= len(rows) <= context.max_answers:
            return 'LITE_ANSWERS_INVALID'
        total = 0
        records = {e['evidence_id']: e for e in context.ledger.audit()['items']}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'text', 'evidence_ids'}:
                return 'LITE_ANSWER_FIELDS_INVALID'
            if not isinstance(row['text'], str) or not row['text'].strip():
                return 'LITE_TEXT_INVALID'
            total += len(row['text'])
            ids = row['evidence_ids']
            if (not isinstance(ids, list) or any(type(e) is not str for e in ids)
                    or len(ids) != len(set(ids))):
                return 'LITE_EVIDENCE_IDS_INVALID'
            if not ids and row['text'] not in ABSTENTIONS:
                return 'LITE_UNSOURCED_ANSWER'
            for eid in ids:
                item = context.ledger.items.get(eid)
                record = records.get(eid)
                if item is None or record is None:
                    return 'LITE_EVIDENCE_UNKNOWN'
                if (item.run_id != context.run_id or item.source_kind not in {'read_reference', 'find_context'}
                        or record['record_status'] != 'included_in_provider_request'
                        or not record['included_call_ids']):
                    return 'LITE_EVIDENCE_UNTRUSTED'
        if total > context.max_text_chars:
            return 'LITE_ANSWER_LIMIT'
        try:
            context.ledger.validate_all()
        except EvidenceError as exc:
            return exc.code
        return None

    def assemble(self, obj, context):
        ids = list(dict.fromkeys(e for row in obj['answers'] for e in row['evidence_ids']))
        records = {e['evidence_id']: e for e in context.ledger.audit()['items']}
        refs = [deepcopy(records[e]) for e in ids]
        conclusions = [dict(conclusion_id=f'C{i+1}', text=row['text'], evidence_ids=list(row['evidence_ids']),
                            requirement_ids=None, requirement_association='unverified')
                       for i, row in enumerate(obj['answers'])]
        raw_status = obj.get('answer_status')
        status = raw_status if type(raw_status) is str and raw_status in ('COMPLETE','PARTIAL','UNANSWERABLE') else 'UNKNOWN'
        status_reason = ('MISSING' if 'answer_status' not in obj else
                         'INVALID_VALUE' if status == 'UNKNOWN' else 'VALID')
        pure_abstention = len(obj['answers']) == 1 and obj['answers'][0]['text'] in ABSTENTIONS
        abstention = pure_abstention and obj['answers'][0]['evidence_ids'] == []
        partial_abstention = any(row['text'] in ABSTENTIONS for row in obj['answers'])
        # Only exact complete abstention permits UNANSWERABLE; an abstention is
        # not a structurally complete or partial substantive answer either.
        if (status == 'UNANSWERABLE' and not abstention) or (pure_abstention and status in ('COMPLETE','PARTIAL')):
            status = 'UNKNOWN'
            status_reason = 'STRUCTURAL_CONFLICT'
        elif status == 'COMPLETE' and partial_abstention:
            status = 'PARTIAL'
            status_reason = 'STRUCTURAL_CONFLICT'
        return ResearchResult(PROTOCOL, context.question, deepcopy(list(context.requirements)), conclusions, refs,
            dict(structure='passed', reference_validity='valid' if ids else 'no_evidence',
                 structural_coverage='unverified', semantic_coverage='unverified',
                 requirement_association='not_recorded', requirement_count=len(context.requirements),
                 answer_unit_count=len(conclusions), semantic_support='not_independently_verified',
                 answer_verified=False, answer_status=status, answer_status_reason=status_reason), dict(run_id=context.run_id, research_protocol=PROTOCOL,
                                             goals=deepcopy(list(context.goals))))
