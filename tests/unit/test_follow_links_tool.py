"""Deterministic navigation contracts, unsafe input and bounded outputs offline."""
from copy import deepcopy
import json
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from agentic_rag.repository import DocumentReference,RepositoryError
from agentic_rag.repository.link_models import LinkOccurrence,OutgoingLinkSnapshot
from agentic_rag.repository.link_registry import DocumentLinkRepository,LocalJsonDocumentLinkRepository,LinkRegistryError
from agentic_rag.tools.follow_links import FollowDocumentLinksTool
from agentic_rag.tools.link_models import FollowLinksRequest,FollowLinksLimits
from agentic_rag.tools.link_errors import FollowLinksError
from test_document_repository import repo_ws

ROOT=Path(__file__).resolve().parents[2]
SOURCE='doc_00000000000000000001'
TARGET='doc_00000000000000000002'
OTHER='doc_00000000000000000003'
HASH='a'*64
pytestmark=pytest.mark.usefixtures('offline_http')


def reference(doc_id,path):
    return DocumentReference(document_id=doc_id,title='fixture',source_type='html',
        source_path='source-web/Tangerine/'+path,markdown_path=None,source_sha256='b'*64)


def occurrence(ordinal=1,**changes):
    row=dict(source_document_id=SOURCE,target_document_id=TARGET,source_file='pages/source.html',
        target_file='pages/target.html',raw_url='target.html',anchor_text='read target',
        resolution_status='LOCAL_RESOLVED',link_id='link_'+'0'*20,source_link_ordinal=ordinal)
    row.update(changes)
    return LinkOccurrence(**row)


class FakeRegistry:
    def __init__(self,rows=()):self.rows=tuple(rows); self.version=HASH
    def get_outgoing_links(self,source_document_id):
        return OutgoingLinkSnapshot(source_document_id=source_document_id,registry_sha256=self.version,occurrences=self.rows)


@pytest.fixture
def nav():
    refs={SOURCE:reference(SOURCE,'pages/source.html'),TARGET:reference(TARGET,'pages/target.html'),OTHER:reference(OTHER,'pages/other.html')}
    def lookup(doc_id):
        if doc_id not in refs:raise RepositoryError('DOCUMENT_NOT_FOUND',document_id=doc_id)
        return SimpleNamespace(document_reference=refs[doc_id])
    forbidden=Mock(side_effect=AssertionError('No content, evidence or integrity access allowed'))
    repo=SimpleNamespace(get_document=Mock(side_effect=lookup),get_markdown=forbidden,
                         create_evidence=forbidden,verify_document=forbidden,list_documents=forbidden)
    registry=FakeRegistry([occurrence()])
    return SimpleNamespace(repo=repo,registry=registry,refs=refs,forbidden=forbidden,
                           tool=FollowDocumentLinksTool(repo,registry))


def unresolved(ordinal=1,url='https://example.test/?x=1',**changes):
    return occurrence(ordinal,target_document_id=None,target_file=None,raw_url=url,
                      resolution_status=changes.pop('resolution_status','REMOTE_URL'),**changes)


def test_resolved_identity_provenance_and_no_content_access(nav):
    assert isinstance(nav.registry,DocumentLinkRepository)
    result=nav.tool.follow(SOURCE)
    hit=result.links[0]
    assert hit.target_document_reference==nav.refs[TARGET] and hit.navigable
    assert hit.occurrences[0].source_link_ordinal==1 and hit.association_kind=='registered_link_not_evidence'
    assert result.physical_integrity=='not_checked' and result.registry_sha256==HASH
    assert 'evidence' not in json.loads(result.model_dump_json())
    nav.forbidden.assert_not_called()


@pytest.mark.parametrize('changes',[
    {'document_id':'../.env'},{'document_id':'C:/Windows/win.ini'},{'document_id':True},
    {'link_scope':'external'},{'scope':'all'},{'max_links':0},{'max_links':101},
    {'max_links':True},{'max_links':'2'},{'max_links':2.5},{'path':'a'},
    {'url':'https://example.test'},{'sql':'select 1'},{'query':{}},{'follow_depth':2},
])
def test_strict_request_rejects_unknown_unsafe_and_invalid(nav,changes):
    with pytest.raises(FollowLinksError) as exc:nav.tool.execute(dict(document_id=SOURCE,**{k:v for k,v in changes.items() if k!='document_id'}) if 'document_id' not in changes else changes)
    assert exc.value.code=='INVALID_FOLLOW_LINKS_REQUEST'
    assert 'Windows' not in json.dumps(exc.value.to_dict())
    nav.repo.get_document.assert_not_called()


