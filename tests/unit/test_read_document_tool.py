"""Whole-line Read, real sections, checked evidence and output budgets."""
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from agentic_rag.repository import LocalFileDocumentRepository,RepositoryError
from agentic_rag.tools.document_models import DocumentToolLimits,ReadRequest
from agentic_rag.tools.document_errors import DocumentToolError
from agentic_rag.tools.read import ReadDocumentTool
from test_document_repository import repo_ws,ID

ROOT=Path(__file__).resolve().parents[2]
pytestmark=pytest.mark.usefixtures('offline_http')


@pytest.fixture
def document_ws(repo_ws):
    ws=repo_ws
    def set_text(text):
        ws.md.write_bytes(text.encode('utf-8'))
        ws.row['artifact_metadata']['markdown']['sha256']=hashlib.sha256(ws.md.read_bytes()).hexdigest()
        ws.save()
        return LocalFileDocumentRepository(ws.settings)
    ws.set_text=set_text
    return ws


@pytest.mark.parametrize('text',['','one','one\n','one\r\ntwo\r\n','α\n\n尾行','\n','one\u2028two'])
def test_full_lines_empty_and_exact_line_endings(document_ws,text):
    repo=document_ws.set_text(text)
    tool=ReadDocumentTool(repo)
    full=tool.read(ID,mode='full')
    assert full.text==text and full.total_lines==len(text.splitlines()) and full.total_chars==len(text)
    assert not full.has_more
    assert json.loads(full.model_dump_json())['text']==text
    if text:
        assert full.evidence.excerpt=='\n'.join(text.splitlines())
        assert full.evidence.position.end_line==len(text.splitlines())
    else:assert full.evidence is None and full.start_line is None
    first=tool.read(ID,max_lines=1)
    assert first.text==''.join(text.splitlines(keepends=True)[:1])


def test_continuous_pagination_has_no_gaps_or_duplicates(document_ws):
    text=''.join(f'line{i}\r\n' for i in range(1,18))
    tool=ReadDocumentTool(document_ws.set_text(text),limits=DocumentToolLimits(max_lines_per_call=3,max_chars_per_call=25))
    payload={'document_id':ID,'mode':'lines'}
    returned=[]
    expected_start=1
    while payload:
        response=tool.execute(payload)
        assert response.start_line==expected_start
        assert response.output_chars<=25 and response.end_line-response.start_line+1<=3
        returned.append(response.text)
        expected_start=response.end_line+1
        if response.has_more:
            assert response.next_start_line==expected_start
            assert response.continuation.expected_sha256==response.artifact_sha256
        payload=response.continuation
    assert ''.join(returned)==text and expected_start==18


def test_requested_interval_and_character_budget_are_complete_lines(document_ws):
    tool=ReadDocumentTool(document_ws.set_text('a\nb\nc\nd\n'),limits=DocumentToolLimits(max_chars_per_call=6))
    result=tool.read(ID,start_line=2,stop_line=3,max_lines=2)
    assert result.text=='b\n' and result.end_line==2 and result.has_more
    last=tool.execute(result.continuation)
    assert last.text=='c\n' and not last.has_more
    assert result.output_chars==len(result.text)+len(result.evidence.excerpt)


@pytest.mark.parametrize('options',[
    {'start_line':0},{'start_line':True},{'start_line':'1'},{'start_line':1.5},
    {'max_lines':0},{'max_lines':True},{'max_lines':101},{'stop_line':1,'start_line':2},
    {'mode':'unknown'},{'mode':'full','start_line':1},{'mode':'overview','max_lines':2},
    {'mode':'lines','heading_offset':0},{'mode':'section'},{'section_id':'fake'},
    {'path':'../.env'},{'index':'any'},{'mode':'overview','max_headings':51},
    {'mode':'overview','max_headings':True},{'expected_sha256':'not-a-checksum'}])
def test_request_schema_limits_and_conflicts(document_ws,options):
    tool=ReadDocumentTool(document_ws.set_text('text'))
    with pytest.raises(DocumentToolError) as exc:tool.execute(dict(document_id=ID,**options))
    assert exc.value.code=='INVALID_READ_REQUEST'


