"""Q4: synthetic four-document published flow; no network or persistent storage."""
import json
from contextlib import contextmanager
from hashlib import sha256
from types import SimpleNamespace as NS

import httpx
import pytest

from tests.support.agent import mock_call, mock_response
from agentic_rag.agent.token_budget import _validate_links, prompt_envelope, prompt_anchor_for
from agentic_rag.llm.chat import ChatTokenUsage
from agentic_rag.query import QueryApplication
from agentic_rag.query_debug import QueryDebug
from agentic_rag.repository.models import DocumentReference, DocumentRecord, MarkdownContent, EvidenceReference, _EVIDENCE_TOKEN
from agentic_rag.retrieval.providers import SearchLimits, RetrievalHit, RetrievalResult
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.research import PublishedResearch
from test_m6_user_presentation import Presenter
from test_read_failure_diagnostics import MemoryTrace


@pytest.fixture(autouse=True)
def pinned_budget(monkeypatch):
    """Exercise the continuation rules alone, whatever configs/agent.yaml enables.

    Budget packages can close research earlier; test_budget_package.py covers them.
    """
    from agentic_rag.agent import models
    settings=models.load_agent_settings().model_copy(update=dict(
        budget_packages=models.BudgetPackagesSettings(),max_total_tokens=30000,max_run_total_tokens=50000,
        max_output_tokens=2048,max_llm_rounds=10,max_llm_attempts=12,max_tool_calls=16))
    monkeypatch.setattr(models,'load_agent_settings',lambda *a,**k:settings)


class FourDocuments:
    def __init__(self):
        self.active=True
        self._scope=NS(kb_id='c',publication_id='p1',generation_id='g1',session_id='synthetic-session',manifest_sha256='a'*64)
        self.texts={};self.refs={}
        for i in range(2,6):
            doc=f'doc-{i}'
            body=''.join(f'Day{i} risk line {n:02d}: '+('synthetic production risk detail '*4)+'\n' for n in range(1,51))
            digest=sha256(body.encode()).hexdigest()
            self.texts[doc]=body
            self.refs[doc]=DocumentReference.model_validate(dict(document_id=doc,title=f'Day{i} Agent briefing',source_type='md',
                source_path=f'{doc}.md',markdown_path=f'assets/{doc}.md',source_sha256=digest,
                published=dict(**vars(self._scope),unit=dict(version=dict(kb_id='c',document_id=doc,version_id=f'v{i}'),
                    unit_id=f'u{i}',content_revision_id='r1',content_asset=dict(kb_id='c',asset_id=f'a{i}',sha256=digest,storage_ref=f'asset-{i}')))))
    def validate_access(self):
        assert self.active
    @contextmanager
    def query_operation(self):
        self.validate_access();yield;self.validate_access()
    def get_document(self,doc):
        self.validate_access()
        return DocumentRecord(document_reference=self.refs[doc],artifact_availability={},classification_status='missing')
    def get_markdown(self,doc):
        ref=self.get_document(doc).document_reference;text=self.texts[doc]
        return MarkdownContent(document_reference=ref,text=text,line_count=len(text.splitlines()),artifact_sha256=ref.source_sha256,markdown_integrity='verified')
    def create_evidence(self,position):
        content=self.get_markdown(position.document_id)
        assert 1<=position.start_line<=position.end_line<=content.line_count
        return EvidenceReference.model_validate(dict(document_reference=content.document_reference,position=position,
            artifact_sha256=content.artifact_sha256,excerpt='\n'.join(content.text.splitlines()[position.start_line-1:position.end_line])),
            context={'verified_evidence':_EVIDENCE_TOKEN})


class FixtureDebug(QueryDebug):
    def bind_run(self):
        self._trace=MemoryTrace()


