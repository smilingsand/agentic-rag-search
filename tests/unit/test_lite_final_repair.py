import json
import pytest
import httpx
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings, EvidenceSettings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.llm.chat import ChatTokenUsage
from agentic_rag.output_adapter.research_lite import ABSTENTIONS
from test_read_failure_diagnostics import observed_query


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', lambda *a, **k: pytest.fail('network'))


def usage(total=300):
    return ChatTokenUsage(prompt_tokens=total-20, completion_tokens=20, total_tokens=total)


def settings(**kwargs):
    return AgentSettings(max_llm_rounds=5, max_llm_attempts=6, max_tool_calls=8,
        max_total_tokens=30000, max_run_total_tokens=50000, max_lite_repair_attempts=1,
        evidence=EvidenceSettings(enabled=True), **kwargs)


class Model:
    def __init__(self, trigger='blank', research_rounds=2, outcome='valid', total=300):
        self.requests=[]; self.trigger=trigger; self.research_rounds=research_rounds; self.outcome=outcome; self.total=total
    def complete(self, request):
        self.requests.append(request); n=len(self.requests)
        if n == 1:
            result=mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r'))
        elif n < self.research_rounds:
            result=mock_response(mock_call('search_documents',dict(query='guide '+str(n)),'s'+str(n)))
        elif n == self.research_rounds:
            body='  \n \t ' if self.trigger=='blank' else json.dumps({'answers':[{'text':'No evidence is available.', 'evidence_ids':[]}]})
            result=mock_response(content=body)
        else:
            assert n == self.research_rounds+1 and request.tool_choice=='none' and request.tools==[] and request.response_format=='json_object'
            assert not any('No registered evidence.' in (m.content or '') for m in request.messages if m.role=='system')
            assert 'coverage' in request.messages[0].content
            ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            assert ids
            if self.outcome=='invalid': body=json.dumps({'answers':[{'text':'Invented', 'evidence_ids':[]}]})
            elif self.outcome=='forged': body=json.dumps({'answers':[{'text':'Invented', 'evidence_ids':['ev_000000000000_1']}]})
            elif self.outcome=='abstain': body=json.dumps({'answers':[{'text':ABSTENTIONS[1], 'evidence_ids':[]}]})
            else: body=json.dumps({'answers':[{'text':'Guide examples; other requested sources remain unverified.', 'evidence_ids':ids}]})
            result=mock_response(content=body)
        return result.model_copy(update={'usage':usage(self.total)})


def run(model, cfg=None):
    return DocumentAgent(model,published_dispatcher(observed_query()),cfg or settings(),research_protocol='semantic-lite-v1').run('Compare guide and another document')


@pytest.mark.parametrize('trigger,rounds,outcome',[('blank',5,'valid'),('unsourced',4,'valid'),('unsourced',4,'abstain')])
def test_one_repair_and_accounting(trigger,rounds,outcome):
    model=Model(trigger,rounds,outcome); result=run(model)
    assert result.status=='completed', (result.stop_reason,result.trace)
    assert result.llm_attempts==rounds+1 and result.research_llm_rounds==rounds and result.finalization_requests==1
    assert result.known_total_tokens==300*(rounds+1)==result.token_usage.total_tokens
    assert result.evidence_report['coverage_status']=='unverified'


@pytest.mark.parametrize('outcome,expected',[('invalid','LITE_UNSOURCED_ANSWER'),('forged','LITE_EVIDENCE_UNKNOWN')])
def test_repair_remains_strict(outcome,expected):
    model=Model(outcome=outcome); result=run(model)
    assert result.stop_reason==expected and result.answer is None and len(model.requests)==3


def test_attempt_limit_preserves_original_failure():
    model=Model(); cfg=settings().model_copy(update={'max_llm_attempts':2})
    result=run(model,cfg)
    assert result.stop_reason=='EMPTY_FINAL_ANSWER' and len(model.requests)==2 and result.finalization_requests==0


