import json
import pytest
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.budget_package import BudgetPackage
from agentic_rag.agent.models import AgentSettings, EvidenceSettings, ToolResult, load_agent_settings
from agentic_rag.agent.runtime import DocumentAgent
from agentic_rag.llm.chat import ChatTokenUsage
from test_read_failure_diagnostics import observed_query
from test_m6_user_presentation import MemoryRepository


def result(start, end, *, more=True):
    return ToolResult(call_id='r',name='read_document',status='success',executed=True,
        validation_status='valid',payload_json=json.dumps({'data':dict(mode='lines',has_more=more,
        start_line=start,end_line=end,artifact_sha256='a')}))


def test_package_requires_verified_fresh_progress_and_is_capped():
    cfg=load_agent_settings()
    p=BudgetPackage(cfg,enabled=True)
    p.observe_search(dict(result_kind='candidate_documents',results=[dict(document_id='d')]), question='explain guide', query='guide')
    call=mock_call('read_document',dict(document_id='d',start_line=1),'r')
    p.observe(call,result(1,100),receipt_count=1,previous_receipt_count=0,trusted=False)
    assert p.decide(cfg,receipt_count=1,reserve_ok=True,healthy=True)==cfg
    p.observe(call,result(1,100),receipt_count=1,previous_receipt_count=0,trusted=True)
    assert p.decide(cfg,receipt_count=1,reserve_ok=False,healthy=True)==cfg
    p.observe(call,result(101,200),receipt_count=2,previous_receipt_count=1,trusted=True)
    cfg=p.decide(cfg,receipt_count=2,reserve_ok=True,healthy=True)
    assert (cfg.max_llm_rounds,cfg.max_llm_attempts,cfg.max_tool_calls)==(12,15,20)
    p.observe(call,result(101,200),receipt_count=2,previous_receipt_count=1,trusted=True)
    assert p.decide(cfg,receipt_count=2,reserve_ok=True,healthy=True)==cfg
    p.observe(call,result(201,300),receipt_count=3,previous_receipt_count=2,trusted=True)
    cfg=p.decide(cfg,receipt_count=3,reserve_ok=True,healthy=True)
    assert (cfg.max_llm_rounds,cfg.max_llm_attempts,cfg.max_tool_calls)==(14,18,24)
    p.observe(call,result(301,400),receipt_count=4,previous_receipt_count=3,trusted=True)
    assert p.decide(cfg,receipt_count=4,reserve_ok=True,healthy=True)==cfg
    assert p.events[-1]['reason']=='HARD_CAP'


def test_runtime_extends_after_validated_truncated_read(monkeypatch):
    monkeypatch.setattr(MemoryRepository,'text','# guide\n'+('background\n'*282))
    query=observed_query(); get=query.repository.get_markdown
    query.repository.get_markdown=lambda doc:get(doc).model_copy(update={'line_count':283})
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:
                response=mock_response(mock_call('search_documents',dict(query='guide'),'search'))
            elif self.calls<10:
                response=mock_response(mock_call('find_in_document',dict(document_id='generic-id',query='missing'+str(self.calls)),'f'+str(self.calls)))
            elif self.calls==10:
                response=mock_response(mock_call('read_document',dict(document_id='generic-id',mode='lines',start_line=1,stop_line=283,max_lines=3),'read'))
            else:
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                response=mock_response(content=json.dumps(dict(answers=[dict(text='The guide contains background.',evidence_ids=ids[-1:])])))
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=100,completion_tokens=100,total_tokens=200)})
    from agentic_rag.agent.models import load_agent_settings
    model=Model(); cfg=load_agent_settings()
    assert (cfg.max_llm_rounds,cfg.max_llm_attempts,cfg.max_tool_calls)==(10,12,16)
    assert (cfg.max_total_tokens,cfg.max_run_total_tokens,cfg.max_wall_time_seconds)==(30000,50000,600)
    # Exercise the same entry point used by the CLI and Web, with a fake provider.
    from agentic_rag.research import PublishedResearch
    captured=[]; original_run=DocumentAgent.run
    def capture(agent, question):
        assert (agent.settings.max_llm_rounds,agent.settings.max_llm_attempts,agent.settings.max_tool_calls)==(10,12,16)
        result=original_run(agent,question); captured.append(result); return result
    monkeypatch.setattr(DocumentAgent,'run',capture)
    answer=PublishedResearch(query,provider_factory=lambda:model).answer('Explain guide')
    assert len(captured)==1, answer
    r=captured[0]
    assert r.status=='completed', (r.stop_reason,r.retrieval_statistics)
    assert answer['status']=='completed', answer
    package=r.retrieval_statistics['budget_package']
    assert model.calls==11 and package['events'][0]['decision']=='accepted', [e for e in r.trace if e.get('event')=='budget_package']
    assert package['enabled'] is True
    assert package['initial']==dict(max_llm_rounds=10,max_llm_attempts=12,max_tool_calls=16,max_total_tokens=30000,max_run_total_tokens=50000)
    assert package['caps']==dict(max_llm_rounds=14,max_llm_attempts=18,max_tool_calls=24,max_total_tokens=42000,max_run_total_tokens=62000)
    assert package['allowance']==dict(max_llm_rounds=12,max_llm_attempts=15,max_tool_calls=20,max_total_tokens=36000,max_run_total_tokens=56000)


