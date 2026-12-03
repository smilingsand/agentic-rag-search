"""Strict model-authored judgments; integrity is independent of semantic support."""
from .evidence_models import EvidenceOutput, EvidenceError, Support
from .evidence_protocol import decode_content,ContentError
from .safety import fingerprint


class EvidenceAssessment:
    def __init__(self, question, ledger, settings, *, record):
        self.question,self.ledger,self.settings,self.record=question,ledger,settings,record
        self.requirements={}; self.output=None
        self.reference_validity='not_checked'
        self.validation_status='not_assessed'
        self.missing=[]
        self.unresolved=[]

    def parse(self, content):
        output,_=decode_content(content,phase='final',max_chars=self.settings.max_structured_chars)
        return output

    def handle_research_content(self, content):
        return self._consume(content,phase='research',final=False,allow_unstructured=True)

    def validate_final_evidence_output(self, content, *, finalization=False):
        return self._consume(content,phase='finalization' if finalization else 'final',final=True)

    def update(self, content, *, final=False):
        # Keep the existing strict entry point for direct callers and regression fixtures.
        return self._consume(content,phase='final' if final else 'research',final=final)

    def _consume(self, content, *, phase, final, allow_unstructured=False):
        try:
            output,diagnostic=decode_content(content,phase=phase,max_chars=self.settings.max_structured_chars,
                allow_unstructured=allow_unstructured)
        except ContentError as exc:
            self.record(exc.diagnostic)
            raise
        if output is None:
            self.record(diagnostic);return None
        try:result=self._apply(output,final=final)
        except EvidenceError as exc:
            diagnostic.update(handling_decision='rejected',rule_error_code=exc.code)
            self.record(diagnostic);raise
        diagnostic['handling_decision']='validated_final' if final else 'accepted_interim_metadata'
        self.record(diagnostic)
        return result

    def _apply(self, output, *, final=False):
        new=dict(self.requirements)
        for req in output.requirements:
            if not 0<=req.question_start<req.question_end<=len(self.question) or not self.question[req.question_start:req.question_end].strip():
                raise EvidenceError('REQUIREMENT_QUESTION_ANCHOR_INVALID')
            if req.requirement_id in new and req!=new[req.requirement_id]:
                raise EvidenceError('REQUIREMENT_ID_REDEFINED')
            new[req.requirement_id]=req
        if len(new)>self.settings.max_requirements: raise EvidenceError('REQUIREMENT_LIMIT')
        if len(output.claims)>self.settings.max_claims: raise EvidenceError('CLAIM_LIMIT')
        known=set(self.ledger.items)
        for row in [*output.assessments,*output.claims,*output.conflicts]:
            reqs=getattr(row,'requirement_ids',None) or [row.requirement_id]
            if not set(reqs)<=set(new): raise EvidenceError('UNKNOWN_REQUIREMENT_ID')
            if not set(row.evidence_ids)<=known: raise EvidenceError('UNKNOWN_EVIDENCE_ID')
        # Planning updates cannot smuggle claims into tool metadata; final judgments
        # are only applied at the final response boundary.
        self.requirements=new
        if not final:
            self.record(dict(event='evidence_requirements',count=len(new),
                ids=sorted(new),descriptions={k:fingerprint(v.description) for k,v in new.items()}))
            return output
        if not new or not any(r.importance=='required' for r in new.values()):
            raise EvidenceError('EVIDENCE_REQUIREMENTS_MISSING')
        self.ledger.validate_all(); self.reference_validity='valid' if self.ledger.items else 'no_evidence'
        assessments={a.requirement_id:a for a in output.assessments}
        potential=set()
        for conflict in output.conflicts:
            if len(set(conflict.evidence_ids))<2: raise EvidenceError('CONFLICT_SOURCES_INVALID')
            if conflict.resolution=='potential_conflict':
                potential.update(conflict.requirement_ids)
                if any(not assessments.get(req) or assessments[req].semantic_support!=Support.potential_conflict
                    or not set(conflict.evidence_ids)<=set(assessments[req].evidence_ids) for req in conflict.requirement_ids):
                    raise EvidenceError('CONFLICT_ASSESSMENT_INCONSISTENT')
        for a in output.assessments:
            if a.semantic_support in {Support.supported,Support.partially_supported,Support.potential_conflict} and not a.evidence_ids:
                raise EvidenceError('SEMANTIC_SUPPORT_WITHOUT_EVIDENCE')
            if a.semantic_support in {Support.partially_supported,Support.unsupported,Support.pending} and not a.missing_information.strip():
                raise EvidenceError('MISSING_INFORMATION_REQUIRED')
            if a.semantic_support==Support.potential_conflict and a.requirement_id not in potential:
                raise EvidenceError('CONFLICT_RECORD_REQUIRED')
        covered=set()
        for claim in output.claims:
            if '[' in claim.statement or ']' in claim.statement:
                raise EvidenceError('MANUAL_CITATION_FORBIDDEN')
            if claim.kind=='fact' and (not claim.evidence_ids or claim.semantic_support!=Support.supported):
                raise EvidenceError('UNSUPPORTED_FACT_CLAIM')
            if claim.semantic_support in {Support.supported,Support.partially_supported,Support.potential_conflict} and not claim.evidence_ids:
                raise EvidenceError('SEMANTIC_SUPPORT_WITHOUT_EVIDENCE')
            if claim.semantic_support==Support.pending: raise EvidenceError('CLAIM_NOT_ASSESSED')
            for req in claim.requirement_ids:
                a=assessments.get(req)
                if not a or not set(claim.evidence_ids)<=set(a.evidence_ids): raise EvidenceError('CLAIM_ASSESSMENT_MISMATCH')
                if a.semantic_support==Support.potential_conflict:
                    if claim.kind!='uncertainty' or claim.semantic_support!=Support.potential_conflict:
                        raise EvidenceError('CONFLICT_ASSERTED_AS_FACT')
                elif claim.semantic_support==Support.supported and a.semantic_support not in {Support.supported,Support.partially_supported}:
                    raise EvidenceError('CLAIM_ASSESSMENT_MISMATCH')
                if claim.kind=='fact' and a.semantic_support==Support.supported: covered.add(req)
        self.missing=[req for req,r in new.items() if r.importance=='required' and
                      (req not in assessments or assessments[req].semantic_support!=Support.supported or req not in covered)]
        self.unresolved=[req for req in new if req not in assessments or
                         assessments[req].semantic_support!=Support.supported or req not in covered]
        self.output=output
        self.validation_status=('semantically_assessed' if not self.missing else
            'partially_supported' if any(c.evidence_ids and c.semantic_support in
                {Support.supported,Support.partially_supported} for c in output.claims) else 'unsupported')
        self.record(dict(event='evidence_final_assessment',reference_validity=self.reference_validity,
            semantic_assessor='same_model_same_context_not_independent',requirements=len(new),
            claims=len(output.claims),potential_conflicts=len(potential),missing_requirement_ids=self.missing,
            validation_status=self.validation_status))
        return output

    def audit(self):
        out=self.output
        assessments={a.requirement_id:a for a in out.assessments} if out else {}
        links={}
        for a in assessments.values():
            for eid in a.evidence_ids: links.setdefault(eid,set()).add(a.requirement_id)
        return dict(reference_validity=self.reference_validity,validation_status=self.validation_status,
            requirement_count=len(self.requirements),claim_count=len(out.claims) if out else 0,
            potential_conflict_count=sum(c.resolution=='potential_conflict' for c in out.conflicts) if out else 0,
            unsupported_claim_count=sum(c.semantic_support=='unsupported' for c in out.claims) if out else 0,
            citation_count=sum(len(c.evidence_ids) for c in out.claims) if out else 0,
            stop_decision=('evidence_sufficient' if out and not self.missing else 'bounded_incomplete' if out else 'not_assessed'),
            semantic_assessor='same_model_same_context_not_independent',question_summary=fingerprint(self.question),
            requirements=[dict(requirement_id=k,description_summary=fingerprint(r.description),importance=r.importance,
                question_start=r.question_start,question_end=r.question_end,
                semantic_support=assessments[k].semantic_support if k in assessments else 'pending',
                evidence_ids=assessments[k].evidence_ids if k in assessments else [],
                rationale_summary=fingerprint(assessments[k].rationale) if k in assessments else None,
                missing_information_summary=fingerprint(assessments[k].missing_information) if k in assessments else None)
                for k,r in self.requirements.items()],
            ledger=self.ledger.audit(links),missing_requirement_ids=self.missing if out else
                [k for k,r in self.requirements.items() if r.importance=='required'],
            unresolved_requirement_ids=self.unresolved if out else list(self.requirements),
            claims=[dict(claim_id=c.claim_id,statement_summary=fingerprint(c.statement),kind=c.kind,
                semantic_support=c.semantic_support,requirement_ids=c.requirement_ids,evidence_ids=c.evidence_ids) for c in out.claims] if out else [],
            conflicts=[dict(conflict_id=c.conflict_id,kind=c.kind,resolution=c.resolution,
                requirement_ids=c.requirement_ids,evidence_ids=c.evidence_ids,left_scope_summary=fingerprint(c.left_scope),
                right_scope_summary=fingerprint(c.right_scope),conditions_summary=fingerprint(c.conditions),
                rationale_summary=fingerprint(c.rationale)) for c in out.conflicts] if out else [])
