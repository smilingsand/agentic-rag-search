"""Final status remains optional and never weakens the evidence contract."""
import json
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.models import AgentSettings,EvidenceSettings,load_agent_settings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.output_adapter.research_lite import ABSTENTIONS
from agentic_rag.lite_answer import fallback
from test_goal_replay import fixture_query,receipts,usage


def execute(status, *, question='One question?', abstain=False, mode='regular', invalid_id=False, answer_cap=None, include_null=False):
    class Model:
        calls=0
        requests=[]
        def complete(self,request):
            self.calls+=1;self.requests.append(request)
            if self.calls==1:
                return usage(mock_response(mock_call('find_in_document',{'document_id':'guide','query':'fact','context_lines':0},'f')))
            if mode=='double_blank':
                return usage(mock_response(content='   '))
            if mode in ('blank','invalid','empty_array') and self.calls==2:
                raw = '   ' if mode=='blank' else '{broken' if mode=='invalid' else json.dumps({'answers':[],'answer_status':'PARTIAL'})
                return usage(mock_response(content=raw))
            ids=receipts(request)
            rows=[{'text':ABSTENTIONS[1],'evidence_ids':[]}] if abstain else [
                {'text':'Evidence-backed answer.','evidence_ids':['ev_forged'] if invalid_id else ids[:1]}]
            if abstain=='cited':
                rows=[{'text':ABSTENTIONS[1],'evidence_ids':ids[:1]}]
            if abstain=='mixed':
                rows=[{'text':'Evidence-backed answer.','evidence_ids':ids[:1]}, {'text':ABSTENTIONS[1],'evidence_ids':[]}]
            data={'answers':rows}
            if status is not None or include_null: data['answer_status']=status
            return usage(mock_response(content=json.dumps(data)))
    cfg=load_agent_settings().model_copy(update={'evidence':EvidenceSettings(enabled=True)})
    if mode=='close':
        cfg=AgentSettings(max_llm_rounds=1,max_llm_attempts=3,max_total_tokens=30000,
                          max_run_total_tokens=50000,evidence=EvidenceSettings(enabled=True))
    if answer_cap is not None: cfg=cfg.model_copy(update={'max_answer_chars':answer_cap})
    model=Model()
    run=DocumentAgent(model,published_dispatcher(fixture_query({'guide':'fact appears here'})),cfg,
                      research_protocol='semantic-lite-v1').run(question)
    return model,run


@pytest.mark.parametrize('status,abstain,expected',[
    ('COMPLETE',False,'COMPLETE'),('PARTIAL',False,'PARTIAL'),('UNANSWERABLE',True,'UNANSWERABLE'),
    (None,False,'UNKNOWN'),('',False,'UNKNOWN'),('WRONG',False,'UNKNOWN'),([],False,'UNKNOWN'),
    ('COMPLETE',True,'UNKNOWN'),('UNANSWERABLE',False,'UNKNOWN'),('PARTIAL',True,'UNKNOWN'),
])
def test_single_question_status_is_advisory_and_bounded(status,abstain,expected):
    model,run=execute(status,abstain=abstain)
    assert run.status=='completed', (run.stop_reason,run.errors)
    assert model.calls==2
    assert run.evidence_report['research_result']['validation']['answer_status']==expected
    assert bool(run.evidence_report['research_result']['evidence_ledger_refs']) != abstain


@pytest.mark.parametrize('mode', ['blank','invalid','empty_array','close'])
def test_repair_and_closing_use_same_status_contract(mode):
    model,run=execute('COMPLETE',mode=mode)
    assert run.status=='completed',(run.stop_reason,run.errors)
    assert model.calls==(2 if mode=='close' else 3)
    assert model.requests[-1].tool_choice=='none'
    assert run.evidence_report['research_result']['validation']['answer_status']=='COMPLETE'


def test_forged_evidence_still_rejected():
    _,run=execute('COMPLETE',invalid_id=True)
    assert run.status=='failed' and run.answer is None


@pytest.mark.parametrize('question', ['\u57fa\u91d1\u4ece\u4e1a\u8d44\u683c\u8003\u8bd5\u8003\u54ea\u4e9b\u79d1\u76ee\uff1f\u5982\u4f55\u7b97\u8003\u8bd5\u5408\u683c\uff1f\u5408\u683c\u540e\u53ef\u4ee5\u53d6\u5f97\u4ec0\u4e48\u8d44\u683c\uff1f\u6210\u7ee9\u4e00\u76f4\u6709\u6548\u5417\uff1f', '\u5982\u4f55\u5408\u683c\uff1f\u53d6\u5f97\u4ec0\u4e48\u8d44\u683c\uff1f'])
def test_multiclause_uses_same_final_status(question):
    model,run=execute('COMPLETE',question=question)
    assert run.status=='completed' and model.calls<=3
    assert run.evidence_report['research_result']['validation']['answer_status']=='COMPLETE'
    assert 'not been confirmed complete' not in fallback(run.evidence_report['research_result'],answer_language='en')[0]


