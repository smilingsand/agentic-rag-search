"""Literal Unicode Find, stable match cursors and aggregate output bounds."""
import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest

from agentic_rag.repository import LocalFileDocumentRepository
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.document_models import DocumentToolLimits
from agentic_rag.tools.document_errors import DocumentToolError
from test_read_document_tool import document_ws
from test_document_repository import repo_ws,ID

ROOT=Path(__file__).resolve().parents[2]
pytestmark=pytest.mark.usefixtures('offline_http')


@pytest.mark.parametrize('query,sensitive,expected',[
    ('Home Voice',False,[(1,1,10,'Home Voice'),(1,12,21,'HOME VOICE'),(2,1,10,'home voice')]),
    ('Home Voice',True,[(1,1,10,'Home Voice')]),
    ('中文',False,[(3,1,2,'中文'),(3,3,4,'中文')]),
    ('STRASSE',False,[(4,1,6,'Straße')]),
    ('ss',False,[(4,5,5,'ß')]),
    ('s',False,[(4,1,1,'S')]),
    ('a.b.*',False,[(5,1,5,'a.b.*')]),
    ('missing',False,[])])
def test_literal_case_unicode_original_columns(document_ws,query,sensitive,expected):
    repo=document_ws.set_text('Home Voice HOME VOICE\nhome voice\n中文中文\nStraße\na.b.*\n')
    result=FindInDocumentTool(repo).find(ID,query,case_sensitive=sensitive,context_lines=0)
    assert [(m.start_line,m.start_column,m.end_column,m.matched_text) for m in result.matches]==expected
    assert not result.has_more and result.next_cursor is None
    assert result.column_basis=='1_based_inclusive_python_unicode'
    assert json.loads(result.model_dump_json())['query']==query


def test_pagination_preserves_same_line_matches_and_context(document_ws):
    text='start\nfoo foo foo\nfoo\nend\n'
    tool=FindInDocumentTool(document_ws.set_text(text),limits=DocumentToolLimits(max_matches_per_call=2))
    result=tool.find(ID,'foo',context_lines=1)
    matches=list(result.matches)
    assert result.has_more and result.next_cursor.match_offset==2
    while result.has_more:
        result=tool.find(ID,'foo',context_lines=1,cursor=result.next_cursor.model_dump())
        matches.extend(result.matches)
    assert [(m.start_line,m.start_column) for m in matches]==[(2,1),(2,5),(2,9),(3,1)]
    assert matches[0].context_start_line==1 and matches[0].context_end_line==3
    assert matches[0].context_text==''.join(text.splitlines(keepends=True)[:3])


def test_character_and_context_line_budgets_paginate_without_dropping(document_ws):
    repo=document_ws.set_text('aa aa\n')
    tool=FindInDocumentTool(repo,limits=DocumentToolLimits(max_chars_per_call=8))
    first=tool.find(ID,'aa',context_lines=0)
    assert len(first.matches)==1 and first.has_more and first.output_chars==8
    second=tool.find(ID,'aa',context_lines=0,cursor=first.next_cursor)
    assert len(second.matches)==1 and not second.has_more and second.matches[0].start_column==4
    tool=FindInDocumentTool(repo,limits=DocumentToolLimits(max_lines_per_call=1))
    assert tool.find(ID,'aa',context_lines=0).has_more


def test_one_context_too_long_reports_error(document_ws):
    tool=FindInDocumentTool(document_ws.set_text('x'*100),limits=DocumentToolLimits(max_chars_per_call=5))
    with pytest.raises(DocumentToolError) as exc:tool.find(ID,'x',context_lines=0)
    assert exc.value.code=='FIND_OUTPUT_LIMIT_EXCEEDED'
    tool=FindInDocumentTool(document_ws.set_text('a\nb\nc\n'),limits=DocumentToolLimits(max_lines_per_call=1))
    with pytest.raises(DocumentToolError):tool.find(ID,'b',context_lines=1)


@pytest.mark.parametrize('text,query',[('','x'),('one\ntwo','one two'),('no such value','missing')])
def test_successful_no_match_empty_and_no_cross_line_matching(document_ws,text,query):
    result=FindInDocumentTool(document_ws.set_text(text)).find(ID,query)
    assert result.matches==[] and not result.has_more and result.output_chars==0


