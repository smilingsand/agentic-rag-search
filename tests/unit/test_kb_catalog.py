"""Shared catalog and CLI wiring over synthetic QueryApplication contracts only."""
from pathlib import Path
from io import StringIO
from types import SimpleNamespace as NS
import json
import sys
import httpx
import pytest
from agentic_rag.kb_catalog import load_catalog,resolve_kb_config,CatalogError,PROJECT_ROOT
from agentic_rag.query_cli import read_query_config,open_application as REAL_OPEN
from agentic_rag.web.service import WebQueryService,QueryWebError
from agentic_rag.__main__ import main
from unittest.mock import patch

# Importing the Web module constructs its default app; do not discover the real
# Registry at test collection, before fixture isolation has been installed.
with patch('agentic_rag.kb_catalog._default_published_catalog', return_value={}):
    from test_m6_user_presentation import FixtureQuery,Factory


class Snapshot(NS):
    def model_dump(self,**kwargs):return vars(self)


class SyntheticQuery(FixtureQuery):
    def status(self):return Snapshot(kb_id='c',state='active' if self.repository.active else 'closed',expires_at=9999999999999999,revision=0)
    def renew(self,**kwargs):return self.status()


@pytest.fixture
def configured(tmp_path,monkeypatch):
    monkeypatch.setattr('agentic_rag.kb_catalog._default_published_catalog',lambda: {})
    monkeypatch.setattr('agentic_rag.config.configuration_root',lambda:tmp_path)
    monkeypatch.delenv('RAG_KB_CATALOG',raising=False)
    (tmp_path/'.env').write_text('RAG_KB_CATALOG='+str(tmp_path/'catalog.json')+'\nRAG_AGENT_ENABLE_REMOTE=False\nDEBUG=False\n')
    (tmp_path/'configs').mkdir()
    (tmp_path/'configs/agent.yaml').write_bytes((PROJECT_ROOT/'configs/agent.yaml').read_bytes())
    query=tmp_path/'query.json'
    pins=dict(kb_id='c',publication_id='p1',generation_id='g1',namespace='synthetic',url='http://127.0.0.1:9210',cluster_uuid='synthetic',index_uuid='synthetic',manifest_sha256='a'*64)
    query.write_text(json.dumps(dict(registry_path='never-open.sqlite3',asset_root='never-open-assets',publication=pins)))
    catalog=tmp_path/'catalog.json'
    catalog.write_text(json.dumps({'knowledge_bases':[dict(kb_id='c',name='Synthetic',query_config=str(query))]}))
    opened=[]
    def open_app(path,**kwargs):
        assert read_query_config(path,expected_kb_id=kwargs.get('expected_kb_id'))['publication']==pins
        app=SyntheticQuery();opened.append((Path(path),kwargs,app));return app
    monkeypatch.setattr('agentic_rag.query_cli.open_application',open_app)
    def forbidden(*a,**kw):raise AssertionError('No network/model/storage admission')
    monkeypatch.setattr(httpx.HTTPTransport,'handle_request',forbidden)
    monkeypatch.setattr('agentic_rag.llm.providers.DeepSeekAdapter',forbidden)
    monkeypatch.setattr('agentic_rag.query_cli.Registry',forbidden)
    return NS(root=tmp_path,query=query,catalog=catalog,pins=pins,opened=opened)


def test_shared_dotenv_catalog_and_web_resolution(configured):
    ws=configured
    assert resolve_kb_config('c')==ws.query
    service=WebQueryService.from_config()
    assert service.catalog==load_catalog()
    assert service.knowledge_bases()==[dict(kb_id='c',name='Synthetic')]
    owner,data=service.request(None,'select',{'kb_id':'c'})
    assert ws.opened[0][0]==ws.query and ws.opened[0][1]['expected_kb_id']=='c'
    service.close_all()
    assert ws.opened[0][2].status().state=='closed'


def test_process_catalog_override_and_cwd_independence(configured,monkeypatch):
    ws=configured
    other=ws.root/'other.json';other.write_text('{"knowledge_bases":[]}')
    monkeypatch.setenv('RAG_KB_CATALOG',str(other))
    assert load_catalog()=={} and WebQueryService.from_config().catalog=={}
    monkeypatch.setenv('RAG_KB_CATALOG',ws.catalog.relative_to(PROJECT_ROOT).as_posix())
    monkeypatch.chdir(ws.root)
    assert resolve_kb_config('c')==ws.query