def test_insufficient_budget_does_not_call_repair():
    class LowBudget(Model):
        def complete(self, request):
            response=super().complete(request)
            return response.model_copy(update={'usage':usage(300 if len(self.requests)==1 else 29000)})
    model=LowBudget(); result=run(model)
    assert len(model.requests)==2 and result.stop_reason=='EMPTY_FINAL_ANSWER' and result.answer is None
    assert any(e.get('event')=='lite_repair_decision' and e.get('decision')=='rejected' and e.get('rejection_reason')=='BUDGET_OR_CONTEXT_LIMIT' for e in result.trace)


def test_valid_abstention_without_evidence_does_not_retry():
    class Abstain:
        requests=[]
        def complete(self,request):
            self.requests.append(request)
            return mock_response(content=json.dumps({'answers':[{'text':ABSTENTIONS[1],'evidence_ids':[]}]})).model_copy(update={'usage':usage()})
    model=Abstain(); result=run(model)
    assert result.status=='completed' and len(model.requests)==1 and result.finalization_requests==0


def test_blank_without_evidence_retries_with_exact_abstention():
    class NoEvidence:
        def __init__(self): self.requests=[]
        def complete(self, request):
            self.requests.append(request)
            if len(self.requests)==1: return mock_response(content='  ').model_copy(update={'usage':usage()})
            assert request.tool_choice=='none' and not request.tools
            assert '"ledger_evidence_count":0' in request.messages[0].content
            return mock_response(content=json.dumps({'answers':[{'text':ABSTENTIONS[1],'evidence_ids':[]}]})).model_copy(update={'usage':usage()})
    model=NoEvidence(); result=run(model)
    assert result.status=='completed' and len(model.requests)==2 and result.finalization_requests==1


def test_full_research_attempt_limit_prevents_sixth_call():
    model=Model(research_rounds=5); cfg=settings().model_copy(update={'max_llm_attempts':5})
    result=run(model,cfg)
    assert result.stop_reason=='EMPTY_FINAL_ANSWER' and len(model.requests)==5 and result.finalization_requests==0


def test_valid_evidence_output_does_not_retry():
    class Valid(Model):
        def complete(self, request):
            if not self.requests: return super().complete(request)
            self.requests.append(request)
            ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            return mock_response(content=json.dumps({'answers':[{'text':'Guide example', 'evidence_ids':ids}]})).model_copy(update={'usage':usage()})
    model=Valid(); result=run(model)
    assert result.status=='completed' and len(model.requests)==2 and result.finalization_requests==0


def test_changed_source_before_repair_fails_closed():
    q=observed_query()
    class Stale(Model):
        def complete(self, request):
            result=super().complete(request)
            if len(self.requests)==2: q.repository.active=False
            return result
    model=Stale(); result=DocumentAgent(model,published_dispatcher(q),settings(),research_protocol='semantic-lite-v1').run('Compare sources')
    assert result.answer is None and result.status=='failed' and len(model.requests)==2
    assert any(e.get('rejection_reason')=='EVIDENCE_INVALID' for e in result.trace)


def test_repair_actual_usage_above_hard_limit_fails():
    class Overspend(Model):
        def complete(self, request):
            response=super().complete(request)
            if len(self.requests)==3: return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=300,completion_tokens=29600,total_tokens=29900)})
            return response
    model=Overspend(); result=run(model)
    assert result.stop_reason=='TOKEN_LIMIT' and result.answer is None and result.known_total_tokens==30500