@pytest.mark.parametrize('doc_id',['../.env','C:/private','doc_ffffffffffffffffffff'])
def test_bad_or_unknown_id(document_ws,doc_id):
    tool=ReadDocumentTool(document_ws.set_text('text'))
    with pytest.raises(DocumentToolError) as exc:tool.read(doc_id)
    assert exc.value.code==('DOCUMENT_NOT_FOUND' if doc_id.startswith('doc_') else 'INVALID_READ_REQUEST')
    assert str(document_ws.root) not in json.dumps(exc.value.to_dict())


@pytest.mark.parametrize('text,start',[('',2),('one',2),('one\ntwo',3)])
def test_out_of_range_is_explicit(document_ws,text,start):
    tool=ReadDocumentTool(document_ws.set_text(text))
    with pytest.raises(DocumentToolError) as exc:tool.read(ID,start_line=start)
    assert exc.value.code=='INVALID_DOCUMENT_POSITION'


def test_full_never_partially_returns_and_long_line_errors(document_ws):
    repo=document_ws.set_text('abcdefghij\nshort\n')
    tool=ReadDocumentTool(repo,limits=DocumentToolLimits(max_chars_per_call=10))
    for mode in ('lines','full'):
        with pytest.raises(DocumentToolError) as exc:tool.read(ID,mode=mode)
        assert exc.value.code=='READ_OUTPUT_LIMIT_EXCEEDED'
    tool=ReadDocumentTool(repo,limits=DocumentToolLimits(max_lines_per_call=1))
    with pytest.raises(DocumentToolError):tool.read(ID,mode='full')


def test_real_atx_sections_hierarchy_duplicates_and_fences(document_ws):
    text='# Root\nintro\n## Same\na\n### Child\nb\n## Same\nc\n```md\n# fake\n```\n~~~\n## fake too\n~~~\n    # indented code\n**bold**\n- # list\n####### invalid\nno atx\n## Last ##\nz\n'
    tool=ReadDocumentTool(document_ws.set_text(text))
    overview=tool.read(ID,mode='overview')
    assert [(h.title,h.start_line,h.end_line) for h in overview.headings]==[
        ('Root',1,21),('Same',3,6),('Child',5,6),('Same',7,19),('Last',20,21)]
    first,second=[h for h in overview.headings if h.title=='Same']
    assert first.section_id!=second.section_id
    result=tool.read(ID,mode='section',section_id=first.section_id)
    assert result.start_line==3 and result.end_line==6 and result.section_complete
    assert result.evidence.position.location_type=='line_range'
    assert result.text==''.join(text.splitlines(keepends=True)[2:6])


def test_fence_lengths_and_nonclosing_marker(document_ws):
    text='````text\n```\n# fake\n~~~~\n# still fake\n````\n   ## Real\n'
    overview=ReadDocumentTool(document_ws.set_text(text)).read(ID,mode='overview')
    assert [(h.title,h.start_line) for h in overview.headings]==[('Real',7)]


def test_overview_heading_count_and_character_pagination(document_ws):
    tool=ReadDocumentTool(document_ws.set_text('# aa\n## bb\n### cc\n'),
        limits=DocumentToolLimits(max_headings_per_call=2,max_chars_per_call=3))
    first=tool.read(ID,mode='overview')
    assert first.total_headings==3 and first.has_sections and len(first.headings)==1 and first.has_more
    pages=[first]
    while pages[-1].has_more:pages.append(tool.execute(pages[-1].continuation))
    assert [h.title for p in pages for h in p.headings]==['aa','bb','cc']
    assert all(p.output_chars<=3 for p in pages)
    with pytest.raises(DocumentToolError):tool.read(ID,mode='overview',heading_offset=4)
    assert tool.read(ID,mode='overview',heading_offset=3).headings==[]


def test_single_heading_over_budget_and_no_headings(document_ws):
    tool=ReadDocumentTool(document_ws.set_text('# Very long title\n'),limits=DocumentToolLimits(max_chars_per_call=3))
    with pytest.raises(DocumentToolError) as exc:tool.read(ID,mode='overview')
    assert exc.value.code=='READ_OUTPUT_LIMIT_EXCEEDED'
    overview=ReadDocumentTool(document_ws.set_text('plain\nnot a heading')).read(ID,mode='overview')
    assert overview.headings==[] and not overview.has_sections


