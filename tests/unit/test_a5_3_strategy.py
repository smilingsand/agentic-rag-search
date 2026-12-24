"""A5.3 offline strategy contracts; scripted queries are not model-quality tests."""
import json
import socket

import pytest

from agentic_rag.agent import AgentSettings, DocumentAgent, ToolDispatcher
from tests.support.agent import mock_call, mock_response
from agentic_rag.llm.providers import MockProvider
from test_a5_agent import tools, call, DOC
from test_document_repository import repo_ws, ID
from agentic_rag.repository import LocalFileDocumentRepository, RepositoryError
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.agent.safety import SafeData


@pytest.fixture(autouse=True)
def offline(monkeypatch,offline_http):
    def blocked(*a,**k): raise AssertionError('A5.3 tests must remain offline')
    monkeypatch.setattr(socket.socket,'connect',blocked)
    monkeypatch.setattr(socket.socket,'connect_ex',blocked)
    monkeypatch.setattr(socket,'create_connection',blocked)


def settings(**flags):
    return AgentSettings(retrieval_strategy=dict(enabled=True,**flags))


def test_only_an_exact_repeat_is_a_duplicate_and_reuse_needs_a_pinned_scope():
    d,t=tools(data={'results':[], 'total':0})
    p=MockProvider([mock_response(call(args={'query':'  first   phrase  '},id='a')),
        mock_response(call(args={'query':'first phrase'},id='b')),
        mock_response(call(args={'query':'first phrase'},id='c')),
        mock_response(call(args={'query':'different terminology'},id='d')),
        mock_response(content='Insufficient information.')])
    r=DocumentAgent(p,d,settings()).run('Private original question')
    # This tool has no published scope to revalidate, so even the exact repeat runs again.
    # Reuse inside a pinned scope is covered by test_search_reuse_regression.py.
    assert [q.query for q in t.calls]==['  first   phrase  ','first phrase','first phrase','different terminology']
    assert [m.tool_call_id for m in p.requests[-1].messages if m.role=='tool']==['a','b','c','d']
    assert r.retrieval_statistics['duplicate_queries']==1
    assert 'Private original question' not in r.model_dump_json()


def test_compact_presentation_preserves_candidates_and_identity():
    from copy import deepcopy
    data=dict(query='q',top_k=1,total=1,score_type='BM25',retrieval_method='fixture',
        effective_mode='fixture',enabled_fields=['body'],result_kind='candidate_documents',
        results=[dict(document_id=DOC,rank=1,score=2.5,score_type='BM25',retrieval_method='fixture',
            classification_preview=None,document_reference=dict(document_id=DOC,source_sha256='a'*64,title='Title',source_path='registered.pdf'))])
    template=deepcopy(data['results'][0])
    for rank in (2,3):
        hit=deepcopy(template);hit['document_id']='doc_'+str(rank)*20
        hit['document_reference']['document_id']=hit['document_id'];hit['rank']=rank
        data['results'].append(hit)
    data.update(top_k=3,total=3)
    d,t=tools(data=data)
    p=MockProvider([mock_response(call()),mock_response(content='Need actual body.')])
    r=DocumentAgent(p,d,settings()).run('Question')
    payload=json.loads(p.requests[-1].messages[-1].content)
    assert payload['data']['results'][0]['document_reference']==data['results'][0]['document_reference']
    assert payload['data']['results'][0]['rank']==1 and payload['data']['results'][0]['score']==2.5
    assert 'score_type' not in payload['data']['results'][0] and 'score_type' in data['results'][0]
    assert r.retrieval_statistics['presentation_chars_saved']>0


def test_disabled_strategy_is_legacy():
    d,t=tools()
    p=MockProvider([mock_response(call(id='a')),mock_response(call(id='b')),mock_response(content='Final')])
    r=DocumentAgent(p,d,AgentSettings(retrieval_strategy={'enabled':False})).run('Question')
    assert len(t.calls)==2 and not r.retrieval_statistics


def document_dispatcher(repo):
    from test_a5_agent import Tool
    read,find=ReadDocumentTool(repo),FindInDocumentTool(repo)
    return ToolDispatcher(dict(read_document=read,find_in_document=find,
        search_documents=Tool(),follow_document_links=Tool())),read,find


def session(dispatcher,**flags):
    from agentic_rag.agent.retrieval_session import RetrievalSession
    return RetrievalSession(dispatcher,settings(**flags).retrieval_strategy,
        question='Private Question',record=lambda e:None,safe=SafeData())