def test_q9_section_rejection_then_empty_answers_repair(monkeypatch):
    from test_read_presentation import setup_query
    from agentic_rag.tools.document_models import DocumentToolLimits
    q,dispatcher,_=setup_query(monkeypatch, '# Ethereum PoS\n' + 'verified validator detail\n'*120)
    q.read_tool.limits=DocumentToolLimits(max_lines_per_call=101)
    section=q.read_tool.execute(dict(document_id='generic-id',mode='overview')).headings[0].section_id
    class Replay:
        def __init__(self): self.requests=[]
        def complete(self, request):
            self.requests.append(request); n=len(self.requests)
            args=dict(document_id='generic-id',mode='section',section_id=section)
            if n==1: response=mock_response(mock_call('read_document',{**args,'max_lines':102},'invalid'))
            elif n==2:
                assert any('TOOL_REQUEST_INVALID' in (m.content or '') for m in request.messages)
                response=mock_response(mock_call('read_document',args,'corrected'))
            elif n==3: response=mock_response(content='{"answers":[]}')
            else:
                assert n==4 and request.tool_choice=='none' and not request.tools
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                assert len(ids)==1
                response=mock_response(content=json.dumps({'answers':[{'text':'Ethereum validator detail.', 'evidence_ids':ids}]}))
            return response.model_copy(update={'usage':usage()})
    model=Replay(); result=DocumentAgent(model,dispatcher,settings(),research_protocol='semantic-lite-v1').run('Compare Ethereum and Bitcoin')
    assert result.status=='completed_with_tool_errors' and result.stop_reason=='FINAL_ANSWER', (result.stop_reason,result.trace)
    assert result.finalization_requests==1 and result.known_total_tokens==1200
    assert all('Bitcoin' not in row['text'] for row in result.evidence_report['research_result']['conclusions'])
    assert any(e.get('event')=='lite_repair_started' and e.get('reason')=='LITE_ANSWERS_INVALID' for e in result.trace)


@pytest.mark.parametrize('limit', ['attempts','tokens','repair_disabled'])
def test_empty_answers_without_budget_never_retries(limit):
    class Empty(Model):
        def complete(self,request):
            if not self.requests: return super().complete(request)
            self.requests.append(request)
            total=29000 if limit=='tokens' else 300
            return mock_response(content='{"answers":[]}').model_copy(update={'usage':usage(total)})
    cfg=settings()
    if limit=='attempts': cfg=cfg.model_copy(update={'max_llm_attempts':2})
    if limit=='repair_disabled': cfg=cfg.model_copy(update={'max_lite_repair_attempts':0})
    model=Empty(); result=run(model,cfg)
    assert len(model.requests)==2 and result.answer is None and result.stop_reason=='LITE_ANSWERS_INVALID'


def test_empty_answers_repair_rejects_unknown_receipt():
    class Empty(Model):
        def complete(self,request):
            if len(self.requests)==1:
                self.requests.append(request)
                return mock_response(content='{"answers":[]}').model_copy(update={'usage':usage()})
            return super().complete(request)
    model=Empty(outcome='forged'); result=run(model)
    assert result.stop_reason=='LITE_EVIDENCE_UNKNOWN' and result.answer is None and len(model.requests)==3


def test_real_yaml_blank_stop_repairs_with_receipt():
    from pathlib import Path
    from types import SimpleNamespace
    from agentic_rag.agent.models import load_agent_settings
    root=Path(__file__).resolve().parents[2]
    cfg=load_agent_settings(settings=SimpleNamespace(project_root=root))
    assert cfg.max_finalization_requests==0 and cfg.max_lite_repair_attempts==1
    cfg=cfg.model_copy(update={'evidence':cfg.evidence.model_copy(update={'enabled':True})})
    model=Model(); result=run(model,cfg)
    assert result.status=='completed' and len(model.requests)==3
    assert result.answer and result.evidence_report['research_result']['conclusions']
    assert any(e.get('event')=='lite_repair_decision' and e.get('decision')=='accepted'
               and e.get('receipt_count')==1 for e in result.trace)