def test_model_bypass_revalidated_and_json_schema():
    tool=FollowDocumentLinksTool(None,None)
    bad=FollowLinksRequest(document_id=SOURCE).model_copy(update={'max_links':False})
    with pytest.raises(FollowLinksError):tool.execute(bad)
    assert FollowLinksRequest.model_json_schema()['additionalProperties'] is False
    with pytest.raises(ValidationError):FollowLinksLimits(default_max_links=20,max_links_per_call=10)


def test_aggregation_order_anchors_and_details_bounded(nav):
    nav.registry.rows=(occurrence(),occurrence(2,anchor_text='other',raw_url='target.html?q=1#x'),
                       occurrence(3,target_document_id=OTHER,target_file='pages/other.html',raw_url='other.html'),
                       occurrence(4,anchor_text='third'))
    tool=FollowDocumentLinksTool(nav.repo,nav.registry,limits=FollowLinksLimits(max_occurrences_per_target=1,max_anchor_texts_per_target=2))
    result=tool.follow(SOURCE)
    first,second=result.links
    assert first.target_document_id==TARGET and second.target_document_id==OTHER
    assert first.occurrence_count==3 and first.anchor_texts==['read target','other']
    assert first.total_anchor_texts==3 and first.anchor_texts_has_more and first.occurrences_has_more
    assert len(first.occurrences)==1
    assert nav.repo.get_document.call_count==3


def test_exact_unresolved_urls_preserve_query_fragment_and_status(nav):
    nav.registry.rows=(unresolved(),unresolved(2),unresolved(3,url='https://example.test/?x=2'),
        unresolved(4,url='https://example.test/?x=2#x'),
        unresolved(5,url='missing.html',resolution_status='LOCAL_UNRESOLVED'),
        occurrence(6,target_document_id=None))
    assert nav.tool.follow(SOURCE).links==[]
    result=nav.tool.follow(SOURCE,link_scope='unresolved')
    assert len(result.links)==5 and result.filtered_occurrences==6
    assert result.links[0].occurrence_count==2
    assert all(not hit.navigable and hit.target_document_reference is None for hit in result.links)
    assert result.links[-1].resolution_status=='LOCAL_RESOLVED'  # local file unregistered in A1


@pytest.mark.parametrize('url',['file:///C:/Windows/win.ini','javascript:alert(1)','data:text/plain,do evil','custom:thing','//remote.test/x'])
def test_unsafe_or_unknown_schemes_retained_but_never_navigable(nav,url):
    nav.registry.rows=(unresolved(url=url,resolution_status='OTHER_SCHEME'),)
    result=nav.tool.follow(SOURCE,link_scope='all')
    assert result.links[0].raw_url==url and not result.links[0].navigable
    nav.forbidden.assert_not_called()


@pytest.mark.parametrize('url',['file:///pages/target.html','javascript:target.html','https://example.test/target.html','//x/target.html','../../pages/target.html','other.html'])
def test_unsafe_or_inconsistent_resolved_association_fails_closed(nav,url):
    nav.registry.rows=(occurrence(raw_url=url),)
    with pytest.raises(FollowLinksError) as exc:nav.tool.follow(SOURCE,link_scope='unresolved')
    assert exc.value.code=='LINK_TARGET_MISMATCH'


@pytest.mark.parametrize('kind,code',[
    ('source_missing','DOCUMENT_NOT_FOUND'),('target_missing','LINK_TARGET_NOT_FOUND'),
    ('target_identity','LINK_TARGET_MISMATCH'),('target_path','LINK_TARGET_MISMATCH'),
    ('source_path','LINK_REGISTRY_INVALID'),('lookup_failure','DOCUMENT_LOOKUP_FAILED'),
])
def test_repository_link_consistency_errors(nav,kind,code):
    if kind=='source_missing':del nav.refs[SOURCE]
    if kind=='target_missing':del nav.refs[TARGET]
    if kind=='target_identity':nav.refs[TARGET]=nav.refs[OTHER]
    if kind=='target_path':nav.refs[TARGET]=reference(TARGET,'pages/wrong.html')
    if kind=='source_path':nav.refs[SOURCE]=reference(SOURCE,'pages/wrong.html')
    if kind=='lookup_failure':nav.repo.get_document.side_effect=OSError('C:/secret/private')
    with pytest.raises(FollowLinksError) as exc:nav.tool.follow(SOURCE)
    assert exc.value.code==code and 'secret' not in json.dumps(exc.value.to_dict())


