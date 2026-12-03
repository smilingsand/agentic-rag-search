"""Numeric stage timing only, with synthetic tools and Mock HTTP."""
import importlib.util
import json
from pathlib import Path
from time import perf_counter
import hashlib
import httpx
import pytest
from agentic_rag.query_timing import collect,stage,count,timed,metrics
from agentic_rag.query_debug import QueryDebug
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.agent.assembly import published_dispatcher
from tests.support.agent import mock_call
from test_search_presentation import query

class Clock:
    def __init__(self):self.value=0.0
    def __call__(self):return self.value


def test_nested_timings_same_label_not_double_counted_and_failure_kept():
    clock=Clock()
    with collect(True,clock=clock) as data:
        with stage('repository_validation_ms'):
            clock.value+=1
            with stage('repository_validation_ms'):clock.value+=2
            clock.value+=1
        with pytest.raises(ValueError):
            with stage('backend_search_ms'):
                clock.value+=2;raise ValueError('PRIVATE_ERROR')
        count('backend_round_trips',2);count('PRIVATE_KEY',4)
    result=data.metrics()
    assert result['repository_validation_ms']==4000 and result['backend_search_ms']==2000
    assert result['backend_round_trips']==2 and 'PRIVATE' not in json.dumps(result)
    assert metrics()=={}


def test_disabled_instrumentation_does_not_read_clock_or_change_result(tmp_path):
    def bad_clock():raise AssertionError('Disabled timing read the clock')
    @timed('asset_read_ms','asset_read_count')
    def value():return 'PRIVATE_VALUE'
    with collect(False,clock=bad_clock):
        assert value()=='PRIVATE_VALUE';assert metrics()=={}
    assert list(tmp_path.iterdir())==[]


@pytest.mark.parametrize('failure',[False,True])
def test_dispatcher_stage_metadata_and_mock_http_counts(tmp_path,monkeypatch,failure):
    def denied(*a,**k):raise AssertionError('Real HTTP forbidden')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',denied)
    app=query(5,0);app.debug=QueryDebug(True,root=tmp_path)
    adapter=M3AOpenSearch.__new__(M3AOpenSearch)
    adapter.http=httpx.Client(transport=httpx.MockTransport(lambda r:httpx.Response(500 if failure else 200,json={'PRIVATE_BODY':'not logged'})),trust_env=False)
    original=app.search_tool.provider.search
    def backend(*a,**k):
        count('backend_search_calls')
        with stage('backend_search_ms'):
            adapter._send('GET','http://example.test/check')
            adapter._send('POST','http://example.test/search')
        return original(*a,**k)
    monkeypatch.setattr(app.search_tool.provider,'search',backend)
    monkeypatch.setattr(app.repository,'validate_access',timed('repository_validation_ms')(app.repository.validate_access))
    try:result=published_dispatcher(app).dispatch(mock_call('search_documents',dict(query='needle'),'s'))
    finally:adapter.http.close()
    events=[json.loads(p.read_text(encoding='utf-8')) for p in tmp_path.rglob('event_*.json')]
    assert len(events)==1
    event=events[0]
    assert event['backend_round_trips']==(1 if failure else 2) and event['backend_search_calls']==1
    assert all(type(event[k]) is int and event[k]>=0 for k in ['dispatcher_ms','backend_search_ms','repository_validation_ms','reference_validation_ms','response_build_ms'])
    assert event['diagnostic_id'].startswith('a52-') and event['run_id'].startswith('run_')
    assert 'PRIVATE' not in json.dumps(event) and 'example.test' not in json.dumps(event)
    assert (result.status=='success') is not failure


def probe_module():
    spec=importlib.util.spec_from_file_location('profile_search_storage',Path(__file__).resolve().parents[2]/'scripts/profile_search_storage.py')
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module);return module


def test_local_probe_reads_only_bounded_synthetic_files(tmp_path,capsys,monkeypatch):
    root=tmp_path/'assets';root.mkdir()
    for i in range(4):(root/str(i)).write_bytes(b'PRIVATE_DOCUMENT')
    cfg=tmp_path/'query.json';cfg.write_text(json.dumps(dict(asset_root=str(root))),encoding='utf-8')
    before={p.name:(hashlib.sha256(p.read_bytes()).hexdigest(),p.stat().st_mtime_ns) for p in root.iterdir()}
    module=probe_module()
    assert module.main(['--config',str(cfg),'--max-files','2','--max-bytes','32'])==0
    output=capsys.readouterr().out;data=json.loads(output)
    assert data['files_read']==2 and data['metrics']['asset_read_bytes']==32
    assert data['mode']=='local_asset_primitives_not_publication_authorization'
    assert 'PRIVATE' not in output and str(root) not in output
    assert before=={p.name:(hashlib.sha256(p.read_bytes()).hexdigest(),p.stat().st_mtime_ns) for p in root.iterdir()}


def test_extractor_preserves_only_numeric_stage_fields(tmp_path):
    from test_debug_run_layout import extractor
    diag='a52-'+'1'*32;rid='run_20261111T010000_'+'2'*32
    folder=tmp_path/'user_synthetic'/rid/'platform';folder.mkdir(parents=True)
    (folder/'event_0001.json').write_text(json.dumps(dict(diagnostic_id=diag,run_id=rid,
        action='search_documents',backend_search_ms=3,backend_round_trips=4,provider_ms='PRIVATE_KEY',PRIVATE_BODY='private')),encoding='utf-8')
    data=extractor().inspect_run(tmp_path,diag);event=data['runs'][0]['events'][0]
    assert event['backend_search_ms']==3 and event['backend_round_trips']==4 and event['provider_ms'] is None
    assert 'PRIVATE' not in json.dumps(data)