def test_large_section_reports_full_range_and_continues_with_lines(document_ws):
    text='# Root\n1\n2\n3\n# Next\n4\n'
    tool=ReadDocumentTool(document_ws.set_text(text),limits=DocumentToolLimits(max_lines_per_call=2))
    section=tool.read(ID,mode='overview').headings[0]
    result=tool.read(ID,mode='section',section_id=section.section_id)
    assert result.section.start_line==1 and result.section.end_line==4
    assert result.has_more and not result.section_complete and result.end_line==2
    last=tool.execute(result.continuation)
    assert last.start_line==3 and last.end_line==4 and not last.has_more
    assert result.text+last.text==''.join(text.splitlines(keepends=True)[:4])


def test_unknown_and_version_bound_sections_and_continuations(document_ws):
    repo=document_ws.set_text('# A\nbody\n')
    tool=ReadDocumentTool(repo)
    overview=tool.read(ID,mode='overview')
    with pytest.raises(DocumentToolError) as exc:tool.read(ID,mode='section',section_id=overview.artifact_sha256+':heading-line-2')
    assert exc.value.code=='SECTION_NOT_FOUND'
    with pytest.raises(DocumentToolError):tool.read(ID,mode='section',section_id='made-up')
    new=ReadDocumentTool(document_ws.set_text('# B\nbody\n'))
    with pytest.raises(DocumentToolError) as exc:new.read(ID,mode='section',section_id=overview.headings[0].section_id)
    assert exc.value.code=='DOCUMENT_VERSION_CHANGED'
    with pytest.raises(DocumentToolError) as exc:new.read(ID,expected_sha256=overview.artifact_sha256)
    assert exc.value.code=='DOCUMENT_VERSION_CHANGED'


@pytest.mark.parametrize('kind',['markdown','source','missing','no_hash'])
def test_corrupt_or_missing_document_does_not_become_valid_read(document_ws,kind):
    ws=document_ws
    repo=ws.set_text('data')
    if kind=='markdown':ws.md.write_bytes(b'changed')
    if kind=='source':ws.source.write_bytes(b'changed')
    if kind=='missing':ws.md.unlink()
    if kind=='no_hash':
        ws.row['artifact_metadata']['markdown'].pop('sha256')
        ws.save()
        repo=LocalFileDocumentRepository(ws.settings)
    with pytest.raises(DocumentToolError) as exc:ReadDocumentTool(repo).read(ID)
    assert exc.value.code==('DOCUMENT_READ_FAILED' if kind=='missing' else 'DOCUMENT_INTEGRITY_FAILED')


def test_cross_read_version_changes_cannot_attach_wrong_evidence(document_ws):
    repo=document_ws.set_text('original')
    old=repo.get_markdown
    repo.get_markdown=Mock(side_effect=[old(ID),document_ws.set_text('new version').get_markdown(ID)])
    with pytest.raises(DocumentToolError) as exc:ReadDocumentTool(repo).read(ID)
    assert exc.value.code=='DOCUMENT_VERSION_CHANGED'


def test_no_eager_loading_and_overview_does_not_create_evidence(document_ws):
    repo=document_ws.set_text('# A\n')
    repo.get_markdown=Mock(wraps=repo.get_markdown)
    repo.create_evidence=Mock(wraps=repo.create_evidence)
    tool=ReadDocumentTool(repo)
    repo.get_markdown.assert_not_called()
    tool.read(ID,mode='overview')
    assert repo.get_markdown.call_count==1
    repo.create_evidence.assert_not_called()


def test_read_cli(document_ws,monkeypatch,capsys):
    document_ws.set_text('# title\nbody\n')
    monkeypatch.setenv('RAG_PROJECT_ROOT',str(document_ws.root))
    main=runpy.run_path(str(ROOT/'tests/support/legacy_scripts/read_document.py'))['main']
    assert main(['--document-id',ID,'--mode','overview','--json'])==0
    assert json.loads(capsys.readouterr().out)['headings'][0]['title']=='title'
    assert main(['--document-id',ID,'--mode','full'])==0
    assert '# title\nbody' in capsys.readouterr().out
    assert main(['--document-id',ID,'--mode','lines','--start-line','999','--json'])==1
    assert json.loads(capsys.readouterr().out)['error']['code']=='INVALID_DOCUMENT_POSITION'


def test_read_find_imports_are_backend_and_llm_independent():
    code="import sys; from agentic_rag.tools.read import ReadDocumentTool; from agentic_rag.tools.find import FindInDocumentTool; assert not any(n.startswith(('httpx','psycopg','agentic_rag.llm','agentic_rag.retrieval','agentic_rag.indexing')) for n in sys.modules)"
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