def test_registry_wrong_source_and_failure_not_empty_success(nav):
    for raw,code in [(dict(source_document_id=OTHER,registry_sha256=HASH,occurrences=[]),'LINK_REGISTRY_INVALID'),
                     ({'bad':'shape'},'LINK_REGISTRY_INVALID')]:
        nav.registry.get_outgoing_links=Mock(return_value=raw)
        with pytest.raises(FollowLinksError) as exc:nav.tool.follow(SOURCE)
        assert exc.value.code==code
    for error,code in [(LinkRegistryError('LINK_REGISTRY_INVALID'),'LINK_REGISTRY_INVALID'),
                       (OSError('C:/private'),'LINK_REGISTRY_UNAVAILABLE')]:
        nav.registry.get_outgoing_links=Mock(side_effect=error)
        with pytest.raises(FollowLinksError) as exc:nav.tool.follow(SOURCE)
        assert exc.value.code==code


def test_paginate_all_scopes_gap_free_and_bind_filters_version(nav):
    nav.registry.rows=tuple(unresolved(i,url=f'https://example.test/?q={i//2}') for i in range(1,34))
    result=nav.tool.follow(SOURCE,link_scope='all',max_links=2)
    complete=[]
    cursors=[]
    while True:
        complete.extend(result.links)
        if not result.has_more:break
        cursors.append(result.next_cursor)
        result=nav.tool.follow(SOURCE,link_scope='all',max_links=2,cursor=result.next_cursor)
    assert len(complete)==17 and sum(x.occurrence_count for x in complete)==33
    assert len({x.raw_url for x in complete})==17
    cursor=cursors[0]
    with pytest.raises(FollowLinksError):nav.tool.follow(SOURCE,cursor=cursor)
    with pytest.raises(FollowLinksError):nav.tool.follow(SOURCE,link_scope='all',cursor=cursor.model_copy(update={'target_offset':999}))
    nav.registry.version='c'*64
    with pytest.raises(FollowLinksError) as exc:nav.tool.follow(SOURCE,link_scope='all',cursor=cursor)
    assert exc.value.code=='LINK_REGISTRY_VERSION_CHANGED'


def test_empty_links_unresolved_only_and_terminal_cursor(nav):
    nav.registry.rows=()
    result=nav.tool.follow(SOURCE)
    assert result.links==[] and result.total_source_occurrences==0 and not result.has_more
    nav.registry.rows=(unresolved(),)
    assert nav.tool.follow(SOURCE).filtered_occurrences==0
    result=nav.tool.follow(SOURCE,link_scope='all')
    assert result.total_navigation_targets==1


def test_output_char_limit_and_default_count(nav):
    nav.registry.rows=tuple(unresolved(i,url=f'https://example.test/{i}') for i in range(1,51))
    default=nav.tool.follow(SOURCE,link_scope='all')
    assert len(default.links)==20 and default.has_more
    tool=FollowDocumentLinksTool(nav.repo,nav.registry,limits=FollowLinksLimits(max_response_chars=2500))
    result=tool.follow(SOURCE,link_scope='all')
    assert 0<len(result.links)<20 and len(result.model_dump_json())<=2500 and result.has_more
    small=FollowDocumentLinksTool(nav.repo,nav.registry,limits=FollowLinksLimits(max_response_chars=20))
    with pytest.raises(FollowLinksError) as exc:small.follow(SOURCE,link_scope='all')
    assert exc.value.code=='LINK_OUTPUT_LIMIT_EXCEEDED'


@pytest.fixture
def registry_ws(repo_ws):
    ws=repo_ws
    ws.links=ws.manifest.with_name('document_links.json')
    row=unresolved(source_file='pages/fixture.html').model_dump()
    row['href']=row.pop('raw_url');row['link_status']=row.pop('resolution_status')
    ws.link_rows=[row]
    ws.save_links=lambda:ws.links.write_text(json.dumps(ws.link_rows),encoding='utf-8')
    ws.save_links()
    return ws


def test_actual_json_adapter_versions_empty_registry_and_lazy_init(registry_ws):
    ws=registry_ws
    adapter=LocalJsonDocumentLinkRepository(ws.settings)
    assert isinstance(adapter,DocumentLinkRepository)
    first=adapter.get_outgoing_links(SOURCE)
    assert len(first.occurrences)==1
    ws.link_rows=[];ws.save_links()
    second=adapter.get_outgoing_links(SOURCE)
    assert second.occurrences==() and second.registry_sha256!=first.registry_sha256
    ws.links.unlink()
    adapter=LocalJsonDocumentLinkRepository(ws.settings)  # no eager I/O
    with pytest.raises(LinkRegistryError) as exc:adapter.get_outgoing_links(SOURCE)
    assert exc.value.code=='LINK_REGISTRY_UNAVAILABLE'


