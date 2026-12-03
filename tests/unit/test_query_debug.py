"""DEBUG flag, strict projection, default-off and reused writer regression."""
import json
from types import SimpleNamespace as NS
import pytest
from agentic_rag.config import ConfigurationError
from agentic_rag.query_debug import QueryDebug,debug_enabled
from agentic_rag.query import QueryApplication

@pytest.mark.parametrize('value,expected',[(None,False),('',False),('False',False),('false',False),('OFF',False),(' Off ',False),('True',True),('true',True),('ON',True),(' on ',True)])
def test_flag(value,expected,monkeypatch,tmp_path):
    monkeypatch.setattr("agentic_rag.config.configuration_root",lambda:tmp_path)
    monkeypatch.delenv('DEBUG',raising=False)
    assert debug_enabled(value)==expected

@pytest.mark.parametrize('value',['yes','1','bogus','PRIVATE_VALUE'])
def test_bad_flag_never_echoes_value(value):
    with pytest.raises(ConfigurationError) as error:debug_enabled(value)
    assert value not in str(error.value)

def test_false_creates_no_files_even_faults(tmp_path,monkeypatch):
    monkeypatch.setenv('DEBUG','False')
    observer=QueryDebug(debug_enabled(),root=tmp_path)
    assert observer.observe('read',lambda:NS(text='PRIVATE_DOCUMENT',start_line=1,end_line=2,output_chars=16)).start_line==1
    def failure():raise ValueError('PRIVATE_API_KEY')
    with pytest.raises(ValueError):observer.observe('find',failure,payload={'query':'PRIVATE_USER_QUERY'})
    observer.record_tool('agent_tool','ok',raw='PRIVATE_RAW',token='PRIVATE_LEASE')
    assert list(tmp_path.iterdir())==[]

def test_true_writer_only_fixed_categories_and_counts(tmp_path,monkeypatch):
    monkeypatch.setenv('DEBUG','On')
    observer=QueryDebug(debug_enabled(),root=tmp_path)
    result=NS(text='PRIVATE_FULL_DOCUMENT',source_path=r'C:\PRIVATE_PATH\file',start_line=1,end_line=3,output_chars=20,matches=[object()],has_more=True)
    assert observer.observe('find',lambda:result,payload={'query':'PRIVATE_USER_QUESTION','api_key':'PRIVATE_KEY','token':'PRIVATE_TOKEN'}) is result
    observer.record_tool('read_document','ok',tool_calls=1,raw='PRIVATE_RAW',source_path='PRIVATE_PATH',api_key='PRIVATE_KEY',lease_token='PRIVATE_LEASE')
    def failure():raise RuntimeError('PRIVATE_MESSAGE')
    with pytest.raises(RuntimeError):observer.observe('search',failure)
    observer.record_tool(['PRIVATE_ACTION'],'ok',error_type=['PRIVATE_EXCEPTION'])
    files=list(tmp_path.rglob('event_*.json'))
    assert len(files)==4
    raw=''.join(p.read_text(encoding='utf-8') for p in files)
    assert 'PRIVATE' not in raw and 'lease' not in raw and 'api_key' not in raw and 'source_path' not in raw
    events=[json.loads(p.read_text(encoding='utf-8')) for p in files]
    assert any(e.get('match_count')==1 and e.get('start_line')==1 for e in events)
    assert any(e['outcome']=='failed' and e['error_type']=='Exception' for e in events)
    assert observer._trace.config.capture_requests is False and observer._trace.config.capture_responses is False

def test_query_application_uses_observer_without_changing_result():
    calls=[]
    app=QueryApplication.__new__(QueryApplication)
    app.debug=NS(observe=lambda action,operation,**kwargs:(calls.append(action),operation())[1])
    app._execute=lambda payload:payload
    request={'action':'search','query':'PRIVATE'}
    assert app.execute(request) is request and calls==['search']

def test_invalid_flag_before_session_creation(monkeypatch):
    monkeypatch.setenv('DEBUG','not-valid')
    with pytest.raises(ConfigurationError):QueryApplication.open(object(),kb_id='synthetic')