@pytest.mark.parametrize('name,arguments', [
    ('read_document',dict(mode='lines',start_line=1,stop_line=1)),
    ('read_document',dict(mode='overview')),
    ('find_in_document',dict(query='Hello',context_lines=0)),
])
def test_reuse_keeps_new_call_id_and_exact_original_data(repo_ws,monkeypatch,name,arguments):
    repo=LocalFileDocumentRepository(repo_ws.settings);d,read,find=document_dispatcher(repo)
    from unittest.mock import Mock
    target=read if name=='read_document' else find
    spy=Mock(wraps=target.execute);monkeypatch.setattr(target,'execute',spy)
    s=session(d);args=dict(document_id=ID,**arguments)
    first=s.dispatch(mock_call(name,args,'first'));second=s.dispatch(mock_call(name,args,'second'))
    assert first.status==second.status=='success' and spy.call_count==1
    assert first.executed and not second.executed and second.reused and second.call_id=='second'
    assert json.loads(first.payload_json)['data']==json.loads(second.payload_json)['data']
    assert json.loads(second.payload_json)['reuse']['previous_call_id']=='first'
    assert s.statistics()['cache_validation_probes']==1


@pytest.mark.parametrize('asset', ['md','source'])
def test_cache_does_not_hide_source_or_markdown_corruption(repo_ws,asset):
    repo=LocalFileDocumentRepository(repo_ws.settings);d,_,_=document_dispatcher(repo);s=session(d)
    c=lambda id:mock_call('read_document',dict(document_id=ID,start_line=1,stop_line=1),id)
    assert s.dispatch(c('a')).status=='success'
    getattr(repo_ws,asset).write_bytes(b'CORRUPTED_TEMP_FIXTURE')
    second=s.dispatch(c('b'))
    assert second.status!='success' and not second.reused
    assert second.error_code=='DOCUMENT_INTEGRITY_FAILED'
    assert s.statistics()['cache_invalidations']==1
    assert 'CORRUPTED_TEMP_FIXTURE' not in second.payload_json


def test_cache_rechecks_current_access(repo_ws,monkeypatch):
    repo=LocalFileDocumentRepository(repo_ws.settings);d,_,_=document_dispatcher(repo);s=session(d)
    args=dict(document_id=ID,start_line=1,stop_line=1)
    assert s.dispatch(mock_call('read_document',args,'a')).status=='success'
    def denied(*a,**k):raise RepositoryError('DOCUMENT_READ_ERROR')
    monkeypatch.setattr(repo,'get_markdown',denied)
    r=s.dispatch(mock_call('read_document',args,'b'))
    assert r.status!='success' and not r.reused and r.error_code=='DOCUMENT_READ_FAILED'


def test_cache_is_not_shared_between_runs(repo_ws,monkeypatch):
    from unittest.mock import Mock
    repo=LocalFileDocumentRepository(repo_ws.settings);d,read,_=document_dispatcher(repo)
    spy=Mock(wraps=read.execute);monkeypatch.setattr(read,'execute',spy)
    class Provider:
        def __init__(self):self.step=0
        def complete(self,request):
            self.step+=1
            return mock_response(mock_call('read_document',dict(document_id=ID,start_line=1,stop_line=1),'read')) if self.step%2 else mock_response(content='Final')
    agent=DocumentAgent(Provider(),d,settings())
    first,second=agent.run('Q'),agent.run('Q')
    assert first.executed_tool_calls==second.executed_tool_calls==1 and spy.call_count==2
    assert first.retrieval_statistics['reused_tool_results']==second.retrieval_statistics['reused_tool_results']==0


def test_cache_rechecks_repository_read_size_policy(repo_ws):
    repo=LocalFileDocumentRepository(repo_ws.settings);d,_,_=document_dispatcher(repo);s=session(d)
    args=dict(document_id=ID,start_line=1,stop_line=1)
    assert s.dispatch(mock_call('read_document',args,'a')).status=='success'
    repo.max_markdown_bytes=1
    r=s.dispatch(mock_call('read_document',args,'b'))
    assert not r.reused and r.status!='success' and r.error_code=='DOCUMENT_TOO_LARGE'


def test_no_failure_is_cached(repo_ws):
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings));s=session(d)
    bad=mock_call('read_document',dict(document_id=ID,start_line=999),'a')
    one,two=s.dispatch(bad),s.dispatch(bad.model_copy(update={'id':'b'}))
    assert one.status==two.status=='error' and one.executed and two.executed
    assert s.statistics()['cached_results']==0


