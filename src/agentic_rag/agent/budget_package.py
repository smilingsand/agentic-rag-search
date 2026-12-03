"""Small, per-run research allowance; source text never controls the policy."""
import json
import re
import unicodedata

from agentic_rag.llm.chat import parse_arguments


class BudgetPackage:
    """Per-run, configured cumulative allowances for verified fresh progress."""

    KEYS = ('max_llm_rounds', 'max_llm_attempts', 'max_tool_calls',
            'max_total_tokens', 'max_run_total_tokens')

    def __init__(self, settings, *, enabled):
        self.initial = {k: getattr(settings, k) for k in self.KEYS}
        self.levels = [p.model_dump() for p in settings.budget_packages.packages]
        self.caps = self.levels[-1] if self.levels else self.initial
        self.enabled = bool(enabled and settings.budget_packages.enabled)
        self.events = []
        self.last_receipts = 0
        self.pending = None
        self.pending_document = None
        self.seen = set()
        self.packages = 0
        self.candidates = set()

    def observe_search(self, data, *, question, query):
        # Call only after the dispatcher validates its original single-use proof.
        def terms(value):
            text = unicodedata.normalize('NFKC', value).casefold()
            words = set(re.findall(r'[a-z0-9]{3,}', text))
            for block in re.findall(r'[\u3400-\u9fff]+', text):
                words.update(block[i:i+2] for i in range(len(block)-1))
            return words
        if not isinstance(query, str) or not (terms(question) & terms(query)):
            return
        rows = data.get('results')
        if data.get('result_kind') == 'candidate_documents' and isinstance(rows, list) and rows:
            doc = rows[0].get('document_id') if isinstance(rows[0], dict) else None
            if isinstance(doc, str) and len(self.candidates) < 16:
                self.candidates.add(doc)

    def observe(self, call, result, *, receipt_count, previous_receipt_count, trusted, ledger=None):
        # This method is called only after Ledger has verified the native dispatch.
        if not self.enabled or not trusted or call.name not in {'read_document', 'find_in_document'}:
            return
        if result.status != 'success' or not result.executed or result.reused or result.output_limited:
            return
        try:
            args, error = parse_arguments(call.arguments)
            data = json.loads(result.payload_json)['data']
            if error:
                return
            doc = args.get('document_id')
            # A separate document's navigation must not erase an opportunity;
            # a subsequent operation on the same document may consume it.
            if doc == self.pending_document:
                self.pending = self.pending_document = None
            if call.name == 'find_in_document':
                cursor = data.get('next_cursor')
                if (not isinstance(doc, str) or doc not in self.candidates
                        or receipt_count <= previous_receipt_count or receipt_count <= self.last_receipts):
                    return
                opportunity = None
                if data.get('has_more') is True and isinstance(cursor, dict):
                    opportunity = 'VERIFIED_FIND_CURSOR'
                elif ledger is not None and type(data.get('total_lines')) is int:
                    ranges = sorted((item.reference.position.start_line, item.reference.position.end_line)
                        for item in ledger.items.values()
                        if item.reference.document_reference.document_id == doc)
                    end = 0
                    for start, stop in ranges:
                        if start > end + 1:
                            break
                        end = max(end, stop)
                    if ranges and end < data['total_lines']:
                        opportunity = 'VERIFIED_FIND_UNREAD_RANGE'
                if not opportunity:
                    return
                key = ('find', doc, receipt_count, json.dumps(cursor, sort_keys=True))
                if key in self.seen:
                    return
                self.seen.add(key)
                self.pending = opportunity
                self.pending_document = doc
                return
            if data.get('mode') == 'overview' or not data.get('has_more'):
                return
            start, end = data.get('start_line'), data.get('end_line')
            if (not isinstance(doc, str) or doc not in self.candidates or type(start) is not int
                    or type(end) is not int or start > end or receipt_count <= previous_receipt_count):
                return
            key = (doc, data.get('artifact_sha256'), start, end)
            if key in self.seen or receipt_count <= self.last_receipts:
                return
            self.seen.add(key)
            self.pending = 'VERIFIED_TRUNCATED_READ'
            self.pending_document = doc
        except (ValueError, TypeError, KeyError):
            return

    def decide(self, settings, *, receipt_count, reserve_ok, healthy):
        reason = ('DISABLED' if not self.enabled else
                  'HARD_CAP' if self.packages >= len(self.levels) else
                  'NO_FRESH_TRUNCATED_READ' if not self.pending else
                  'NO_NEW_EVIDENCE' if receipt_count <= self.last_receipts else
                  'PRIOR_ERROR_OR_UNKNOWN_USAGE' if not healthy else
                  'CLOSING_RESERVE' if not reserve_ok else None)
        before = {k: getattr(settings, k) for k in self.KEYS}
        if reason:
            self.events.append(dict(decision='rejected', reason=reason, allowance=before, delta={k: 0 for k in self.KEYS}))
            self.pending = None
            self.pending_document = None
            return settings
        after = self.levels[self.packages]
        delta = {k: after[k] - before[k] for k in self.KEYS}
        self.packages += 1
        self.last_receipts = receipt_count
        self.events.append(dict(decision='accepted', reason=self.pending, allowance=after, delta=delta))
        self.pending = None
        self.pending_document = None
        return settings.model_copy(update=after)

    def summary(self, settings, *, known_total_tokens=0, admission=None):
        return dict(enabled=self.enabled, initial=self.initial,
            allowance={k: getattr(settings, k) for k in self.KEYS}, caps=self.caps,
            max_total_tokens=settings.max_total_tokens, max_run_total_tokens=settings.max_run_total_tokens,
            max_wall_time_seconds=settings.max_wall_time_seconds,
            known_total_tokens=known_total_tokens, token_admission=admission or {},
            estimated_cost_usd=None, events=self.events)
