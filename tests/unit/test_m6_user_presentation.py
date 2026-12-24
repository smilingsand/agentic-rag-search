"""M6 display slice: native Agent/three tools/Ledger + real User Presentation.

The query/repository is a synthetic in-memory contract fixture, not M2/OpenSearch
acceptance. No real Session database, assets, taxonomy or paid API is opened.
"""
from contextlib import contextmanager
from types import SimpleNamespace as NS
from pathlib import Path
from hashlib import sha256
from io import StringIO
import json
import httpx
import pytest
from fastapi.testclient import TestClient
from agentic_rag.query import QueryApplication
from agentic_rag.query_debug import QueryDebug
from agentic_rag.repository.models import DocumentReference,MarkdownContent,DocumentRecord,EvidenceReference,_EVIDENCE_TOKEN
from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.retrieval.providers import SearchLimits,RetrievalHit,RetrievalResult
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.research import PublishedResearch
from tests.support.agent import mock_response, mock_call
from agentic_rag.web.app import create_app
from agentic_rag.web.service import WebQueryService
from test_m6_a_research import Planner


class MemoryRepository:
    text='# Guide\nneedle one\nneedle two\n'
    def __init__(self):
        self.active=True
        self.digest=sha256(self.text.encode()).hexdigest()
        self.ref=DocumentReference.model_validate(dict(document_id='generic-id',title='Guide',source_type='md',
            source_path='guide.md',markdown_path='assets/content.md',source_sha256=self.digest,
            published=dict(kb_id='c',publication_id='p1',generation_id='g1',session_id='synthetic-session',
                manifest_sha256='a'*64,unit=dict(version=dict(kb_id='c',document_id='generic-id',version_id='v1'),
                    unit_id='u1',content_revision_id='r1',content_asset=dict(kb_id='c',asset_id='a1',sha256=self.digest,storage_ref='opaque-asset')))))
    def validate_access(self):
        if not self.active:raise StaleQuerySession('Synthetic closed Session')
    @contextmanager
    def query_operation(self):
        self.validate_access()
        try:yield
        finally:self.validate_access()
    def get_document(self,document_id):
        self.validate_access();assert document_id=='generic-id'
        return DocumentRecord(document_reference=self.ref,artifact_availability={},classification_status='missing')
    def get_markdown(self,document_id):
        self.get_document(document_id)
        return MarkdownContent(document_reference=self.ref,text=self.text,line_count=3,artifact_sha256=self.digest,markdown_integrity='verified')
    def create_evidence(self,position):
        content=self.get_markdown(position.document_id)
        assert 1<=position.start_line<=position.end_line<=content.line_count
        return EvidenceReference.model_validate(dict(document_reference=self.ref,position=position,
            artifact_sha256=self.digest,excerpt='\n'.join(self.text.splitlines()[position.start_line-1:position.end_line])),
            context={'verified_evidence':_EVIDENCE_TOKEN})


class FixtureQuery(QueryApplication):
    def __init__(self):
        self.repository=MemoryRepository();self.debug=QueryDebug(False)
        repo=self.repository
        class Search:
            limits=SearchLimits(default_top_k=5)
            supported_strategies=frozenset({'bm25'})
            def search(self,query,top_k=None,*,strategy=None):
                return RetrievalResult(query=query,top_k=top_k or 5,total=1,retrieval_method='bm25',score_type='bm25',
                    effective_mode='basic',enabled_fields=[],hits=[RetrievalHit(document_id='generic-id',rank=1,score=1.0,document_reference=repo.ref)])
        self.search_tool=SearchDocumentsTool(Search(),repo)
        self.read_tool=ReadDocumentTool(repo);self.find_tool=FindInDocumentTool(repo)
    def status(self):return NS(kb_id='c',state='active' if self.repository.active else 'closed',expires_at=9999999999999999)
    def close(self):self.repository.active=False;return self.status()


class Presenter:
    def __init__(self,outcome='good',callback=None):self.outcome=outcome;self.callback=callback;self.requests=[];self.closed=False
    def complete(self,request):
        self.requests.append(request)
        assert request.tool_choice=='none' and request.tools==[] and request.timeout_seconds==30
        assert request.max_output_tokens==2048
        if self.callback:self.callback()
        if self.outcome=='timeout':raise TimeoutError('private endpoint/path/key')
        data=json.loads(request.messages[-1].content)
        ids=[c['citation_id'] for c in data['citations']]
        assert data['research_protocol']=='semantic-lite-v1' and ids
        if self.outcome=='forged':ids=['C999']
        content=json.dumps(dict(answer_text='Readable user answer. '+' '.join('['+c+']' for c in ids),citation_ids=ids))
        if self.outcome=='tools':return mock_response(mock_call('search_documents',{'query':'not allowed'},'bad'),content=content)
        return mock_response(content=content)
    def close(self):self.closed=True