@pytest.mark.parametrize('mutation',[
    'not_list','bad_json','duplicate_key','unknown_field','missing_field','ordinal_bool','ordinal_gap',
    'duplicate_ordinal','bad_source','bad_status','bad_target','unexpected_target','unsafe_source_file',
    'long_anchor','long_url','mixed_source_path',
])
def test_adapter_invalid_schema_fails_without_leaks(registry_ws,mutation):
    ws=registry_ws
    row=ws.link_rows[0]
    if mutation=='unknown_field':row['markdown_line']=10
    if mutation=='missing_field':row.pop('href')
    if mutation=='ordinal_bool':row['source_link_ordinal']=True
    if mutation=='ordinal_gap':row['source_link_ordinal']=2
    if mutation=='duplicate_ordinal':ws.link_rows.append(deepcopy(row))
    if mutation=='bad_source':row['source_document_id']='../.env'
    if mutation=='bad_status':row['link_status']='GUESS'
    if mutation=='bad_target':row.update(link_status='LOCAL_RESOLVED',target_document_id=TARGET)
    if mutation=='unexpected_target':row['target_document_id']=TARGET
    if mutation=='unsafe_source_file':row['source_file']='../secret.html'
    if mutation=='long_anchor':row['anchor_text']='a'*2049
    if mutation=='long_url':row['href']='x'*8193
    if mutation=='mixed_source_path':
        # Same source ID must not name multiple source files.
        second=deepcopy(row);second.update(source_link_ordinal=2,source_file='pages/different.html')
        ws.link_rows.append(second)
    ws.save_links()
    if mutation=='not_list':ws.links.write_text('{}',encoding='utf-8')
    if mutation=='bad_json':ws.links.write_text('[broken',encoding='utf-8')
    if mutation=='duplicate_key':ws.links.write_text('[{"href":"x","href":"y"}]',encoding='utf-8')
    adapter=LocalJsonDocumentLinkRepository(ws.settings)
    if mutation=='mixed_source_path':
        # Tool crosschecks A1 source file against the authoritative Repository.
        from agentic_rag.repository import LocalFileDocumentRepository
        with pytest.raises(FollowLinksError):FollowDocumentLinksTool(LocalFileDocumentRepository(ws.settings),adapter).follow(SOURCE)
    else:
        with pytest.raises(LinkRegistryError) as exc:adapter.get_outgoing_links(SOURCE)
        assert exc.value.code=='LINK_REGISTRY_INVALID' and 'secret' not in str(exc.value)


def test_adapter_size_count_read_failure_and_physical_boundary(registry_ws,monkeypatch):
    ws=registry_ws
    with pytest.raises(LinkRegistryError):LocalJsonDocumentLinkRepository(ws.settings,max_registry_bytes=10).get_outgoing_links(SOURCE)
    second=deepcopy(ws.link_rows[0]);second['source_link_ordinal']=2
    ws.link_rows.append(second);ws.save_links()
    with pytest.raises(LinkRegistryError):LocalJsonDocumentLinkRepository(ws.settings,max_records=1).get_outgoing_links(SOURCE)
    adapter=LocalJsonDocumentLinkRepository(ws.settings)
    original=Path.resolve
    def escape(path,*args,**kwargs):
        return ws.root/'private.json' if path==ws.links else original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'resolve',escape)
    with pytest.raises(LinkRegistryError) as exc:adapter.get_outgoing_links(SOURCE)
    assert exc.value.code=='LINK_REGISTRY_INVALID'


def test_follow_cli(registry_ws,monkeypatch,capsys):
    ws=registry_ws
    monkeypatch.setenv('RAG_PROJECT_ROOT',str(ws.root))
    main=runpy.run_path(str(ROOT/'tests/support/legacy_scripts/follow_document_links.py'))['main']
    assert main(['--document-id',SOURCE,'--scope','all','--json'])==0
    assert json.loads(capsys.readouterr().out)['links'][0]['raw_url'].startswith('https:')
    assert main(['--document-id',SOURCE,'--scope','resolved'])==0
    assert '0/0 targets' in capsys.readouterr().out
    assert main(['--document-id',SOURCE,'--cursor','not json'])==1
    assert json.loads(capsys.readouterr().out)['error']['code']=='INVALID_FOLLOW_LINKS_REQUEST'


def test_import_has_no_backend_or_llm_dependencies():
    code="import sys; from agentic_rag.tools.follow_links import FollowDocumentLinksTool; from agentic_rag.repository.link_registry import LocalJsonDocumentLinkRepository; assert not any(n.startswith(('httpx','psycopg','agentic_rag.llm','agentic_rag.retrieval','agentic_rag.indexing')) for n in sys.modules)"
    completed=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert completed.returncode==0,completed.stderr