def test_query_kb_json_lines_and_admin_config_compatibility(configured,monkeypatch):
    for target in [['--kb','c'],['--config',str(configured.query)]]:
        output=StringIO()
        rows=[dict(action='search',query='needle',top_k=1),dict(action='read',document_id='generic-id',max_lines=1),
            dict(action='find',document_id='generic-id',query='needle',max_matches=1),dict(action='status'),
            dict(action='renew',expected_revision=0,ttl_seconds=60),dict(action='close')]
        monkeypatch.setattr(sys,'stdin',StringIO('\n'.join(json.dumps(row) for row in rows)+'\n'))
        monkeypatch.setattr(sys,'stdout',output)
        assert main(['query',*target,'--ttl-seconds','120'])==0,output.getvalue()
        replies=[json.loads(line) for line in output.getvalue().splitlines()]
        assert len(replies)==7 and all(r['ok'] for r in replies)
        assert replies[1]['data']['total']==1 and replies[2]['data']['text']
        assert configured.opened[-1][2].status().state=='closed'
        assert configured.opened[-1][1].get('expected_kb_id')==('c' if target[0]=='--kb' else None)


def test_ask_kb_uses_shared_query_and_native_agent(configured,monkeypatch):
    factory=Factory();output=StringIO()
    monkeypatch.setattr('agentic_rag.research_cli.remote_provider_factory',lambda:factory)
    monkeypatch.setattr(sys,'stdout',output)
    assert main(['ask','--kb','c','--question','Explain','--output','json'])==0,output.getvalue()
    result=json.loads(output.getvalue())
    assert result['status']=='completed' and result['presentation_status']=='success'
    assert configured.opened[0][0]==configured.query and configured.opened[0][1]['expected_kb_id']=='c'
    assert configured.opened[0][2].status().state=='closed' and factory.calls==2


@pytest.mark.parametrize('command',['ask','query'])
def test_unknown_kb_rejects_before_model_and_session(configured,monkeypatch,command):
    def forbidden():raise AssertionError('Unknown KB must precede provider gate')
    monkeypatch.setattr('agentic_rag.research_cli.remote_provider_factory',forbidden)
    output=StringIO();monkeypatch.setattr(sys,'stdout',output)
    args=[command,'--kb','unknown']+(['--question','Explain','--output','json'] if command=='ask' else [])
    assert main(args)==1
    assert 'KB_NOT_AVAILABLE' in output.getvalue() and not configured.opened


@pytest.mark.parametrize('problem',['duplicate','traversal','outside','extra','duplicate_json'])
def test_untrusted_catalog_fails_closed(configured,problem):
    ws=configured
    row=dict(kb_id='c',name='Synthetic',query_config=str(ws.query))
    data={'knowledge_bases':[row]}
    if problem=='duplicate':data['knowledge_bases'].append(row.copy())
    if problem=='traversal':row['query_config']='../untrusted.json'
    if problem=='outside':row['query_config']=str(PROJECT_ROOT.parent/'untrusted.json')
    if problem=='extra':row['publication_id']='caller-cannot-supply-pins'
    ws.catalog.write_text(json.dumps(data) if problem!='duplicate_json' else '{"knowledge_bases":[],"knowledge_bases":[]}')
    with pytest.raises(CatalogError) as error:load_catalog()
    assert str(error.value)=='CATALOG_UNAVAILABLE'
    assert WebQueryService.from_config().catalog=={} and not ws.opened


@pytest.mark.parametrize('problem',['missing','wrong_kb','wrong_schema'])
def test_query_preflight_rejects_before_admission(configured,problem):
    ws=configured
    if problem=='missing':ws.query.unlink()
    else:
        data=json.loads(ws.query.read_text())
        if problem=='wrong_kb':data['publication']['kb_id']='other'
        else:data['publication']['physical_index']='not-allowed'
        ws.query.write_text(json.dumps(data))
    with pytest.raises(CatalogError) as error:resolve_kb_config('c')
    assert error.value.code=='KB_CONFIGURATION_UNAVAILABLE'
    service=WebQueryService.from_config()
    with pytest.raises(QueryWebError):service.request(None,'select',dict(kb_id='c'))
    assert not ws.opened


@pytest.mark.parametrize('command',['ask','query'])
@pytest.mark.parametrize('target',[[],['--kb','c','--config','x']])
def test_target_is_explicit_and_exclusive(configured,command,target):
    with pytest.raises(SystemExit) as error:main([command,*target]+(['--question','x'] if command=='ask' else []))
    assert error.value.code==2 and not configured.opened


