"""A4.2 provider replacement, fail-closed joins and exact A3 delegation."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

from agentic_rag.repository import DocumentReference,RepositoryError
from agentic_rag.retrieval.providers import (RetrievalProvider,RetrievalHit,RetrievalResult,
                                            SearchLimits,SearchRequest)
from agentic_rag.retrieval.opensearch_provider import OpenSearchBM25Provider
from agentic_rag.tools.errors import SearchToolError
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.retrieval.multifield import load_context,search_strategy
from test_field_retrieval import fields_ws
from test_multifield_retrieval import retrieval_ws,SearchServer

ROOT=Path(__file__).resolve().parents[2]
IDS=['doc_00000000000000000001','doc_00000000000000000002']
pytestmark=pytest.mark.usefixtures('offline_http')


@pytest.fixture
def fake_search():
    class Provider:
        limits=SearchLimits(default_top_k=7,max_top_k=10,max_query_characters=2000)
        supported_strategies=frozenset({'B0','B3'})
        def search(self,query,top_k=None,*,strategy=None):
            return RetrievalResult(query=query,top_k=top_k,total=2,retrieval_method='synthetic_provider',
                score_type='provider_specific',effective_mode=strategy or 'default',
                hits=[RetrievalHit(document_id=d,rank=i+1,score=[-0.17,91.567890123456][i]) for i,d in enumerate(IDS[:top_k])])
    provider=Provider()
    repository=Mock()
    def record(doc_id):
        return SimpleNamespace(document_reference=DocumentReference(document_id=doc_id,title='Registered title',
            source_type='html',source_path='source-web/Tangerine/pages/canonical.html',
            markdown_path='output/docling/tangerine/pages/canonical.md',source_sha256='a'*64),
            classification_status='missing',classification_metadata=None)
    repository.get_document.side_effect=record
    return SimpleNamespace(provider=provider,repository=repository,tool=SearchDocumentsTool(provider,repository),record=record)


def test_replaceable_provider_preserves_rank_score_and_authoritative_references(fake_search):
    ws=fake_search
    assert isinstance(ws.provider,RetrievalProvider)
    result=ws.tool.search('  NBN cancellation  ')
    assert result.query=='  NBN cancellation  ' and result.top_k==7
    assert [(h.rank,h.score) for h in result.results]==[(1,-.17),(2,91.567890123456)]
    assert all(h.document_reference.source_path.endswith('/canonical.html') for h in result.results)
    assert all(h.physical_integrity=='not_checked' and h.indexed_source_version=='not_available' for h in result.results)
    value=json.loads(result.model_dump_json())
    assert value['result_kind']=='candidate_documents' and 'text' not in value
    for name in ('get_markdown','verify_document','create_evidence'):getattr(ws.repository,name).assert_not_called()


@pytest.mark.parametrize('query',['','  ','x'*2001,None,55,{},['mobile'],'../.env','C:\\private\\secret',
    '\\\\server\\private','/etc/passwd','output/docling/tangerine/file.md','.env','a\x00b',
    'folder/file.pdf','folder with spaces/file.md'])
def test_bad_query_rejected_without_provider_call(fake_search,query):
    fake_search.provider.search=Mock()
    with pytest.raises(SearchToolError) as exc:fake_search.tool.search(query)
    assert exc.value.code=='INVALID_SEARCH_QUERY'
    fake_search.provider.search.assert_not_called()


@pytest.mark.parametrize('top_k',[0,-1,True,'5',1.1,101,11])
def test_invalid_top_k_and_configured_maximum(fake_search,top_k):
    with pytest.raises(SearchToolError) as exc:fake_search.tool.search('mobile',top_k)
    assert exc.value.code=='INVALID_TOP_K'


def test_configured_query_length_and_default_top_k(fake_search):
    fake_search.provider.limits=SearchLimits(default_top_k=2,max_top_k=4,max_query_characters=8)
    assert fake_search.tool.search('mobile').top_k==2
    with pytest.raises(SearchToolError):fake_search.tool.search('way too long query')


@pytest.mark.parametrize('query',['  ','a\x00b'])
def test_request_schema_itself_rejects_blank_or_binary_query(query):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):SearchRequest(query=query)


@pytest.mark.parametrize('extra',[{'index':'other'},{'query_dsl':{'match_all':{}}},{'fields':['*']},{'path':'../.env'},
                                  {'analyzer':'keyword'},{'provider':'unknown'}])
def test_raw_dsl_and_uncontrolled_options_are_not_tool_inputs(fake_search,extra):
    with pytest.raises(SearchToolError) as exc:fake_search.tool.execute(dict(query='mobile',**extra))
    assert exc.value.code in ('INVALID_SEARCH_REQUEST','UNSUPPORTED_RETRIEVAL_PROVIDER')


@pytest.mark.parametrize('strategy',['B5','b0','hybrid',False,{},'x'*40])
def test_unsupported_strategy(fake_search,strategy):
    with pytest.raises(SearchToolError) as exc:fake_search.tool.search('mobile',strategy=strategy)
    assert exc.value.code=='UNSUPPORTED_RETRIEVAL_STRATEGY'


def test_empty_success_is_not_backend_failure(fake_search):
    ws=fake_search
    empty=ws.provider.search('none',5).model_copy(update={'hits':[],'total':0})
    ws.provider.search=Mock(return_value=empty)
    result=ws.tool.search('none',5)
    assert result.results==[] and result.total==0
    ws.repository.get_document.assert_not_called()
    ws.provider.search.side_effect=TimeoutError('Credentials / absolute secrets')
    with pytest.raises(SearchToolError) as exc:ws.tool.search('none',5)
    assert exc.value.code=='RETRIEVAL_UNAVAILABLE' and 'Credentials' not in json.dumps(exc.value.to_dict())


@pytest.mark.parametrize('mode',['missing','hash','wrong_id','lookup_error','generic'])
def test_consistency_fail_closed_no_partial_success(fake_search,mode):
    ws=fake_search
    if mode=='hash':
        value=ws.provider.search('mobile',5)
        hits=[value.hits[0],value.hits[1].model_copy(update={'source_sha256':'b'*64})]
        ws.provider.search=Mock(return_value=value.model_copy(update={'hits':hits}))
    else:
        def lookup(doc_id):
            if doc_id==IDS[0]:return ws.record(doc_id)
            if mode=='missing':raise RepositoryError('DOCUMENT_NOT_FOUND',document_id=doc_id)
            if mode=='lookup_error':raise RepositoryError('DOCUMENT_PATH_INVALID',document_id=doc_id)
            if mode=='generic':raise RuntimeError('secret path and API credentials')
            return ws.record(IDS[0])
        ws.repository.get_document.side_effect=lookup
    with pytest.raises(SearchToolError) as exc:ws.tool.search('mobile',5)
    assert exc.value.code==('DOCUMENT_LOOKUP_FAILED' if mode in ('lookup_error','generic') else 'INDEX_REPOSITORY_MISMATCH')
    assert exc.value.detail.document_id==IDS[1]
    assert 'credentials' not in json.dumps(exc.value.to_dict())


def test_matching_index_metadata_does_not_claim_physical_verification(fake_search):
    ws=fake_search
    raw=ws.provider.search('mobile',5)
    ws.provider.search=Mock(return_value=raw.model_copy(update={'hits':[h.model_copy(update={'source_sha256':'A'*64}) for h in raw.hits]}))
    response=ws.tool.search('mobile',5)
    assert all(h.indexed_source_version=='metadata_matched' and h.physical_integrity=='not_checked' for h in response.results)
    ws.repository.verify_document.assert_not_called()


def test_optional_pending_summary_is_bounded_and_never_evidence(fake_search):
    ws=fake_search
    def lookup(doc_id):
        record=ws.record(doc_id)
        record.classification_status='available'
        record.classification_metadata=SimpleNamespace(summary='S'*600,review=SimpleNamespace(status='pending'))
        return record
    ws.repository.get_document.side_effect=lookup
    assert ws.tool.search('mobile',5).results[0].classification_preview is None
    response=SearchDocumentsTool(ws.provider,ws.repository,include_summary=True).search('mobile',5)
    preview=response.results[0].classification_preview
    assert len(preview.summary)==300 and preview.review_status=='pending' and not preview.is_evidence


@pytest.mark.parametrize('mutation',['duplicate','rank','nan','infinity','query','k','total','id','raw'])
def test_invalid_provider_response_rejected(fake_search,mutation):
    ws=fake_search
    value=ws.provider.search('mobile',5).model_dump()
    if mutation=='duplicate':value['hits'][1]['document_id']=IDS[0]
    if mutation=='rank':value['hits'][1]['rank']=5
    if mutation=='nan':value['hits'][0]['score']=float('nan')
    if mutation=='infinity':value['hits'][0]['score']=float('inf')
    if mutation=='query':value['query']='different'
    if mutation=='k':value['top_k']=7
    if mutation=='total':value['total']=0
    if mutation=='id':value['hits'][0]['document_id']='invalid'
    if mutation=='raw':value={'private':'credentials'}
    ws.provider.search=Mock(return_value=value)
    with pytest.raises(SearchToolError) as exc:ws.tool.search('mobile',5)
    assert exc.value.code=='SEARCH_RESPONSE_INVALID'
    ws.repository.get_document.assert_not_called()


@pytest.mark.parametrize('strategy',[None,'B0','B1','B2','B3','B4'])
def test_real_adapter_calls_existing_a3_without_changing_scores(fields_ws,strategy):
    ws=fields_ws
    server=SearchServer(ws)
    context=load_context(ws.settings)
    provider=OpenSearchBM25Provider(ws.settings,context=context,client_factory=server.factory)
    query=server.baseline[0]['query']
    before=(ws.root/'src/agentic_rag/_legacy_data/retrieval.yaml').read_bytes()
    raw=search_strategy(ws.settings,query,5,strategy=strategy,context=context,client_factory=server.factory)
    result=provider.search(query,5,strategy=strategy)
    assert [(h.document_id,h.rank,h.score) for h in result.hits]==[(h['document_id'],h['rank'],h['score']) for h in raw['hits']]
    assert result.effective_mode==raw['strategy']
    assert all(r.method=='GET' or r.method=='POST' and r.url.path.endswith('/_search') for r in server.requests)
    assert before==(ws.root/'src/agentic_rag/_legacy_data/retrieval.yaml').read_bytes()


def test_default_custom_fields_and_top_k_from_yaml(fields_ws):
    ws=fields_ws
    path=ws.root/'src/agentic_rag/_legacy_data/retrieval.yaml'
    cfg=yaml.safe_load(path.read_text(encoding='utf-8'))
    cfg['top_k']=3
    cfg['fields']['summary']['enabled']=True
    path.write_text(yaml.safe_dump(cfg),encoding='utf-8')
    server=SearchServer(ws)
    provider=OpenSearchBM25Provider(ws.settings,client_factory=server.factory)
    first=provider.search('mobile cancellation')
    assert first.top_k==3 and first.enabled_fields==['body','summary'] and first.effective_mode=='CUSTOM'
    assert provider.search('mobile cancellation',strategy='B0').enabled_fields==['body']
    assert provider.search('mobile cancellation').enabled_fields==['body','summary']


@pytest.mark.parametrize('code,expected,reason',[
    ('OPENSEARCH_TIMEOUT','RETRIEVAL_TIMEOUT',None),
    ('OPENSEARCH_CONNECTION_FAILED','RETRIEVAL_UNAVAILABLE','connection_failed'),
    ('INSTANCE_UUID_MISMATCH','RETRIEVAL_UNAVAILABLE','cluster_identity'),
    ('INDEX_NOT_FOUND','RETRIEVAL_UNAVAILABLE','missing_index'),
    ('INDEX_MAPPING_VERSION_MISMATCH','RETRIEVAL_UNAVAILABLE','incompatible_index'),
    ('SEARCH_RESPONSE_INVALID','SEARCH_RESPONSE_INVALID',None),
    ('SEARCH_INCOMPLETE','RETRIEVAL_UNAVAILABLE','incomplete_search'),
    ('unknown secret text','RETRIEVAL_UNAVAILABLE','backend_failure')])
def test_backend_failures_mapped_and_sanitized(fields_ws,monkeypatch,code,expected,reason):
    from agentic_rag.retrieval import multifield
    from agentic_rag.indexing.document_index import IndexingError
    provider=OpenSearchBM25Provider(fields_ws.settings)
    monkeypatch.setattr(multifield,'search_strategy',Mock(side_effect=IndexingError(code)))
    with pytest.raises(SearchToolError) as exc:provider.search('mobile')
    assert exc.value.code==expected and exc.value.detail.reason==reason
    assert 'secret' not in json.dumps(exc.value.to_dict())


@pytest.mark.parametrize('mode',['refused','timeout','wrong_uuid','missing','malformed'])
def test_adapter_actual_http_failure_paths(fields_ws,mode):
    from dataclasses import replace
    from agentic_rag.retrieval.multifield import ReadOnlySearchClient
    server=SearchServer(fields_ws)
    def handle(request):
        if mode=='refused':raise httpx.ConnectError('secret URL',request=request)
        if mode=='timeout':raise httpx.ReadTimeout('secret URL',request=request)
        if mode=='missing' and request.url.path=='/'+fields_ws.settings.opensearch_document_index:return httpx.Response(404)
        if mode=='malformed' and request.url.path.endswith('/_search'):return httpx.Response(200,json={'wrong':'shape'})
        return server.handle(request)
    settings=replace(fields_ws.settings,opensearch_expected_cluster_uuid='incorrect') if mode=='wrong_uuid' else fields_ws.settings
    factory=lambda settings,**kw:ReadOnlySearchClient(settings,transport=httpx.MockTransport(handle),**kw)
    with pytest.raises(SearchToolError) as exc:OpenSearchBM25Provider(settings,client_factory=factory).search('mobile')
    assert exc.value.code==('RETRIEVAL_TIMEOUT' if mode=='timeout' else 'SEARCH_RESPONSE_INVALID' if mode=='malformed' else 'RETRIEVAL_UNAVAILABLE')


def test_cli_fake_provider_no_http(fake_search,monkeypatch,capsys):
    import agentic_rag.retrieval.opensearch_provider as adapter
    import agentic_rag.repository as repository
    monkeypatch.setattr(adapter,'OpenSearchBM25Provider',lambda settings:fake_search.provider)
    monkeypatch.setattr(repository,'LocalFileDocumentRepository',lambda settings:fake_search.repository)
    main=runpy.run_path(str(ROOT/'tests/support/legacy_scripts/search_documents.py'))['main']
    assert main(['--query','mobile','--json'])==0
    assert json.loads(capsys.readouterr().out)['results'][0]['score']==-.17
    assert main(['--query','mobile'])==0
    assert 'canonical.html' in capsys.readouterr().out
    assert main(['--query',' ','--json'])==1
    assert json.loads(capsys.readouterr().out)['error']['code']=='INVALID_SEARCH_QUERY'


def test_tools_and_provider_contract_import_without_opensearch_http():
    code="import sys; from agentic_rag.tools.search import SearchDocumentsTool; assert 'httpx' not in sys.modules; assert 'agentic_rag.indexing.opensearch' not in sys.modules; assert not any(n.startswith('agentic_rag.llm') for n in sys.modules)"
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