def test_blank_repair_is_attempted_only_once():
    class BlankAgain(Model):
        def complete(self,request):
            if len(self.requests)==2:
                self.requests.append(request)
                assert request.tool_choice=='none' and not request.tools
                return mock_response(content='  ').model_copy(update={'usage':usage()})
            return super().complete(request)
    model=BlankAgain(); result=run(model,settings().model_copy(update={'max_finalization_requests':0}))
    assert result.stop_reason=='EMPTY_FINAL_ANSWER' and result.answer is None and len(model.requests)==3
    assert any(e.get('rejection_reason')=='REPAIR_ALREADY_USED' for e in result.trace)


def test_invalid_dsml_receipt_repairs_once():
    class DSML(Model):
        def complete(self,request):
            if len(self.requests)==1:
                self.requests.append(request)
                return mock_response(content=" </parameter></invoke></calls> ['doc-3']").model_copy(update={'usage':usage()})
            return super().complete(request)
    model=DSML(); result=run(model)
    assert result.status=='completed' and len(model.requests)==3
    assert result.evidence_report['coverage_status']=='unverified'
    assert any(e.get('event')=='lite_repair_started' and e.get('reason')=='LITE_FORMAT_INVALID' for e in result.trace)


def test_invalid_dsml_after_pre_dispatch_parameter_rejection_repairs():
    class Rejected(Model):
        def complete(self,request):
            n=len(self.requests)
            if n==0:
                self.requests.append(request)
                return mock_response(mock_call('read_document',dict(document_id='generic-id',mode='section',section_id='x',max_lines=-1),'invalid')).model_copy(update={'usage':usage()})
            if n==1:
                self.requests.append(request)
                return mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'read')).model_copy(update={'usage':usage()})
            if n==2:
                self.requests.append(request)
                return mock_response(content="</parameter></invoke> ['doc-3']").model_copy(update={'usage':usage()})
            self.requests.append(request)
            ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
            assert len(ids)==1
            return mock_response(content=json.dumps({'answers':[{'text':'Guide example.', 'evidence_ids':ids}]})).model_copy(update={'usage':usage()})
    model=Rejected(); result=run(model)
    assert result.status=='completed' and len(model.requests)==4
    assert 'PRE_DISPATCH_PARAMETER_REJECTION' in result.warnings and result.errors
    assert result.evidence_report['coverage_status']=='unverified'


@pytest.mark.parametrize('mode', ['again','no_receipt','attempt_limit','execution_error'])
def test_format_repair_remains_bounded(mode):
    class Script:
        def __init__(self): self.requests=[]
        def complete(self,request):
            self.requests.append(request); n=len(self.requests)
            if n==1 and mode=='execution_error':
                response=mock_response(mock_call('read_document',dict(document_id='missing-id',start_line=1,stop_line=1),'bad'))
            elif n==1 and mode!='no_receipt':
                response=mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r'))
            elif n==1:
                response=mock_response(content='</invoke>')
            elif mode=='no_receipt':
                response=mock_response(content=json.dumps({'answers':[{'text':'Invented fact','evidence_ids':[]}]}))
            else:
                response=mock_response(content='</parameter></invoke>')
            return response.model_copy(update={'usage':usage()})
    model=Script(); cfg=settings()
    if mode=='attempt_limit': cfg=cfg.model_copy(update={'max_llm_attempts':2})
    result=run(model,cfg)
    assert result.answer is None
    assert len(model.requests)==(3 if mode=='again' else 2)
    if mode=='again': assert result.stop_reason=='LITE_FORMAT_INVALID'
    if mode=='no_receipt': assert result.stop_reason=='LITE_UNSOURCED_ANSWER'
    if mode=='execution_error': assert any(e.get('rejection_reason')=='PRIOR_TOOL_OR_EVIDENCE_ERROR' for e in result.trace)