class Query(QueryApplication):
    def __init__(self):
        self.repository=FourDocuments();self.debug=FixtureDebug(False)
        repo=self.repository
        class Search:
            limits=SearchLimits(default_top_k=5)
            supported_strategies=frozenset({'bm25'})
            def search(self,query,top_k=None,*,strategy=None):
                hits=[RetrievalHit(document_id=doc,rank=i,score=1.0,document_reference=ref) for i,(doc,ref) in enumerate(repo.refs.items(),1)]
                return RetrievalResult(query=query,top_k=top_k or 5,total=4,retrieval_method='bm25',score_type='bm25',effective_mode='basic',enabled_fields=[],hits=hits)
        self.search_tool=SearchDocumentsTool(Search(),repo)
        self.read_tool=ReadDocumentTool(repo);self.find_tool=FindInDocumentTool(repo)
    def status(self):return NS(kb_id='c',state='active',expires_at=9999999999999999)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def deny(*a,**k):raise AssertionError('No live service')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',deny)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',deny)
    # Explicit fixture substitution: all scope checks still execute against this
    # in-memory repository; production concrete-type guards remain unchanged.
    monkeypatch.setattr('agentic_rag.repository.published.PublishedDocumentRepository',FourDocuments)


class Q4Model:
    def __init__(self, repo, *, low_budget=False, historical=False, duplicate_batch=False):
        self.requests=[];self.low_budget=low_budget;self.historical=historical;self.duplicate_batch=duplicate_batch;self.ids={};self.repo=repo;self.used=0;self.anchor=None
    def close(self):pass
    def complete(self,request):
        _validate_links(request.messages)
        self.requests.append(request);step=len(self.requests)
        reserve=prompt_envelope(request,self.anchor,allow_rewrite=True,allow_close=request.tool_choice=='none')
        assert self.used+reserve+request.max_output_tokens<=30000
        if step==1:
            calls=[mock_call('search_documents',dict(query='Day2 Day3 Day4 Day5',top_k=4),'search')]
            if self.duplicate_batch: calls.append(mock_call('search_documents',dict(query='Day2 Day3 Day4 Day5',top_k=4),'search-duplicate'))
            response=mock_response(*calls)
            tokens=2000
        elif step==2:
            response=mock_response(*[mock_call('read_document',dict(document_id=f'doc-{i}',start_line=1,stop_line=50),f'read-{i}') for i in (2,5)])
            tokens=12000 if self.low_budget else 8984 if self.historical else 4520
        else:
            for m in request.messages:
                if m.role!='tool':continue
                p=json.loads(m.content)
                for receipt in p.get('evidence_receipts',[]):
                    if m.tool_call_id.startswith('read-'):self.ids[m.tool_call_id[-1]]=receipt['evidence_id']
            if step==3 and not self.low_budget:
                assert request.tools and request.tool_choice is None
                # This is the compact rebuilt request, with original call/result
                # pairs and literal prefixes of the registered source text.
                assert self.used==(10984 if self.historical else 6520)
                assert self.used+prompt_envelope(request)+request.max_output_tokens<=30000
                snapshots=[json.loads(m.content) for m in request.messages if m.role=='tool']
                assert len(snapshots)==2
                for payload in snapshots:
                    assert payload['evidence_receipts'] and payload['verified_excerpts']
                    for row in payload['verified_excerpts']:
                        assert row['text_is_prefix_of_registered_excerpt'] is True
                        assert any(text.startswith(row['text']) for text in self.repo.texts.values())
                status=' '.join(m.content or '' for m in request.messages if m.role=='system')
                assert 'doc-3' in status and 'doc-4' in status and 'discovered_unread' in status
                response=mock_response(*[mock_call('read_document',dict(document_id=f'doc-{i}',start_line=1,stop_line=1),f'read-{i}') for i in (3,4)])
            else:
                assert (bool(self.ids) if self.low_budget else len(self.ids)==4),self.ids
                response=mock_response(content=json.dumps({'answers':[{'text':f'Day{i} has a production risk.','evidence_ids':[eid]} for i,eid in sorted(self.ids.items())]}))
            tokens=1200
        self.anchor=prompt_anchor_for(request,tokens-100);self.used+=tokens
        return response.model_copy(update={'usage':ChatTokenUsage(prompt_tokens=tokens-100,completion_tokens=100,total_tokens=tokens)})