def test_presentation_and_fallback_follow_same_status():
    from agentic_rag.user_answer import create_user_answer
    from test_m6_user_presentation import Presenter
    for status,notice in [('COMPLETE',False),('PARTIAL',True),(None,True)]:
        _,result=execute(status,question='First? Second?')
        research=result.evidence_report['research_result']
        run={'status':'completed','run_id':result.run_id,'research_protocol':'semantic-lite-v1',
            'research_result':research,'answer_language':'en','presentation_language':'en','mode':'user',
            'token_usage':{'total_tokens':0},'usage_complete':True}
        assert all(g['status']=='PENDING' for g in result.evidence_report['goals'])
        presented=create_user_answer(run,lambda:Presenter())
        assert presented['input']['answer_status']==(status or 'UNKNOWN')
        assert 'goals' not in presented['input']
        assert presented['presentation_status']=='success'
        marker='not fully covered' if status=='PARTIAL' else 'not been confirmed'
        assert (marker in presented['answer_text'])==notice
        assert (marker in fallback(research, answer_language='en')[0])==notice


def test_complete_with_supported_answer_and_exact_abstention_is_partial():
    _,run=execute('COMPLETE',abstain='mixed')
    assert run.status=='completed'
    assert run.evidence_report['research_result']['validation']['answer_status']=='PARTIAL'


@pytest.mark.parametrize('status',['COMPLETE','UNANSWERABLE'])
def test_cited_pure_abstention_cannot_claim_complete_or_strict_unanswerable(status):
    _,run=execute(status,abstain='cited')
    assert run.status=='completed'
    assert run.evidence_report['research_result']['validation']['answer_status']=='UNKNOWN'


def test_two_blank_outputs_keep_existing_failure_semantics():
    model,run=execute('COMPLETE',mode='double_blank')
    assert model.calls==3 and run.status=='failed' and run.stop_reason=='EMPTY_FINAL_ANSWER'
    assert run.answer is None


@pytest.mark.parametrize('status',[None,'', 'INVALID'])
def test_multi_question_missing_or_invalid_status_preserves_answer_without_repair(status):
    model,run=execute(status,question='First? Second?')
    assert run.status=='completed' and run.stop_reason=='FINAL_ANSWER'
    assert run.evidence_report['research_result']['validation']['answer_status']=='UNKNOWN'
    assert run.evidence_report['research_result']['conclusions'][0]['text']=='Evidence-backed answer.'
    assert not any(e.get('event')=='lite_repair_started' for e in run.trace)
    assert model.calls==2


def test_unknown_status_notice_does_not_exhaust_answer_length_limit():
    _,baseline=execute('COMPLETE')
    cap=len(baseline.answer)
    _,run=execute('invalid',answer_cap=cap)
    assert run.status=='completed' and len(run.answer)<=cap
    assert run.evidence_report['research_result']['validation']['answer_status']=='UNKNOWN'


def test_final_protocol_rejects_goal_state_extension():
    from agentic_rag.output_adapter.research_lite import ResearchLiteProtocol
    assert ResearchLiteProtocol().validate({'answers':[],'goal_states':[]},None,None)=='LITE_FORMAT_INVALID'


@pytest.mark.parametrize('value,abstain,expected,reason',[
    ('COMPLETE',False,'COMPLETE','VALID'),('PARTIAL',False,'PARTIAL','VALID'),
    ('UNANSWERABLE',True,'UNANSWERABLE','VALID'),(None,False,'UNKNOWN','MISSING'),
    ('',False,'UNKNOWN','INVALID_VALUE'),('not-a-status-secret',False,'UNKNOWN','INVALID_VALUE'),
    ([],False,'UNKNOWN','INVALID_VALUE'),('COMPLETE',True,'UNKNOWN','STRUCTURAL_CONFLICT'),
    ('UNANSWERABLE',False,'UNKNOWN','STRUCTURAL_CONFLICT'),('COMPLETE','mixed','PARTIAL','STRUCTURAL_CONFLICT'),
])
def test_status_reason_is_bounded_and_non_sensitive(value,abstain,expected,reason):
    model,run=execute(value,abstain=abstain)
    assert run.status=='completed' and model.calls==2
    metadata=run.evidence_report['research_result']['validation']
    assert metadata['answer_status']==expected and metadata['answer_status_reason']==reason
    assert 'not-a-status-secret' not in json.dumps(metadata)
    assert not any(e.get('event')=='lite_repair_started' for e in run.trace)