def test_q9_scripted_search_sections_format_repair_and_presentation(monkeypatch):
    from hashlib import sha256
    from agentic_rag.repository.models import DocumentReference
    from agentic_rag.research import PublishedResearch
    from test_q4_synthetic_continuation import Query, FourDocuments
    from test_m6_user_presentation import Presenter
    monkeypatch.setattr('agentic_rag.repository.published.PublishedDocumentRepository',FourDocuments)
    q=Query()
    for doc,name in [('doc-2','Bitcoin'),('doc-3','Ethereum')]:
        text='# First consensus\nverified first detail\n# Second consensus\nverified second detail\n'
        digest=sha256(text.encode()).hexdigest(); ref=q.repository.refs[doc].model_dump(mode='json')
        ref['title']=name+' guide';ref['source_sha256']=digest;ref['published']['unit']['content_asset']['sha256']=digest
        q.repository.refs[doc]=DocumentReference.model_validate(ref);q.repository.texts[doc]=text
    class Script:
        def __init__(self):self.requests=[]
        def close(self):pass
        def complete(self,request):
            self.requests.append(request); n=len(self.requests)
            if n==1:response=mock_response(mock_call('search_documents',{'query':'Bitcoin Ethereum'},'s'))
            elif n==2:response=mock_response(mock_call('read_document',{'document_id':'doc-3','mode':'overview'},'overview'))
            elif n==3:
                page=next(json.loads(m.content)['data'] for m in request.messages if m.role=='tool' and m.tool_call_id=='overview')
                sections=page['headings']
                response=mock_response(*[mock_call('read_document',dict(document_id='doc-3',mode='section',section_id=sections[i]['section_id'],max_lines=cap),'r'+str(i)) for i,cap in enumerate((100,30))])
            elif n==4:response=mock_response(mock_call('search_documents',{'query':'another topic'},'s2'))
            elif n==5:response=mock_response(content="</parameter></invoke></calls> ['doc-3']")
            else:
                assert n==6 and request.tool_choice=='none' and not request.tools and request.response_format=='json_object'
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                assert ids
                response=mock_response(content=json.dumps({'answers':[{'text':'Ethereum has verified details.', 'evidence_ids':ids}]}))
            return response.model_copy(update={'usage':usage()})
    model=Script(); presenter=Presenter(); calls=[]
    def factory():
        calls.append(1);return model if len(calls)==1 else presenter
    result=PublishedResearch(q,provider_factory=factory).answer('对比 Bitcoin 与 Ethereum 的设计',answer_mode='user')
    assert result['status']=='completed' and result['presentation_status']=='success',result
    assert len(model.requests)==6 and len(presenter.requests)==1
    assert {r['target']:r['state'] for r in result['source_coverage']}=={'Bitcoin':'discovered_unread','Ethereum':'verified_source_receipt'}
    assert all(s['document_id']=='doc-3' for s in result['sources']) and result['coverage_verified'] is False


@pytest.mark.parametrize('limit', ['attempts','tokens','repair_disabled'])
def test_invalid_format_without_admission_cannot_retry(limit):
    class Invalid(Model):
        def complete(self,request):
            if not self.requests:return super().complete(request)
            self.requests.append(request)
            return mock_response(content='</invoke>').model_copy(update={'usage':usage(29000 if limit=='tokens' else 300)})
    cfg=settings()
    if limit=='attempts':cfg=cfg.model_copy(update={'max_llm_attempts':2})
    if limit=='repair_disabled':cfg=cfg.model_copy(update={'max_lite_repair_attempts':0})
    model=Invalid();result=run(model,cfg)
    assert len(model.requests)==2 and result.answer is None and result.stop_reason=='LITE_FORMAT_INVALID'


def test_invalid_format_during_finalization_can_use_one_repair():
    class FinalDSML(Model):
        def complete(self, request):
            if len(self.requests)==1:
                self.requests.append(request)
                assert request.tool_choice=='none'
                return mock_response(content='</parameter></invoke>').model_copy(update={'usage':usage()})
            return super().complete(request)
    model=FinalDSML();cfg=settings().model_copy(update={'max_llm_rounds':1,'allow_finalization':True})
    result=run(model,cfg)
    assert result.status=='completed' and len(model.requests)==3, (result.stop_reason,result.trace)
    assert result.finalization_requests==2
