"""Input mistakes keep a Web session open; faults still close it. Busy Registry keeps the KB list."""
import sqlite3

import pytest
from fastapi.testclient import TestClient

from agentic_rag import kb_catalog
from agentic_rag.kb_catalog import CatalogError
from agentic_rag.tools.errors import SearchToolError
from agentic_rag.web.app import create_app
from agentic_rag.web.service import INPUT_ERRORS, WebQueryService
from test_m4_3_web import search, select, web  # noqa: F401


def raise_on_execute(app, error):
    def execute(args):
        raise error
    app.execute = execute


@pytest.mark.parametrize('code', sorted(INPUT_ERRORS))
def test_input_error_keeps_the_session_and_page_view(web, code):  # noqa: F811
    view = select(web)
    app, original = web.apps[0], web.apps[0].execute
    error = ValueError('PRIVATE_SECRET')
    error.code = code
    raise_on_execute(app, error)
    response = web.client.post('/api/query/search', json=dict(view_id=view, query='needle'))
    assert (response.status_code, response.json()['failure_code']) == (422, code)
    assert 'PRIVATE' not in response.text and app.state == 'active' and app.closed == 0
    app.execute = original
    assert search(web, view)['results'] and len(web.apps) == 1


@pytest.mark.parametrize('error', [ValueError('PRIVATE'), SearchToolError('RETRIEVAL_UNAVAILABLE', reason='backend_failure'),
                                   SearchToolError('INDEX_REPOSITORY_MISMATCH', document_id='d', reason='source_version')])
def test_backend_and_integrity_faults_still_close_the_session(web, error):  # noqa: F811
    view = select(web)
    raise_on_execute(web.apps[0], error)
    response = web.client.post('/api/query/search', json=dict(view_id=view, query='needle'))
    assert (response.status_code, response.json()['failure_code']) == (503, 'QUERY_UNAVAILABLE')
    assert web.apps[0].state == 'closed'


def test_input_error_on_an_expired_session_reports_expiry(web):  # noqa: F811
    view = select(web)
    app = web.apps[0]
    error = ValueError()
    error.code = 'INVALID_SEARCH_QUERY'
    def execute(args):
        app.state = 'expired'
        raise error
    app.execute = execute
    response = web.client.post('/api/query/search', json=dict(view_id=view, query='needle'))
    assert (response.status_code, response.json()['failure_code']) == (410, 'SESSION_EXPIRED')


ROW = {'c': dict(name='Synthetic', query_config='not-opened')}


@pytest.mark.parametrize('error,kept', [(CatalogError('CATALOG_BUSY'), True), (CatalogError(), False),
                                        (CatalogError('CATALOG_CONFLICT'), False), (OSError('x'), False)])
def test_only_a_busy_registry_keeps_the_last_list(monkeypatch, error, kept):
    outcome = [ROW]
    def load(path=None):
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return outcome[0]
    monkeypatch.setattr(kb_catalog, 'load_catalog', load)
    service = WebQueryService.from_config()
    assert service.knowledge_bases() == [dict(kb_id='c', name='Synthetic')]
    outcome[0] = error
    assert bool(service.knowledge_bases()) is kept
    with TestClient(create_app(service), client=('127.0.0.1', 50000), base_url='http://127.0.0.1:8002') as client:
        assert bool(client.get('/api/knowledge-bases').json()['knowledge_bases']) is kept


def test_registry_locked_at_startup_is_retried(monkeypatch):
    outcome = [CatalogError('CATALOG_BUSY')]
    def load(path=None):
        if outcome:
            raise outcome[0]
        return ROW
    monkeypatch.setattr(kb_catalog, 'load_catalog', load)
    service = WebQueryService.from_config()
    assert service.knowledge_bases() == []
    outcome.clear()
    assert service.knowledge_bases() == [dict(kb_id='c', name='Synthetic')]


def test_catalog_reports_a_real_sqlite_lock_as_busy(tmp_path, monkeypatch):
    from agentic_rag import kb_storage, production_default
    path = tmp_path/'registry.sqlite3'
    writer = sqlite3.connect(path, isolation_level=None)
    writer.execute('CREATE TABLE publication_environment(singleton,mode,namespace,store_root)')
    monkeypatch.setattr(production_default, '_runtime', lambda: dict(root=str(tmp_path), cluster_uuid='c', url='u'))
    monkeypatch.setattr(production_default, '_marker', lambda root, uuid: dict(namespace='n'))
    monkeypatch.setattr(kb_storage, '_production_root', lambda root: tmp_path)
    monkeypatch.setattr(kb_catalog, 'trusted_config_path', lambda value: path)
    connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, 'connect', lambda *a, **k: connect(*a, **{**k, 'timeout': 0.05}))
    writer.execute('BEGIN EXCLUSIVE')
    with pytest.raises(CatalogError, match='CATALOG_BUSY'):
        kb_catalog._default_published_catalog()
    writer.execute('COMMIT')
    with pytest.raises(CatalogError, match='CATALOG_UNAVAILABLE'):  # empty binding is an identity failure
        kb_catalog._default_published_catalog()
    writer.close()