@pytest.mark.parametrize('low_budget',[False,True])
def test_q4_actual_runtime_ledger_and_presentation(low_budget):
    q=Query();model=Q4Model(q.repository,low_budget=low_budget);presenter=Presenter();calls=[]
    def factory():
        calls.append(1);return model if len(calls)==1 else presenter
    result=PublishedResearch(q,provider_factory=factory).answer('For Day2-Day5 Agent briefings give one production risk each with citations',answer_mode='user')
    assert result['status']=='completed',result
    assert result['presentation_status']=='success' and len(presenter.requests)==1
    assert result['tool_calls']==(3 if low_budget else 5)
    assert (1<=len(result['sources'])<=2 if low_budget else len(result['sources'])==4)
    assert len({s['evidence_id'] for s in result['sources']})==len(result['sources'])
    assert {s['evidence_id'] for s in result['sources']}==set(model.ids.values())
    states=[row['state'] for row in result['source_coverage']]
    assert states==(['verified_source_receipt','discovered_unread','discovered_unread','verified_source_receipt'] if low_budget else ['verified_source_receipt']*4)
    assert result['coverage_verified'] is False
    assert result['usage']['research']['token_usage']['total_tokens']<=30000
    assert result['usage']['total']['token_usage']['total_tokens']<=50000


    stages=[e.get('guidance_stage') for e in q.debug._trace.events if e.get('phase') in ('evidence_guidance','guidance_delivery')]
    assert 'created' in stages and 'sent' in stages
    if not low_budget:
        final_status=next(m.content for m in model.requests[-1].messages
            if m.role=='system' and (m.content or '').startswith('Structural source receipt status'))
        rows,_=json.JSONDecoder().raw_decode(final_status.split(': ',1)[1])
        assert all(row['state']=='verified_source_receipt' for row in rows)


def test_unsourced_gap_item_remains_invalid():
    from agentic_rag.agent.evidence_models import EvidenceError
    from agentic_rag.agent.lite_runtime import ResearchLiteState
    from test_budget_close import registered
    _, _, ledger, request=registered()
    ledger.note_provider_request(request.messages)
    eid=next(iter(ledger.items))
    state=ResearchLiteState('Day2-Day5',ledger,ledger.settings,record=lambda event:None,max_answer_chars=10000)
    content=json.dumps({'answers':[{'text':'A grounded conclusion.','evidence_ids':[eid]},
        {'text':'Day3 and Day4 may be missing from the knowledge base.','evidence_ids':[]}]})
    with pytest.raises(EvidenceError,match='LITE_UNSOURCED_ANSWER'):
        state.validate_final_evidence_output(content)


def test_historical_usage_allows_one_bounded_continuation():
    q=Query(); model=Q4Model(q.repository,historical=True); presenter=Presenter(); calls=[]
    def factory():
        calls.append(1); return model if len(calls)==1 else presenter
    result=PublishedResearch(q,provider_factory=factory).answer(
        'For Day2-Day5 Agent briefings give one production risk each with citations',answer_mode='user')
    assert result['status']=='completed',result
    assert len(model.requests)>=3 and model.requests[2].tools
    assert any(e.get('decision')=='one_bounded_continuation' for e in q.debug._trace.events)
    assert len(result['sources'])==4 and result['presentation_status']=='success'
    assert result['usage']['research']['token_usage']['total_tokens']<=30000
    assert result['usage']['total']['token_usage']['total_tokens']<=50000


def test_same_batch_search_reuse_in_runtime():
    q=Query(); model=Q4Model(q.repository,duplicate_batch=True); presenter=Presenter(); calls=[]; searches=[]
    original=q.search_tool.execute
    def search(request):
        searches.append(request); return original(request)
    q.search_tool.execute=search
    def factory():
        calls.append(1); return model if len(calls)==1 else presenter
    result=PublishedResearch(q,provider_factory=factory).answer(
        'For Day2-Day5 Agent briefings give one production risk each with citations',answer_mode='user')
    assert result['status']=='completed',result
    assert len(searches)==1 and len(result['sources'])==4
    second=model.requests[1].messages
    assert {m.tool_call_id for m in second if m.role=='tool'} >= {'search','search-duplicate'}