@pytest.mark.parametrize('mode',['regular','close','blank','invalid'])
def test_every_final_path_requires_status_in_prompt_but_not_validator(mode):
    model,run=execute(None,mode=mode)
    assert run.status=='completed',(run.stop_reason,run.errors)
    system='\n'.join((m.content or '') for m in model.requests[-1].messages if m.role=='system')
    assert 'exactly one' in system and 'answer_status' in system
    assert all(x in system for x in ('COMPLETE','PARTIAL','UNANSWERABLE'))
    assert run.evidence_report['research_result']['validation']['answer_status_reason']=='MISSING'
    if mode in ('close','blank','invalid'): assert model.requests[-1].tool_choice=='none'


@pytest.mark.parametrize('status,abstain,prefix',[
    ('COMPLETE',False,False),('PARTIAL',False,True),(None,False,True),('UNANSWERABLE',True,False),
])
def test_chinese_final_status_prefix_consistent_in_presentation_and_fallback(status,abstain,prefix):
    from agentic_rag.user_answer import create_user_answer
    from tests.support.agent import mock_response
    class Presenter:
        def complete(self,request):
            data=json.loads(request.messages[-1].content)
            cids=[c['citation_id'] for c in data['citations']]
            return mock_response(content=json.dumps({'answer_text':'Presentation '+ ' '.join('['+c+']' for c in cids),'citation_ids':cids}))
        def close(self):pass
    _,result=execute(status,abstain=abstain)
    research=result.evidence_report['research_result']
    run={'status':'completed','run_id':result.run_id,'research_protocol':'semantic-lite-v1',
         'research_result':research,'answer_language':'zh','presentation_language':'zh','mode':'user',
         'token_usage':{'total_tokens':0},'usage_complete':True}
    presentation=create_user_answer(run,lambda:Presenter())
    assert presentation['presentation_status']=='success'
    assert presentation['answer_text'].count('Answer Status: ')==int(prefix)
    displayed=fallback(research, answer_language='zh')[0]
    assert displayed.count('Answer Status: ')==int(prefix)


def test_explicit_null_is_invalid_status_not_missing():
    model,run=execute(None,include_null=True)
    assert run.status=='completed' and model.calls==2
    validation=run.evidence_report['research_result']['validation']
    assert validation['answer_status']=='UNKNOWN' and validation['answer_status_reason']=='INVALID_VALUE'


@pytest.mark.parametrize('kind',['same','conflict','duplicate','complete_conflict'])
def test_presentation_status_lines_never_duplicate_or_override_backend(kind):
    from agentic_rag.user_answer import create_user_answer
    from tests.support.agent import mock_response
    from agentic_rag.lite_answer import status_notice
    status='COMPLETE' if kind=='complete_conflict' else None
    _,result=execute(status)
    run={'status':'completed','run_id':result.run_id,'research_protocol':'semantic-lite-v1',
         'research_result':result.evidence_report['research_result'],'answer_language':'zh',
         'presentation_language':'zh','mode':'user','token_usage':{'total_tokens':0},'usage_complete':True}
    correct=status_notice('UNKNOWN',answer_language='zh')
    class Presenter:
        def complete(self,request):
            data=json.loads(request.messages[-1].content)
            cids=[c['citation_id'] for c in data['citations']]
            status_line=correct if kind in ('same','duplicate') else 'Answer Status: incompatible'
            text='Answer '+' '.join('['+c+']' for c in cids)+'\n\n'+status_line
            if kind=='duplicate':text+='\n'+status_line
            return mock_response(content=json.dumps({'answer_text':text,'citation_ids':cids},ensure_ascii=False))
        def close(self):pass
    presentation=create_user_answer(run,lambda:Presenter())
    assert presentation['presentation_status']==('success' if kind=='same' else 'fallback')
    if kind!='same':assert presentation['reason']=='PRESENTATION_STATUS_CONFLICT'
    shown=presentation['answer_text'] or fallback(run['research_result'], answer_language='zh')[0]
    assert shown.count('Answer Status: ')==(0 if kind=='complete_conflict' else 1)
    assert 'incompatible' not in shown