@pytest.mark.parametrize('flags,expected', [
    ({'per_run_tool_result_reuse':False},'rejected'),
    ({'per_run_tool_result_reuse':False,'repeated_read_detection':False},'success'),
    ({'max_cached_results':0},'success'),({'max_cached_result_chars':0},'success')])
def test_read_feature_switches_and_cache_bounds(repo_ws,flags,expected):
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings));s=session(d,**flags)
    args=dict(document_id=ID,start_line=1,stop_line=1)
    s.dispatch(mock_call('read_document',args,'a'))
    second=s.dispatch(mock_call('read_document',args,'b'))
    assert second.status==expected and not second.reused
    if expected=='success':assert second.executed


def test_cache_memory_bound_and_eviction(repo_ws):
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings));s=session(d,max_cached_results=1)
    for i in [1,2,1]:
        r=s.dispatch(mock_call('read_document',dict(document_id=ID,start_line=i,stop_line=i),'c'+str(i)))
        assert r.executed
    assert s.statistics()['cached_results']==1 and s.statistics()['cache_chars']<=120000


def test_changed_valid_version_reexecutes_instead_of_returning_old_body(repo_ws):
    import hashlib
    from agentic_rag.repository.models import MarkdownContent
    original=LocalFileDocumentRepository(repo_ws.settings)
    class VersionedRepository:
        def __init__(self): self.version='original'
        def get_document(self,id):return original.get_document(id)
        def get_markdown(self,id):
            content=original.get_markdown(id)
            if self.version=='original':return content
            text='NEW VERIFIED VERSION\n'
            return MarkdownContent(document_reference=content.document_reference,text=text,line_count=1,
                artifact_sha256=hashlib.sha256(text.encode()).hexdigest(),markdown_integrity='verified')
        def create_evidence(self,position):
            # This scenario uses Find, not a fake evidence factory.
            raise AssertionError('Not used')
    repo=VersionedRepository();d,_,_=document_dispatcher(repo);s=session(d)
    args=dict(document_id=ID,query='VERSION',context_lines=0)
    first=s.dispatch(mock_call('find_in_document',args,'a'));repo.version='changed'
    second=s.dispatch(mock_call('find_in_document',args,'b'))
    assert first.executed and second.executed and not second.reused
    assert json.loads(second.payload_json)['data']['matches']
    assert s.statistics()['cache_invalidations']==1


def test_same_request_new_policy_and_repository_do_not_reuse(repo_ws):
    from agentic_rag.tools.document_models import DocumentToolLimits
    repo=LocalFileDocumentRepository(repo_ws.settings);d,read,_=document_dispatcher(repo);s=session(d)
    args=dict(document_id=ID,start_line=1,stop_line=1)
    s.dispatch(mock_call('read_document',args,'a'))
    read.limits=DocumentToolLimits(max_lines_per_call=1)
    assert s.dispatch(mock_call('read_document',args,'b')).executed
    read.repository=LocalFileDocumentRepository(repo_ws.settings)
    assert s.dispatch(mock_call('read_document',args,'c')).executed


def test_read_overlap_is_recorded_without_merging(repo_ws):
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings));s=session(d)
    for i,(start,stop) in enumerate([(1,2),(2,3)]):
        r=s.dispatch(mock_call('read_document',dict(document_id=ID,start_line=start,stop_line=stop),str(i)))
        assert r.executed and json.loads(r.payload_json)['data']['start_line']==start
    assert s.statistics()['read_ranges'][-1]['maximum_prior_range_overlap_ratio']==0.5


def test_different_literal_find_and_search_case_are_not_merged():
    d,t=tools(data={'results':[],'matches':[]})
    s=session(d)
    for i,q in enumerate(['phrase','PHRASE','other phrase']):
        assert s.dispatch(call(args={'query':q},id=str(i))).executed
    assert len(t.calls)==3


def test_trace_privacy_and_explicit_query_logging(tmp_path):
    secret='FAKE_PRIVATE_KEY'
    question='PRIVATE_ORIGINAL_QUESTION'
    for enabled in [False,True]:
        d,_=tools(data={'results':[]})
        p=MockProvider([mock_response(call(args={'query':'CUSTOMER_QUERY '+secret})),mock_response(content='Unknown')])
        r=DocumentAgent(p,d,settings(record_search_queries=enabled),secrets=[secret],trace_dir=tmp_path).run(question)
        text=__import__('pathlib').Path(r.trace_path).read_text(encoding='utf-8')
        assert secret not in text and question not in text
        assert ('CUSTOMER_QUERY' in text)==enabled
        event=next(e for e in r.trace if e['event']=='query_navigation')
        assert event['constraints_preserved']=='NOT_SEMANTICALLY_VERIFIED'