@pytest.mark.parametrize('field',['publication_id','generation_id','manifest_sha256'])
def test_catalog_hands_exact_pins_to_verified_admission_and_keeps_rejection(configured,monkeypatch,field):
    import agentic_rag.query_cli as cli
    # The authoritative backend is mocked; this checks the admission wiring,
    # not a new M2/OpenSearch acceptance claim.
    data=json.loads(configured.query.read_text());data['publication'][field]='forged'
    configured.query.write_text(json.dumps(data))
    path=resolve_kb_config('c')
    captured=[]
    monkeypatch.setattr(cli,'Registry',lambda path:object())
    monkeypatch.setattr(cli,'AssetStore',lambda path:object())
    def reject(registry,store,**pins):
        captured.append(pins)
        raise ValueError('Synthetic authoritative publication mismatch')
    monkeypatch.setattr(cli.SessionService,'for_verified_publication',reject)
    def forbidden(*a,**kw):raise AssertionError('No Session after rejected publication')
    monkeypatch.setattr(cli.QueryApplication,'open',forbidden)
    with pytest.raises(ValueError):REAL_OPEN(path,ttl_seconds=60,expected_kb_id='c')
    assert captured==[data['publication']]


def test_inline_stable_config_remains_allowlisted(configured):
    config = dict(registry_path='kb/registry.sqlite3', asset_root='kb',
        publication=dict(kb_id='c', namespace='synthetic', url='http://127.0.0.1:9210', cluster_uuid='synthetic'))
    configured.catalog.write_text(json.dumps({'knowledge_bases': [dict(kb_id='c', name='Synthetic', query_config=config)]}))
    assert resolve_kb_config('c') == config
    assert WebQueryService.from_config().knowledge_bases() == [dict(kb_id='c', name='Synthetic')]
    with pytest.raises(CatalogError):
        resolve_kb_config('other')
    config['publication']['kb_id'] = 'other'
    configured.catalog.write_text(json.dumps({'knowledge_bases': [dict(kb_id='c', name='Synthetic', query_config=config)]}))
    with pytest.raises(CatalogError):
        resolve_kb_config('c')


@pytest.mark.parametrize('selection', ['default', 'env', 'explicit', 'custom'])
def test_explicit_catalog_and_empty_default_discovery(configured, monkeypatch, selection):
    import sqlite3
    import agentic_rag.kb_catalog as catalog
    monkeypatch.setattr(catalog, 'DEFAULT_CATALOG', configured.catalog)
    monkeypatch.setattr('agentic_rag.kb_catalog.runtime_value', lambda key: None)
    if selection == 'env':
        monkeypatch.setattr(catalog, 'runtime_value', lambda key: str(configured.catalog))
    path = configured.catalog if selection == 'explicit' else None
    if selection == 'custom':
        path = configured.root / 'custom.json'
        path.write_bytes(configured.catalog.read_bytes())
    def forbidden(*args, **kwargs):
        raise AssertionError('Catalog must never inspect a Registry')
    monkeypatch.setattr(sqlite3, 'connect', forbidden)
    # The default mode can discover published KBs; model an empty default store.
    monkeypatch.setattr(catalog, '_default_published_catalog', lambda: {})
    assert set(catalog.load_catalog(path)) == {'c'}
    with pytest.raises(CatalogError) as error:
        resolve_kb_config('KB_C_02', catalog=catalog.load_catalog(path))
    assert error.value.code == 'KB_NOT_AVAILABLE'
    target = path or configured.catalog
    data = json.loads(target.read_text())
    added = dict(kb_id='KB_C_02', name='Manual KB', query_config=dict(
        registry_path='never-open.sqlite3', asset_root='never-open-assets',
        publication=dict(kb_id='KB_C_02', namespace='synthetic',
                         url='http://127.0.0.1:9210', cluster_uuid='synthetic')))
    data['knowledge_bases'].append(added)
    target.write_text(json.dumps(data))
    result = catalog.load_catalog(path)
    assert set(result) == {'c', 'KB_C_02'}
    assert resolve_kb_config('KB_C_02', catalog=result) == added['query_config']
    assert WebQueryService(result).knowledge_bases() == [
        dict(kb_id='c', name='Synthetic'), dict(kb_id='KB_C_02', name='Manual KB')]