class Factory:
    def __init__(self,outcome='good',research_fail=False,callback=None):
        self.planner=Planner(fail=research_fail);self.presenter=Presenter(outcome,callback);self.calls=0
    def __call__(self):
        self.calls+=1
        assert self.calls<=2
        return self.planner if self.calls==1 else self.presenter


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def forbidden(*a,**kw):raise AssertionError('No network/taxonomy/real LLM')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',forbidden)
    monkeypatch.setattr('agentic_rag.classification.taxonomy.load_taxonomy',forbidden)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',forbidden)


def test_native_agent_user_presentation_and_usage():
    query=FixtureQuery();factory=Factory()
    result=PublishedResearch(query,provider_factory=factory).answer('Explain guide',answer_mode='user')
    assert result['status']=='completed',result
    assert result['presentation_status']=='success' and result['answer_text'].startswith('Readable user answer.')
    assert factory.calls==2 and len(factory.presenter.requests)==1 and factory.presenter.closed
    assert result['tool_calls']==3 and result['sources'][0]['publication_id']=='p1'
    assert result['usage']['research']['llm_attempts']==4 and result['usage']['total']['llm_attempts']==5
    assert result['usage']['total']['token_usage']['total_tokens']==75
    assert 'raw_response_content' not in result and 'research_result' not in result


@pytest.mark.parametrize('outcome',['forged','timeout','tools'])
def test_presentation_rejection_falls_back_without_research_retry(outcome):
    factory=Factory(outcome);query=FixtureQuery()
    result=PublishedResearch(query,provider_factory=factory).answer('Explain',answer_mode='user')
    if outcome=='timeout':
        assert result['status']=='failed' and result['failure_code']=='RUN_TOKEN_USAGE_UNAVAILABLE'
        assert result['answer_text'] is None and factory.calls==2
        return
    assert result['status']=='completed' and result['presentation_status']=='fallback',result
    assert 'The guide contains two needle examples.' in result['answer_text']
    assert 'Readable user answer' not in result['answer_text'] and 'C999' not in result['answer_text']
    assert factory.calls==2 and len(factory.presenter.requests)==1 and result['sources']
    if outcome=='timeout':assert result['usage']['total']['token_usage']['total_tokens'] is None


def test_failed_research_never_creates_presenter():
    factory=Factory(research_fail=True)
    result=PublishedResearch(FixtureQuery(),provider_factory=factory).answer('Explain',answer_mode='user')
    assert result['status']=='failed' and not result['sources'] and result['answer_text'] is None
    assert factory.calls==1 and not factory.presenter.requests


def test_session_closed_during_presentation_discards_answer():
    query=FixtureQuery();factory=Factory(callback=query.close)
    result=PublishedResearch(query,provider_factory=factory).answer('Explain',answer_mode='user')
    assert result['status']=='failed' and result['answer_text'] is None and result['sources']==[]


def test_cli_user_text_structured_and_json_modes(monkeypatch):
    from agentic_rag.research_cli import run
    from agentic_rag.agent import models
    original = models.load_agent_settings
    loaded = []
    def load(*args, **kwargs):
        cfg = original(*args, **kwargs); loaded.append(cfg); return cfg
    monkeypatch.setattr(models, 'load_agent_settings', load)
    for mode,output in [('user','text'),('structured','text'),('user','json')]:
        factory=Factory();query=FixtureQuery();stdout=StringIO()
        assert run('synthetic','Explain',provider_factory=factory,application_factory=lambda *a,**kw:query,
            stdout=stdout,answer_mode=mode,output=output)==0
        assert query.status().state=='closed'
        if mode=='structured':assert factory.calls==1 and 'Readable user answer' not in stdout.getvalue()
        else:assert 'Readable user answer' in stdout.getvalue()
        if output=='text':assert 'raw_response_content' not in stdout.getvalue() and 'opaque-asset' not in stdout.getvalue()
        else:assert json.loads(stdout.getvalue())['presentation_status']=='success'
    assert len(loaded) == 3 and all(cfg.max_total_tokens == 30000 and cfg.max_run_total_tokens == 50000 for cfg in loaded)