def test_unrelated_and_duplicate_reads_cannot_trigger_and_errors_refuse():
    cfg=load_agent_settings()
    p=BudgetPackage(cfg,enabled=True)
    call=mock_call('read_document',dict(document_id='d',start_line=1),'r')
    p.observe(call,result(1,100),receipt_count=1,previous_receipt_count=0,trusted=True)
    assert p.decide(cfg,receipt_count=1,reserve_ok=True,healthy=True)==cfg
    p.observe_search(dict(result_kind='candidate_documents',results=[dict(document_id='d')]), question='explain guide', query='guide')
    p.observe(call,result(1,100),receipt_count=1,previous_receipt_count=0,trusted=True)
    assert p.decide(cfg,receipt_count=1,reserve_ok=True,healthy=False)==cfg
    assert p.events[-1]['reason']=='PRIOR_ERROR_OR_UNKNOWN_USAGE'
    p.observe(call,result(1,100),receipt_count=1,previous_receipt_count=0,trusted=True)
    assert p.decide(cfg,receipt_count=1,reserve_ok=True,healthy=True)==cfg
    assert p.events[-1]['reason']=='NO_FRESH_TRUNCATED_READ'


def test_package_requires_both_finite_token_caps():
    for cfg in (AgentSettings(max_total_tokens=30000,max_wall_time_seconds=600),
                AgentSettings(max_total_tokens=30001,max_run_total_tokens=50000,max_wall_time_seconds=600),
                AgentSettings(max_total_tokens=30000,max_run_total_tokens=50001,max_wall_time_seconds=600)):
        assert not BudgetPackage(cfg,enabled=True).enabled


def test_example_profile_matches_package_initial_allowance():
    from agentic_rag.agent.models import load_agent_settings
    cfg=load_agent_settings('configs/agent.example.yaml')
    assert (cfg.max_llm_rounds,cfg.max_llm_attempts,cfg.max_tool_calls)==(10,12,16)
    assert cfg.max_total_tokens==30000 and cfg.max_run_total_tokens==50000
    assert BudgetPackage(cfg,enabled=True).enabled


def test_no_evidence_reserves_last_attempt_for_abstention():
    from agentic_rag.output_adapter.research_lite import ABSTENTIONS
    query=observed_query()
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if request.tool_choice=='none':
                response=mock_response(content=json.dumps({'answers':[{'text':ABSTENTIONS[0],'evidence_ids':[]}]}))
            else:
                response=mock_response(mock_call('find_in_document',dict(document_id='generic-id',query='absent'+str(self.calls)),'f'+str(self.calls)))
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=100,completion_tokens=100,total_tokens=200)})
    model=Model();cfg=load_agent_settings().model_copy(update={'evidence':EvidenceSettings(enabled=True)})
    run=DocumentAgent(model,published_dispatcher(query),cfg,research_protocol='semantic-lite-v1').run('Unknown fact?')
    assert run.stop_reason=='FINAL_ANSWER',run.stop_reason
    assert run.finalized_from=='PACKAGE_LIMIT' and model.calls==11
    assert run.retrieval_statistics['budget_package']['events'][-1]['reason']=='NO_FRESH_TRUNCATED_READ'


def test_candidate_requires_question_query_overlap():
    cfg=load_agent_settings()
    p=BudgetPackage(cfg,enabled=True)
    data=dict(result_kind='candidate_documents',results=[dict(document_id='d')])
    p.observe_search(data,question='exam scoring',query='unrelated')
    assert not p.candidates
    p.observe_search(data,question='考试评分与合格证书',query='证书')
    assert p.candidates=={'d'}