def test_guidance_and_detection_independently_disabled():
    from agentic_rag.agent.prompts import SYSTEM_PROMPT
    d,t=tools(data={'results':[]})
    p=MockProvider([mock_response(call(id='a')),mock_response(call(id='b')),mock_response(content='Final')])
    r=DocumentAgent(p,d,settings(query_guidance_enabled=False,repeated_query_detection=False)).run('Q')
    assert p.requests[0].messages[0].content==SYSTEM_PROMPT and len(t.calls)==2
    assert r.retrieval_statistics['duplicate_queries']==1


def test_compact_flag_off_preserves_payload():
    d,t=tools(data={'results':[],'score_type':'BM25'})
    p=MockProvider([mock_response(call()),mock_response(content='Final')])
    r=DocumentAgent(p,d,settings(compact_search_presentation=False)).run('Q')
    assert json.loads(p.requests[-1].messages[-1].content)==dict(ok=True,data=t.data)
    assert r.retrieval_statistics['presentation_chars_saved']==0


def test_strategy_keeps_budget_rejection_id_roundtrip_and_one_finalization():
    d,t=tools(data={'results':[]})
    p=MockProvider([mock_response(call(id='a'),call(id='b')),mock_response(content='No source information.')])
    limits=settings().model_copy(update=dict(max_tool_calls=1,max_llm_attempts=2,allow_finalization=True))
    r=DocumentAgent(p,d,limits).run('Missing information')
    assert r.finalization_requests==1 and p.requests[-1].tool_choice=='none' and not t.calls
    assert [m.tool_call_id for m in p.requests[-1].messages if m.role=='tool']==['a','b']
    assert r.llm_attempts==2 and r.token_usage.total_tokens==30 and not r.answer_verified
    assert r.retrieval_statistics['total_tool_result_chars']==sum(len(m.content) for m in p.requests[-1].messages if m.role=='tool')


def test_unauthorized_tools_stay_refused_and_ambiguity_allowed():
    d,t=tools()
    p=MockProvider([mock_response(call('open_url',{'url':'https://outside.invalid'},'bad')),
                    mock_response(content='The supplied documents do not establish this.')])
    r=DocumentAgent(p,d,settings()).run('Missing information')
    assert r.errors[0]['code']=='UNKNOWN_TOOL' and not t.calls and not r.answer_verified


def test_invalid_arguments_cannot_use_cache_or_duplicate_shortcut(repo_ws):
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings));s=session(d)
    valid=dict(document_id=ID,start_line=1,stop_line=1)
    s.dispatch(mock_call('read_document',valid,'a'))
    for args in [dict(valid,path='../secret'),dict(valid,start_line=True),dict(valid,mode='section')]:
        r=s.dispatch(mock_call('read_document',args,'bad'))
        assert not r.reused and not r.executed and r.error_code=='TOOL_REQUEST_INVALID'


@pytest.mark.parametrize('values', [{'enabled':'yes'},{'max_cached_results':True},{'max_cached_result_chars':-1},{'unknown':True}])
def test_strategy_config_is_strict(values):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):AgentSettings(retrieval_strategy=values)


def test_prompt_contains_no_benchmark_or_business_mapping():
    from agentic_rag.agent.strategy_prompts import STRATEGY_PROMPT
    assert not any(term in STRATEGY_PROMPT for term in ['A33Q08','Tangerine','NBN','Mobile','doc_','$12.50','Data Add-on'])


def test_full_canonical_parameters_do_not_use_secret_redaction_as_identity(repo_ws):
    from agentic_rag.agent.retrieval_session import RetrievalSession
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings))
    s=RetrievalSession(d,settings().retrieval_strategy,question='Q',record=lambda e:None,safe=SafeData(['FAKE_KEY']))
    first=s.dispatch(mock_call('find_in_document',dict(document_id=ID,query='FAKE_KEY'),'a'))
    second=s.dispatch(mock_call('find_in_document',dict(document_id=ID,query='[REDACTED]'),'b'))
    assert first.executed and second.executed and not second.reused


def test_reuse_flag_is_independent_of_duplicate_refusals(repo_ws):
    d,_,_=document_dispatcher(LocalFileDocumentRepository(repo_ws.settings));s=session(d,repeated_read_detection=False)
    args=dict(document_id=ID,start_line=1,stop_line=1)
    s.dispatch(mock_call('read_document',args,'a'))
    assert s.dispatch(mock_call('read_document',args,'b')).reused