@pytest.mark.parametrize("outcome",["good","forged"])
def test_http_user_projection_basic_search_and_owned_close(outcome, monkeypatch):
    from agentic_rag.agent import models
    original = models.load_agent_settings
    loaded = []
    def load(*args, **kwargs):
        cfg = original(*args, **kwargs); loaded.append(cfg); return cfg
    monkeypatch.setattr(models, 'load_agent_settings', load)
    created=[];factory=Factory(outcome)
    def query(kb):
        app=FixtureQuery();created.append(app);return app
    web=WebQueryService({'c':dict(name='Synthetic',query_config='unused')},application_factory=query,research_provider_factory=factory)
    with TestClient(create_app(web),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        view=client.post('/api/query/select',json={'kb_id':'c'}).json()['data']['view_id'];basic=created[-1]
        result=client.post('/api/query/ask',json={'kb_id':'c','question':'Explain'}).json()['data']
        assert result['status']=='completed',result
        assert result['presentation_status']==('success' if outcome=='good' else 'fallback')
        assert result['answer_text'].startswith('Readable user answer') if outcome=='good' else 'The guide contains' in result['answer_text']
        assert 'C999' not in result['answer_text']
        assert set(result['sources'][0])=={'citation_id','title','start_line','end_line','excerpt','excerpt_truncated'}
        assert result['sources'][0]['excerpt'] and result['sources'][0]['excerpt_truncated'] is False
        assert result['usage']['total']['llm_attempts']==5
        for private in ['research_result','raw_response','opaque-asset','session_id','artifact_sha256','SEMANTIC.json','publication_id','trace']:
            assert private not in json.dumps(result)
        assert created[-1].status().state=='closed' and basic.status().state=='active'
        search=client.post('/api/query/search',json={'view_id':view,'query':'needle'}).json()['data']
        assert search['total']==1 and search['results'][0]['unit_id']=='u1'
        assert client.post('/api/query/ask',json={'kb_id':'c','question':'x','answer_mode':'unsupported'}).status_code==422
    assert basic.status().state=='closed'
    assert len(loaded) == 1 and loaded[0].budget_packages.packages[0].max_total_tokens == 36000


def test_cli_argument_defaults_and_compatibility(monkeypatch):
    from agentic_rag.__main__ import main
    calls=[]
    monkeypatch.setattr('agentic_rag.research_cli.run',lambda *a,**kw:(calls.append((a,kw)),0)[1])
    assert main(['ask','--config','synthetic','--question','Explain'])==0
    assert calls[-1][1]==dict(answer_mode='user',output='text')
    assert main(['ask','--config','synthetic','--question','Explain','--answer-mode','structured','--output','json'])==0
    assert calls[-1][1]==dict(answer_mode='structured',output='json')


def test_abstention_does_not_spend_presentation_request():
    class Empty:
        def close(self):pass
        def complete(self,request):return mock_response(content=json.dumps({'answers':[{'text':'The available evidence is insufficient to determine an answer.','evidence_ids':[]}]}))
    calls=[]
    def factory():calls.append(1);return Empty()
    result=PublishedResearch(FixtureQuery(),provider_factory=factory).answer('Unknown',answer_mode='user')
    assert result['status']=='completed' and result['abstained'] and result['presentation_status']=='not_needed'
    assert len(calls)==1 and result['sources']==[] and result['usage']['total']['llm_attempts']==1


def test_web_loads_edited_agent_profile(tmp_path, monkeypatch):
    import yaml
    from agentic_rag.agent import models
    root = tmp_path
    (root/'configs').mkdir()
    source = Path(__file__).resolve().parents[2]/'configs/agent.example.yaml'
    data = yaml.safe_load(source.read_text(encoding='utf-8'))
    data['agent']['max_total_tokens'] = 31000
    data['agent']['max_run_total_tokens'] = 51000
    (root/'configs/agent.yaml').write_text(yaml.safe_dump(data), encoding='utf-8')
    monkeypatch.setattr('agentic_rag.config.configuration_root', lambda: root)
    actual = []
    original = models.load_agent_settings
    def observed(*args, **kwargs):
        cfg = original(*args, **kwargs); actual.append(cfg); return cfg
    monkeypatch.setattr(models, 'load_agent_settings', observed)
    service = WebQueryService({'c':dict(name='Synthetic',query_config='unused')},
        application_factory=lambda kb:FixtureQuery(),research_provider_factory=Factory())
    with TestClient(create_app(service),client=('127.0.0.1',50000),base_url='http://127.0.0.1:8002') as client:
        result = client.post('/api/query/ask',json={'kb_id':'c','question':'Explain'}).json()['data']
    assert result['status'] == 'completed', result
    assert len(actual) == 1
    assert (actual[0].max_total_tokens, actual[0].max_run_total_tokens) == (31000,51000)