def test_no_package_closes_with_verified_compact_receipt():
    query=observed_query()
    class Model:
        calls=0
        def complete(self,request):
            self.calls+=1
            if self.calls==1:
                response=mock_response(mock_call('read_document',dict(document_id='generic-id',start_line=1,stop_line=3),'r'))
            elif request.tool_choice=='none':
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                assert ids and not request.tools
                response=mock_response(content=json.dumps({'answers':[{'text':'The guide includes examples.','evidence_ids':ids[:1]}]}))
            else:
                response=mock_response(mock_call('find_in_document',dict(document_id='generic-id',query='absent'+str(self.calls)),'f'+str(self.calls)))
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=100,completion_tokens=100,total_tokens=200)})
    model=Model();cfg=load_agent_settings().model_copy(update={'evidence':EvidenceSettings(enabled=True)})
    run=DocumentAgent(model,published_dispatcher(query),cfg,research_protocol='semantic-lite-v1').run('Explain guide')
    assert run.stop_reason=='FINAL_ANSWER',run.stop_reason
    assert run.finalized_from=='PACKAGE_LIMIT' and model.calls<=11
    assert any(e.get('event')=='budget_reserved_for_closing' and e.get('reason')=='PACKAGE_LIMIT' for e in run.trace)


def test_configured_token_allowances_are_cumulative_and_disabled_legacy():
    cfg = load_agent_settings()
    p = BudgetPackage(cfg, enabled=True)
    p.observe_search(dict(result_kind='candidate_documents', results=[dict(document_id='d')]), question='guide', query='guide')
    call = mock_call('read_document', dict(document_id='d', start_line=1), 'r')
    for n, expected in [(1, (36000, 56000)), (2, (42000, 62000))]:
        p.observe(call, result(n*100, n*100+99), receipt_count=n, previous_receipt_count=n-1, trusted=True)
        cfg = p.decide(cfg, receipt_count=n, reserve_ok=True, healthy=True)
        assert (cfg.max_total_tokens, cfg.max_run_total_tokens) == expected
        assert p.events[-1]['delta']['max_total_tokens'] == 6000
    p.observe(call, result(300, 399), receipt_count=3, previous_receipt_count=2, trusted=True)
    assert p.decide(cfg, receipt_count=3, reserve_ok=True, healthy=True) == cfg
    assert p.events[-1]['reason'] == 'HARD_CAP'
    assert not BudgetPackage(AgentSettings(), enabled=True).enabled


def test_invalid_package_configuration_is_rejected():
    import pytest
    cfg = load_agent_settings().model_dump()
    for change in ('missing', 'decrease', 'reserve', 'attempts'):
        data = __import__('copy').deepcopy(cfg)
        if change == 'missing': del data['budget_packages']['packages'][0]['max_total_tokens']
        elif change == 'decrease': data['budget_packages']['packages'][1]['max_total_tokens'] = 35000
        elif change == 'reserve': data['budget_packages']['answer_reserve_tokens'] = 25000
        else: data['budget_packages']['packages'][0]['max_llm_attempts'] = 11
        with pytest.raises(ValueError): AgentSettings.model_validate(data)


def test_edited_yaml_controls_package(tmp_path):
    import yaml
    from types import SimpleNamespace
    data = yaml.safe_load(open('configs/agent.example.yaml', encoding='utf-8'))
    data['agent']['budget_packages']['packages'][0]['max_total_tokens'] = 35000
    data['agent']['budget_packages']['packages'][0]['max_run_total_tokens'] = 55000
    (tmp_path / 'agent.yaml').write_text(yaml.safe_dump(data), encoding='utf-8')
    cfg = load_agent_settings('agent.yaml', settings=SimpleNamespace(project_root=tmp_path))
    package = BudgetPackage(cfg, enabled=True)
    assert package.levels[0]['max_total_tokens'] == 35000
    assert package.levels[0]['max_run_total_tokens'] == 55000
    assert cfg.presentation_max_output_tokens == 2048
    data['agent']['budget_packages']['enabled'] = False
    (tmp_path / 'agent.yaml').write_text(yaml.safe_dump(data), encoding='utf-8')
    cfg = load_agent_settings('agent.yaml', settings=SimpleNamespace(project_root=tmp_path))
    assert not BudgetPackage(cfg, enabled=True).enabled