def test_q9_progressive_overview_guidance_reaches_model_and_real_receipts():
    from agentic_rag.agent.assembly import published_dispatcher
    from agentic_rag.agent.models import AgentSettings, EvidenceSettings, RetrievalStrategySettings
    from agentic_rag.agent.runtime import DocumentAgent
    q=Query()
    for i,name in ((2,'Bitcoin'),(3,'Ethereum')):
        doc=f'doc-{i}'
        text=''.join(f'# {name} section {n} '+('x'*100)+'\nconsensus needle detail\n' for n in range(45))
        digest=sha256(text.encode()).hexdigest();ref=q.repository.refs[doc].model_dump(mode='json')
        ref['title']=name+' guide';ref['source_sha256']=digest
        ref['published']['unit']['content_asset']['sha256']=digest
        q.repository.refs[doc]=DocumentReference.model_validate(ref);q.repository.texts[doc]=text
    class Model:
        def __init__(self):self.requests=[];self.used=0;self.anchor=None
        def complete(self,request):
            _validate_links(request.messages);self.requests.append(request);step=len(self.requests)
            assert self.used+prompt_envelope(request,self.anchor,allow_rewrite=True)+request.max_output_tokens<=30000
            if step==1:
                response=mock_response(*[mock_call('search_documents',dict(query=name),f's{i}') for i,name in enumerate(('Bitcoin','Ethereum'))])
            elif step in (2,3,4):
                if step>=3:
                    status=[m.content for m in request.messages if m.role=='system' and (m.content or '').startswith('Structural source receipt status')]
                    assert len(status)==1 and 'discovered_unread' in status[0]
                    assert ('Repeated progressive overview pages' in status[0]) == (step==4)
                    if step==4:
                        pages=[json.loads(m.content)['data'] for m in request.messages if m.role=='tool' and json.loads(m.content).get('data',{}).get('result_kind')=='read_overview']
                        assert any(page.get('history_page_reduced') for page in pages)
                offset={2:0,3:8,4:12}[step]
                response=mock_response(*[mock_call('read_document',dict(document_id=f'doc-{i}',mode='overview',heading_offset=offset,max_headings=40),f'o{step}-{i}') for i in (2,3)])
            elif step==5:
                status=next(m.content for m in request.messages if m.role=='system' and (m.content or '').startswith('Structural source receipt status'))
                assert 'Repeated progressive overview pages' not in status
                pages=[json.loads(m.content)['data'] for m in request.messages if m.role=='tool' and json.loads(m.content).get('data',{}).get('result_kind')=='read_overview']
                assert any(page.get('history_page_reduced') for page in pages)
                assert pages and all(not json.loads(m.content).get('evidence_receipts') for m in request.messages if m.role=='tool' and json.loads(m.content).get('data',{}).get('result_kind')=='read_overview')
                line=pages[-1]['headings'][0]['start_line']
                response=mock_response(mock_call('read_document',dict(document_id='doc-3',mode='lines',start_line=line,stop_line=line+1),'read'),mock_call('find_in_document',dict(document_id='doc-2',query='consensus'),'find'))
            else:
                ids=[r['evidence_id'] for m in request.messages if m.role=='tool' for r in json.loads(m.content).get('evidence_receipts',[])]
                assert len(ids)>=2
                response=mock_response(content=json.dumps(dict(answers=[dict(text='Consensus details.',evidence_ids=ids)])))
            usage=ChatTokenUsage(prompt_tokens=900,completion_tokens=100,total_tokens=1000)
            self.anchor=prompt_anchor_for(request,usage.prompt_tokens);self.used+=usage.total_tokens
            return response.model_copy(update={'usage':usage})
    q.debug.bind_run();model=Model()
    settings=AgentSettings(max_total_tokens=30000,max_run_total_tokens=50000,max_tool_calls=10,max_llm_rounds=5,allow_finalization=True,
        evidence=EvidenceSettings(enabled=True),retrieval_strategy=RetrievalStrategySettings(query_guidance_enabled=False))
    result=DocumentAgent(model,published_dispatcher(q),settings,research_protocol='semantic-lite-v1').run('Compare Bitcoin and Ethereum consensus')
    assert result.stop_reason in ('TOKEN_LIMIT','LLM_ROUND_LIMIT'), (result.stop_reason,result.errors)
    assert len(model.requests)==5 and result.evidence_report['ledger']['item_count']>=2
    stages=[e.get('guidance_stage') for e in q.debug._trace.events if e.get('phase') in ('evidence_guidance','guidance_delivery')]
    assert 'created' in stages and 'sent' in stages
