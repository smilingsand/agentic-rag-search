"""A4.1 offline contract, security and corruption checks without privileged links."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
from unittest.mock import Mock

from pydantic import ValidationError
import pytest

from agentic_rag.ingestion.registry import read_manifest, SourceRecord, ManifestError
from agentic_rag.classification.pipeline import read_manifest as legacy_read_manifest, PipelineError
from agentic_rag.repository import (LocalFileDocumentRepository, DocumentRepository, DocumentPosition,
                                   EvidenceReference, RepositoryError)
from agentic_rag.repository.paths import relative_asset

ROOT=Path(__file__).resolve().parents[2]
pytestmark=pytest.mark.usefixtures('offline_http')
ID='doc_00000000000000000001'


@pytest.fixture
def repo_ws(automation_workspace):
    ws=automation_workspace
    ws.source=ws.settings.source_web_dir/'Tangerine/pages/fixture.html'
    ws.source.write_bytes(b'<p>Source</p>')
    ws.md=ws.settings.output_dir/'docling/tangerine/pages/fixture.md'
    ws.md.write_bytes('# 标题\r\nData Add-on is $12.50.\r\nLast line'.encode('utf-8'))
    ws.docling=ws.md.with_suffix('.json')
    ws.docling.write_bytes(b'{"schema_name":"DoclingDocument"}')
    ws.row=dict(document_id=ID,source_path='pages/fixture.html',source_format='html',title='Fixture',
        source_project_path=ws.source.relative_to(ws.root).as_posix(),sha256=hashlib.sha256(ws.source.read_bytes()).hexdigest(),
        artifacts={'markdown':ws.md.relative_to(ws.root).as_posix(),'docling_json':ws.docling.relative_to(ws.root).as_posix()},
        artifact_metadata={k:{'sha256':hashlib.sha256(p.read_bytes()).hexdigest()} for k,p in [('markdown',ws.md),('docling_json',ws.docling)]})
    ws.save=lambda:ws.manifest.write_text(json.dumps([ws.row]),encoding='utf-8')
    ws.save()
    return ws


def test_lookup_lazy_full_content_json_and_integrity(repo_ws,monkeypatch):
    ws=repo_ws
    from agentic_rag.repository import local
    hasher=Mock(side_effect=AssertionError('No eager hash allowed'))
    monkeypatch.setattr(local,'file_sha256',hasher)
    repo=LocalFileDocumentRepository(ws.settings)
    assert isinstance(repo,DocumentRepository)
    record=repo.get_document(ID)
    assert record.classification_status=='missing' and record.classification_metadata is None
    assert record.document_reference.document_id==ID
    assert len(repo.list_documents())==1
    hasher.assert_not_called()
    monkeypatch.undo()
    text=repo.get_markdown(ID)
    assert text.text==ws.md.read_bytes().decode('utf-8') and text.line_count==3
    assert '\r\n' in text.text and text.markdown_integrity=='verified'
    assert json.loads(text.model_dump_json())['line_count']==3
    assert repo.verify_document(ID).status=='verified'
    assert repo.verify_document(ID,level='metadata').status=='metadata_only'


def test_legacy_registry_extraction_preserves_records_and_errors(repo_ws):
    assert read_manifest(repo_ws.settings)==legacy_read_manifest(repo_ws.settings)
    from agentic_rag.classification.pipeline import SourceRecord as OldSourceRecord
    assert OldSourceRecord is SourceRecord
    repo_ws.manifest.write_text('[]',encoding='utf-8')
    with pytest.raises(ManifestError,match='MANIFEST_INVALID'):read_manifest(repo_ws.settings)
    with pytest.raises(PipelineError) as exc:legacy_read_manifest(repo_ws.settings)
    assert exc.value.code=='MANIFEST_INVALID'


@pytest.mark.parametrize('invalid',['../.env','C:\\Windows\\win.ini','//server/share/file','\\\\server\\share\\file',
    'C:secrets','/etc/passwd','source-web/../.env','source-web\\Tangerine/pages/a.html',
    'source-web/Tangerine/pages/x.html:secret','source-web/Tangerine/pages/NUL.html',
    'source-web/Tangerine/pages/CON','output//docling/tangerine/pages/a.md',
    './source-web/Tangerine/pages/a.html','source-web/Tangerine/pages/a.html.',
    'source-web/Tangerine/pages/a.html ','source-web/Tangerine/pages/x\x00.html'])
def test_portable_path_attack_rejection(invalid):
    with pytest.raises(ValueError):relative_asset(invalid)


@pytest.mark.parametrize('field,value',[
    ('source_project_path','../.env'),('source_project_path','C:/Windows/a.html'),
    ('source_project_path','source-web/Tangerine/pages/other.html'),
    ('source_project_path','source-web/OtherDataset/pages/fixture.html'),
    ('source_path','pages/../.env'),('source_path','pages/fixture.exe'),
    ('source_format','txt'),('title',''),('document_id','../.env'),('sha256','not-a-hash')])
def test_bad_registry_registration_rejected(repo_ws,field,value):
    repo_ws.row[field]=value
    repo_ws.save()
    with pytest.raises(RepositoryError):LocalFileDocumentRepository(repo_ws.settings)


@pytest.mark.parametrize('raw',['../.env','output/docling/tangerine/pages/other.md','output/evaluation/private.md',
                              'output/docling/tangerine/pages/fixture.html','/tmp/fixture.md'])
def test_artifact_cannot_substitute_other_file(repo_ws,raw):
    repo_ws.row['artifacts']['markdown']=raw
    repo_ws.save()
    with pytest.raises(RepositoryError,match='registered asset'):LocalFileDocumentRepository(repo_ws.settings)


def test_duplicate_ids_rejected(repo_ws):
    repo_ws.manifest.write_text(json.dumps([repo_ws.row,repo_ws.row]),encoding='utf-8')
    with pytest.raises(RepositoryError) as exc:LocalFileDocumentRepository(repo_ws.settings)
    assert exc.value.code=='MANIFEST_INVALID'


@pytest.mark.parametrize('doc_id',['doc_ffffffffffffffffffff','../.env','C:/private/secrets',None,55,{}])
def test_unknown_ids_have_safe_structured_errors(repo_ws,doc_id):
    repo=LocalFileDocumentRepository(repo_ws.settings)
    with pytest.raises(RepositoryError) as exc:repo.get_markdown(doc_id)
    error=exc.value.to_dict()
    assert error['code']=='DOCUMENT_NOT_FOUND'
    assert str(repo_ws.root) not in json.dumps(error) and '.env' not in json.dumps(error)


@pytest.mark.parametrize('kind',['source','markdown','docling_json'])
def test_modified_asset_reports_separate_integrity(repo_ws,kind):
    ws=repo_ws
    repo=LocalFileDocumentRepository(ws.settings)
    path={'source':ws.source,'markdown':ws.md,'docling_json':ws.docling}[kind]
    path.write_bytes(path.read_bytes()+b' changed')
    assert repo.get_document(ID).document_reference.document_id==ID
    report=repo.verify_document(ID)
    assert report.status=='failed' and report.assets[kind].status=='mismatch'
    assert all(a.status=='verified' for k,a in report.assets.items() if k!=kind)
    if kind!='docling_json':
        with pytest.raises(RepositoryError) as exc:repo.get_markdown(ID)
        assert exc.value.code=='INTEGRITY_MISMATCH' and exc.value.detail.asset==kind
    else:
        assert repo.get_markdown(ID).markdown_integrity=='verified'


@pytest.mark.parametrize('kind,code',[('source','SOURCE_MISSING'),('markdown','MARKDOWN_MISSING'),('docling_json','ARTIFACT_MISSING')])
def test_missing_assets_metadata_still_available(repo_ws,kind,code):
    ws=repo_ws
    {'source':ws.source,'markdown':ws.md,'docling_json':ws.docling}[kind].unlink()
    repo=LocalFileDocumentRepository(ws.settings)
    assert repo.get_document(ID).artifact_availability[kind].status=='missing'
    report=repo.verify_document(ID)
    assert report.assets[kind].error_code==code and report.status=='failed'
    if kind!='docling_json':
        with pytest.raises(RepositoryError) as exc:repo.get_markdown(ID)
        assert exc.value.code==code


def test_no_authoritative_markdown_hash_is_explicit_and_cannot_make_evidence(repo_ws):
    ws=repo_ws
    ws.row['artifact_metadata']['markdown'].pop('sha256')
    ws.save()
    repo=LocalFileDocumentRepository(ws.settings)
    report=repo.verify_document(ID)
    assert report.status=='incomplete' and report.assets['source'].status=='verified'
    assert report.assets['markdown'].status=='not_available' and report.assets['markdown'].expected_sha256 is None
    assert repo.get_markdown(ID).markdown_integrity=='not_available'
    with pytest.raises(RepositoryError) as exc:repo.create_evidence(DocumentPosition(document_id=ID,start_line=1,end_line=1))
    assert exc.value.code=='CHECKSUM_NOT_AVAILABLE'


def test_unregistered_artifact_does_not_silently_find_filename(repo_ws):
    ws=repo_ws
    ws.row['artifacts']['markdown']=None
    ws.save()
    repo=LocalFileDocumentRepository(ws.settings)
    assert repo.get_document(ID).artifact_availability['markdown'].status=='not_registered'
    assert repo.verify_document(ID).status=='failed'
    with pytest.raises(RepositoryError) as exc:repo.get_markdown(ID)
    assert exc.value.code=='MARKDOWN_MISSING'


def test_optional_classification_invalid_not_fatal(repo_ws):
    path=repo_ws.settings.output_dir/f'classification/tangerine/{ID}.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"invalid":true}',encoding='utf-8')
    repo=LocalFileDocumentRepository(repo_ws.settings)
    assert repo.get_document(ID).classification_status=='invalid'
    assert repo.get_markdown(ID).markdown_integrity=='verified'


def test_real_a2_model_is_reused_and_serializable(repo_ws,model_payload):
    from agentic_rag.classification.classifier import classify_document
    from agentic_rag.classification.taxonomy import load_taxonomy
    from agentic_rag.classification.models import Classifier
    taxonomy=load_taxonomy(settings=repo_ws.settings)
    model_payload.update(document_id=ID,source_sha256=repo_ws.row['sha256'],taxonomy_version=taxonomy.version)
    from agentic_rag.classification.models import validate_classification
    payload={k:v for k,v in model_payload.items() if k!='selected_tag_ids'}
    payload['classification']={'selected_tag_ids':model_payload['selected_tag_ids']}
    result=validate_classification(payload,taxonomy,manifest_record=repo_ws.row)
    path=repo_ws.settings.output_dir/f'classification/tangerine/{ID}.json'
    path.parent.mkdir(parents=True)
    path.write_text(result.model_dump_json(),encoding='utf-8')
    record=LocalFileDocumentRepository(repo_ws.settings).get_document(ID)
    assert record.classification_status=='available'
    assert json.loads(record.model_dump_json())['classification_metadata']['document_id']==ID


@pytest.mark.parametrize('text,ranges',[('',[]),('one',[(1,1)]),('one\n',[(1,1)]),
    ('one\r\ntwo\r\n',[(1,1),(2,2),(1,2)]),('α\n\n尾行',[(1,1),(3,3),(1,3)])])
def test_stable_lines_first_last_empty_and_crlf(repo_ws,text,ranges):
    ws=repo_ws
    ws.md.write_bytes(text.encode('utf-8'))
    ws.row['artifact_metadata']['markdown']['sha256']=hashlib.sha256(ws.md.read_bytes()).hexdigest()
    ws.save()
    repo=LocalFileDocumentRepository(ws.settings)
    content=repo.get_markdown(ID)
    assert content.text==text and content.line_count==len(text.splitlines())
    for start,end in ranges:
        evidence=repo.create_evidence(DocumentPosition(document_id=ID,start_line=start,end_line=end))
        assert evidence.excerpt=='\n'.join(text.splitlines()[start-1:end])
        assert evidence.location_basis=='derived_markdown_lines'
        assert json.loads(evidence.model_dump_json())['position']['start_line']==start
    with pytest.raises(RepositoryError) as exc:repo.create_evidence(DocumentPosition(document_id=ID,start_line=len(text.splitlines())+1,end_line=len(text.splitlines())+1))
    assert exc.value.code=='INVALID_DOCUMENT_POSITION'


@pytest.mark.parametrize('start,end',[(0,1),(1,0),(2,1),(True,1),(1,1.5),(None,1)])
def test_invalid_position_model(start,end):
    with pytest.raises(ValidationError):DocumentPosition(document_id=ID,start_line=start,end_line=end)


def test_unsupported_sections_and_unverified_evidence_rejected(repo_ws):
    repo=LocalFileDocumentRepository(repo_ws.settings)
    position=DocumentPosition(document_id=ID,location_type='section',section_id='future-only')
    with pytest.raises(RepositoryError):repo.create_evidence(position)
    verified=repo.create_evidence(DocumentPosition(document_id=ID,start_line=1,end_line=1))
    with pytest.raises(ValidationError):EvidenceReference.model_validate(verified.model_dump())
    assert 'page' not in verified.model_dump()


def test_bypassed_position_models_revalidated_before_evidence(repo_ws):
    repo=LocalFileDocumentRepository(repo_ws.settings)
    position=DocumentPosition(document_id=ID,start_line=1,end_line=1)
    for bad in (position.model_copy(update={'start_line':-100}),position.model_copy(update={'end_line':1.5})):
        with pytest.raises(RepositoryError) as exc:repo.create_evidence(bad)
        assert exc.value.code=='INVALID_DOCUMENT_POSITION'


@pytest.mark.parametrize('data',[b'\xff invalid',b'contains\0NUL'])
def test_invalid_utf8_or_binary_content(repo_ws,data):
    ws=repo_ws
    ws.md.write_bytes(data)
    ws.row['artifact_metadata']['markdown']['sha256']=hashlib.sha256(data).hexdigest()
    ws.save()
    with pytest.raises(RepositoryError) as exc:LocalFileDocumentRepository(ws.settings).get_markdown(ID)
    assert exc.value.code=='DOCUMENT_READ_ERROR'


def test_bom_removed_as_encoding_marker_but_bytes_hash_preserved(repo_ws):
    data=b'\xef\xbb\xbfA\r\nB'
    repo_ws.md.write_bytes(data)
    repo_ws.row['artifact_metadata']['markdown']['sha256']=hashlib.sha256(data).hexdigest()
    repo_ws.save()
    content=LocalFileDocumentRepository(repo_ws.settings).get_markdown(ID)
    assert content.text=='A\r\nB' and content.artifact_sha256==hashlib.sha256(data).hexdigest()


def test_oversize_never_returns_partial_content(repo_ws):
    repo=LocalFileDocumentRepository(repo_ws.settings,max_markdown_bytes=3)
    with pytest.raises(RepositoryError) as exc:repo.get_markdown(ID)
    assert exc.value.code=='DOCUMENT_TOO_LARGE'


def test_nested_symlink_escape_decision_without_windows_privileges(repo_ws,monkeypatch):
    ws=repo_ws
    repo=LocalFileDocumentRepository(ws.settings)
    real_resolve=Path.resolve
    def resolve(path,*a,**kw):
        if path==ws.md:return ws.root/'unrelated.md'
        return real_resolve(path,*a,**kw)
    monkeypatch.setattr(Path,'resolve',resolve)
    with pytest.raises(RepositoryError) as exc:repo.get_markdown(ID)
    assert exc.value.code=='DOCUMENT_PATH_INVALID'
    assert repo.verify_document(ID).assets['markdown'].status=='path_invalid'


def test_nested_root_junction_not_trusted_on_initialization(repo_ws,monkeypatch):
    ws=repo_ws
    real_resolve=Path.resolve
    def resolve(path,*a,**kw):
        if path==ws.md or path==ws.md.parent.parent:return ws.root/'outside'/path.name
        return real_resolve(path,*a,**kw)
    monkeypatch.setattr(Path,'resolve',resolve)
    with pytest.raises(RepositoryError):LocalFileDocumentRepository(ws.settings)


def test_explicit_output_root_junction_is_allowed_without_link_privileges(repo_ws,monkeypatch):
    ws=repo_ws
    from agentic_rag.repository.paths import AssetPaths
    physical=ws.root.parent/'trusted-shared-output'
    original=Path.resolve
    def resolve(path,*a,**kw):
        if path==ws.settings.output_dir:return physical
        if path.is_relative_to(ws.settings.output_dir):return physical/path.relative_to(ws.settings.output_dir)
        return original(path,*a,**kw)
    monkeypatch.setattr(Path,'resolve',resolve)
    policy=AssetPaths(ws.settings)
    assert policy.resolve(ws.row['artifacts']['markdown'],'markdown',ID)==physical/'docling/tangerine/pages/fixture.md'


def test_no_body_read_at_initialization_or_metadata_lookup(repo_ws,monkeypatch):
    read_bytes=Path.read_bytes
    path_open=Path.open
    def guard(path,*a,**kw):
        if path==repo_ws.md:raise AssertionError('Eager Markdown body read')
        return path_open(path,*a,**kw)
    monkeypatch.setattr(Path,'open',guard)
    repo=LocalFileDocumentRepository(repo_ws.settings)
    repo.get_document(ID)
    repo.list_documents()
    repo.verify_document(ID,level='metadata')


def test_unreadable_asset_error_sanitized(repo_ws,monkeypatch):
    original=Path.open
    def open_path(path,*a,**kw):
        if path==repo_ws.md:raise PermissionError('secret absolute path in OS error')
        return original(path,*a,**kw)
    repo=LocalFileDocumentRepository(repo_ws.settings)
    monkeypatch.setattr(Path,'open',open_path)
    with pytest.raises(RepositoryError) as exc:repo.get_markdown(ID)
    assert exc.value.code=='DOCUMENT_READ_ERROR' and 'secret' not in json.dumps(exc.value.to_dict())
    assert repo.verify_document(ID).assets['markdown'].status=='unreadable'


def test_cli_offline_modes_exit_codes_and_json(repo_ws,capsys,monkeypatch):
    import socket
    monkeypatch.setattr(socket,'create_connection',Mock(side_effect=AssertionError('Network not allowed')))
    module=runpy.run_path(str(ROOT/'tests/support/legacy_scripts/verify_document_repository.py'))
    main=module['main']
    assert main(['--all','--json'])==0
    output=json.loads(capsys.readouterr().out)
    assert output['registered_documents']==output['checked_documents']==1
    assert main(['--document-id',ID,'--level','metadata'])==0
    assert 'MetadataOnly=1' in capsys.readouterr().out
    assert main(['--document-id','../.env','--json'])==1
    assert json.loads(capsys.readouterr().out)['error']['code']=='DOCUMENT_NOT_FOUND'
    repo_ws.md.unlink()
    assert main(['--all','--json'])==1
    assert json.loads(capsys.readouterr().out)['missing_documents']==1


def test_repository_import_does_not_import_backends_or_llm():
    code="import sys; import agentic_rag.repository; assert not any(n.startswith(('agentic_rag.llm','agentic_rag.retrieval','agentic_rag.indexing','psycopg')) for n in sys.modules)"
    result=subprocess.run([sys.executable,'-c',code],capture_output=True,text=True)
    assert result.returncode==0,result.stderr