@pytest.mark.parametrize('final_usage', [2600, 3000])
def test_token_pressure_real_runtime_continues_with_new_evidence(monkeypatch, final_usage):
    monkeypatch.setattr(MemoryRepository, 'text', '# guide\n' + 'background\n' * 282)
    query = observed_query()
    get = query.repository.get_markdown
    query.repository.get_markdown = lambda doc: get(doc).model_copy(update={'line_count': 283})
    class Model:
        def __init__(self): self.calls = 0
        def complete(self, request):
            self.calls += 1
            if self.calls == 1:
                response = mock_response(mock_call('search_documents', {'query':'guide'}, 'search'))
            elif self.calls < 8:
                response = mock_response(mock_call('find_in_document', {'document_id':'generic-id', 'query':'absent'+str(self.calls)}, 'find'+str(self.calls)))
            elif self.calls == 8:
                response = mock_response(mock_call('read_document', {'document_id':'generic-id', 'mode':'lines', 'start_line':1, 'stop_line':283, 'max_lines':3}, 'read'))
            elif self.calls == 9:
                response = mock_response(mock_call('read_document', {'document_id':'generic-id', 'mode':'lines', 'start_line':4, 'stop_line':283, 'max_lines':3}, 'extra'))
            else:
                ids = []
                for m in request.messages:
                    try: data = json.loads(m.content or '{}')
                    except (ValueError, TypeError): continue
                    if isinstance(data, dict): ids.extend(r['evidence_id'] for r in data.get('evidence_receipts', []))
                response = mock_response(content=json.dumps({'answers':[{'text':'The guide contains background.', 'evidence_ids':ids[-1:]}]}))
            used = 3300 if self.calls <= 8 else (1000 if self.calls == 9 else final_usage)
            assert request.max_output_tokens >= 500
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=used-500, completion_tokens=500, total_tokens=used)})
    model = Model()
    cfg = load_agent_settings().model_copy(update={'evidence': EvidenceSettings(enabled=True)})
    run = DocumentAgent(model, published_dispatcher(query), cfg, research_protocol='semantic-lite-v1').run('Explain guide')
    assert run.status == 'completed', (run.stop_reason, run.known_total_tokens, model.calls, run.trace[-8:])
    package = run.retrieval_statistics['budget_package']
    assert package['events'][0]['decision'] == 'accepted', package
    assert package['events'][0]['allowance']['max_total_tokens'] == 36000
    assert package['events'][0]['allowance']['max_run_total_tokens'] == 56000
    assert package['events'][0]['known_total_tokens'] == 26400
    assert model.calls == 10
    assert run.known_total_tokens == 27400 + final_usage
    assert package['events'][0]['research_budget'] == 36000
    assert package['events'][0]['run_budget'] == 56000
    assert package['events'][0]['research_reserve'] > 0
    assert package['events'][0]['closing_reserve'] > 0


def test_configured_read_limits_preserve_native_dispatch_and_evidence():
    from agentic_rag.agent.evidence_ledger import EvidenceLedger
    from agentic_rag.agent.safety import SafeData
    query = observed_query()
    limits = load_agent_settings().document_limits.model_copy(update={'max_lines_per_call': 2})
    dispatcher = published_dispatcher(query, document_limits=limits)
    assert query.read_tool.limits.max_lines_per_call == 100
    assert dispatcher.document_limits('read_document').max_lines_per_call == 2
    call = mock_call('read_document', {'document_id':'generic-id','start_line':1,'stop_line':3}, 'r')
    read = dispatcher.dispatch(call)
    assert read.status == 'success'
    assert json.loads(read.payload_json)['data']['has_more'] is True
    ledger = EvidenceLedger(dispatcher._tools, EvidenceSettings(), run_id='synthetic',
        safe=SafeData(), record=lambda e: None, delivery_validator=dispatcher.validate_delivery)
    ledger.decorate(call, read, max_payload_chars=12000)
    assert ledger.items