@pytest.mark.parametrize('options',[
    {'query':''},{'query':'   '},{'query':None},{'query':'a\nb'},{'query':'a\n'},
    {'query':'x'*501},{'query':'x\x00y'},{'query':{}},{'case_sensitive':'false'},{'case_sensitive':1},
    {'max_matches':0},{'max_matches':True},{'max_matches':21},
    {'context_lines':-1},{'context_lines':True},{'context_lines':11},
    {'regex':True},{'semantic':True},{'path':'../.env'},{'start_after_line':4}])
def test_invalid_find_inputs(document_ws,options):
    tool=FindInDocumentTool(document_ws.set_text('text'))
    payload=dict(document_id=ID,query='text')
    payload.update(options)
    with pytest.raises(DocumentToolError) as exc:tool.execute(payload)
    assert exc.value.code=='INVALID_FIND_REQUEST'


def test_version_and_query_bound_cursor(document_ws):
    repo=document_ws.set_text('aa aa aa\n')
    tool=FindInDocumentTool(repo)
    first=tool.find(ID,'aa',max_matches=1)
    cursor=first.next_cursor.model_dump()
    for field,value in [('query','different'),('case_sensitive',True),('document_id','doc_ffffffffffffffffffff'),('match_offset',100)]:
        bad={**cursor,field:value}
        with pytest.raises(DocumentToolError) as exc:tool.find(ID,'aa',max_matches=1,cursor=bad)
        assert exc.value.code=='INVALID_FIND_REQUEST'
    new=FindInDocumentTool(document_ws.set_text('aa changed\n'))
    with pytest.raises(DocumentToolError) as exc:new.find(ID,'aa',cursor=cursor)
    assert exc.value.code=='DOCUMENT_VERSION_CHANGED'


@pytest.mark.parametrize('kind',['markdown','source','missing','no_hash'])
def test_integrity_failures_cannot_become_no_match(document_ws,kind):
    ws=document_ws
    repo=ws.set_text('needle')
    if kind=='markdown':ws.md.write_bytes(b'changed')
    if kind=='source':ws.source.write_bytes(b'changed')
    if kind=='missing':ws.md.unlink()
    if kind=='no_hash':
        ws.row['artifact_metadata']['markdown'].pop('sha256')
        ws.save()
        repo=LocalFileDocumentRepository(ws.settings)
    with pytest.raises(DocumentToolError) as exc:FindInDocumentTool(repo).find(ID,'missing')
    assert exc.value.code==('DOCUMENT_READ_FAILED' if kind=='missing' else 'DOCUMENT_INTEGRITY_FAILED')


def test_find_reads_target_once_does_not_make_evidence_and_nonoverlap(document_ws):
    repo=document_ws.set_text('aaaaaa')
    repo.get_markdown=Mock(wraps=repo.get_markdown)
    repo.create_evidence=Mock(side_effect=AssertionError('Find must not fabricate evidence'))
    tool=FindInDocumentTool(repo)
    repo.get_markdown.assert_not_called()
    result=tool.find(ID,'aaa')
    assert [m.start_column for m in result.matches]==[1,4]
    assert repo.get_markdown.call_count==1
    repo.create_evidence.assert_not_called()


def test_find_crlf_context_preserved_and_cursor_exact_last_page(document_ws):
    text='foo\r\nbar\r\nfoo\r\n'
    tool=FindInDocumentTool(document_ws.set_text(text))
    first=tool.find(ID,'foo',max_matches=1,context_lines=0)
    assert first.matches[0].context_text=='foo\r\n'
    last=tool.find(ID,'foo',max_matches=1,context_lines=0,cursor=first.next_cursor)
    assert not last.has_more and last.matches[0].start_line==3


def test_find_cli_and_safe_error(document_ws,monkeypatch,capsys):
    document_ws.set_text('foo foo\n')
    monkeypatch.setenv('RAG_PROJECT_ROOT',str(document_ws.root))
    main=runpy.run_path(str(ROOT/'tests/support/legacy_scripts/find_in_document.py'))['main']
    assert main(['--document-id',ID,'--query','foo','--max-matches','1','--json'])==0
    first=json.loads(capsys.readouterr().out)
    assert first['has_more']
    assert main(['--document-id',ID,'--query','foo','--cursor',json.dumps(first['next_cursor']),'--json'])==0
    assert len(json.loads(capsys.readouterr().out)['matches'])==1
    assert main(['--document-id',ID,'--query','foo','--cursor','../secret'])==1
    error=json.loads(capsys.readouterr().out)
    assert error['error']['code']=='INVALID_FIND_REQUEST' and 'secret' not in json.dumps(error)