def test_final_cap_rejects_extension_in_real_runtime(monkeypatch):
    monkeypatch.setattr(MemoryRepository, 'text', '# guide\n' + 'background\n' * 282)
    query = observed_query()
    get = query.repository.get_markdown
    query.repository.get_markdown = lambda doc: get(doc).model_copy(update={'line_count': 283})
    class Model:
        def __init__(self): self.calls = 0
        def complete(self, request):
            self.calls += 1
            if self.calls == 1:
                response = mock_response(mock_call('search_documents', {'query':'guide'}, 's'))
            elif self.calls < 8:
                response = mock_response(mock_call('find_in_document', {'document_id':'generic-id','query':'absent'+str(self.calls)}, 'f'+str(self.calls)))
            elif self.calls <= 9:
                response = mock_response(mock_call('read_document', {'document_id':'generic-id','mode':'lines','start_line':1 if self.calls == 8 else 4,'stop_line':283,'max_lines':3}, 'r'+str(self.calls)))
            elif request.tool_choice != 'none':
                response = mock_response(mock_call('find_in_document', {'document_id':'generic-id','query':'absent'+str(self.calls)}, 'f'+str(self.calls)))
            else:
                ids = []
                for message in request.messages:
                    try: data = json.loads(message.content or '{}')
                    except (ValueError, TypeError): continue
                    if isinstance(data, dict): ids.extend(r['evidence_id'] for r in data.get('evidence_receipts', []))
                response = mock_response(content=json.dumps({'answers':[{'text':'The guide contains background.','evidence_ids':ids[-1:]}]}))
            used = 3300 if self.calls <= 8 else (1000 if self.calls == 9 else (200 if request.tool_choice == 'none' else 1500))
            completion = 100 if request.tool_choice == 'none' else 500
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=used-completion,completion_tokens=completion,total_tokens=used)})
    model = Model()
    cfg = load_agent_settings().model_copy(update={'evidence':EvidenceSettings(enabled=True)})
    run = DocumentAgent(model,published_dispatcher(query),cfg,research_protocol='semantic-lite-v1').run('Explain guide')
    package = run.retrieval_statistics['budget_package']
    assert [e['decision'] for e in package['events'][:2]] == ['accepted','accepted'], (run.stop_reason, package)
    assert package['events'][-1]['reason'] == 'HARD_CAP', (run.stop_reason, package)
    assert package['allowance']['max_total_tokens'] == 42000
    assert package['allowance']['max_run_total_tokens'] == 62000
    assert package['events'][-1]['research_budget'] == 42000
    assert package['events'][-1]['run_budget'] == 62000
    assert run.known_total_tokens <= 42000
    assert run.stop_reason == 'FINAL_ANSWER', (run.stop_reason, package)


def test_token_pressure_without_trusted_candidate_does_not_extend(monkeypatch):
    monkeypatch.setattr(MemoryRepository, 'text', '# guide\n' + 'background\n' * 282)
    query = observed_query()
    get = query.repository.get_markdown
    query.repository.get_markdown = lambda doc: get(doc).model_copy(update={'line_count':283})
    class Model:
        def __init__(self): self.calls = 0
        def complete(self, request):
            self.calls += 1
            if request.tool_choice == 'none':
                ids = []
                for m in request.messages:
                    try: data = json.loads(m.content or '{}')
                    except (ValueError, TypeError): continue
                    if isinstance(data, dict): ids.extend(r['evidence_id'] for r in data.get('evidence_receipts', []))
                response = mock_response(content=json.dumps({'answers':[{'text':'The guide contains background.','evidence_ids':ids[-1:]}]}))
                used, completion = 200, 100
            elif self.calls == 1:
                response = mock_response(mock_call('search_documents', {'query':'unrelated'}, 's'))
                used, completion = 3300, 500
            elif self.calls < 8:
                response = mock_response(mock_call('find_in_document', {'document_id':'generic-id','query':'absent'+str(self.calls)}, 'f'+str(self.calls)))
                used, completion = 3300, 500
            else:
                response = mock_response(mock_call('read_document', {'document_id':'generic-id','start_line':1,'stop_line':283,'max_lines':3}, 'r'))
                used, completion = 3300, 500
            return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=used-completion,completion_tokens=completion,total_tokens=used)})
    cfg = load_agent_settings().model_copy(update={'evidence':EvidenceSettings(enabled=True)})
    run = DocumentAgent(Model(),published_dispatcher(query),cfg,research_protocol='semantic-lite-v1').run('Explain guide')
    package = run.retrieval_statistics['budget_package']
    assert package['events'][0]['reason'] == 'NO_FRESH_TRUNCATED_READ', (run.stop_reason, package)
    assert package['events'][0]['decision'] == 'rejected'
    assert package['events'][0]['research_budget'] == 30000
    assert package['events'][0]['run_budget'] == 50000
    assert package['allowance'] == package['initial']
    assert run.known_total_tokens <= 30000
    assert run.stop_reason == 'TOKEN_LIMIT' and run.status == 'budget_exhausted'
