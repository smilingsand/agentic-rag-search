"""Offline platform resource boundaries; never connect to a real service."""
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from agentic_rag.config import ConfigurationError, load_settings
from agentic_rag.indexing.document_index import IndexingError
from agentic_rag.indexing.opensearch import OpenSearchClient, safe_index
from agentic_rag.llm.config import load_llm_config
from agentic_rag.llm.diagnostic_policy import TracePolicy
from agentic_rag.llm.errors import LLMError
from agentic_rag.retrieval.multifield import ReadOnlySearchClient
from agentic_rag.web.app import create_app


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for name in tuple(__import__('os').environ):
        if name.startswith(('RAG_', 'OPENSEARCH_', 'POSTGRES_')):
            monkeypatch.delenv(name)
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(tmp_path))
    return load_settings()


def test_defaults_and_output_are_local(settings):
    assert settings.opensearch_document_index == 'arp-dev-tangerine-documents-v1'
    assert settings.opensearch_index_prefix == 'arp-dev-'
    assert settings.output_dir == settings.project_root / 'output'
    assert TracePolicy().output_dir == 'output/debug'


@pytest.mark.parametrize('name', ['agentic-rag-test1-documents-v1', 'arp-dev-', 'arp-dev-a/b',
                                 'arp-dev-*', 'arp-dev-A', 'arp-dev-a,old', 'arp-dev-a' + 'x' * 256])
def test_unsafe_index_rejected(name):
    with pytest.raises(IndexingError, match='INDEX_NAME_UNSAFE'):
        safe_index(name)


def test_index_write_guard_and_read_only_client(settings):
    requests = []
    transport = httpx.MockTransport(lambda request: (requests.append(request), httpx.Response(200, json={}))[1])
    with OpenSearchClient(settings, transport=transport) as client:
        client.index = 'agentic-rag-test1-documents-v1'
        with pytest.raises(IndexingError, match='INDEX_NAME_UNSAFE'):
            client.request('PUT', '/agentic-rag-test1-documents-v1')
    assert not requests
    with ReadOnlySearchClient(settings, transport=transport) as client:
        with pytest.raises(IndexingError, match='READ_ONLY_OPERATION_REQUIRED'):
            client.request('PUT', '/' + client.index)
        with pytest.raises(IndexingError, match='READ_ONLY_OPERATION_REQUIRED'):
            client.request('POST', '/' + client.index + '/_refresh')
    assert not requests


def test_old_index_override_rejected_at_client(settings):
    with pytest.raises(IndexingError, match='INDEX_NAME_UNSAFE'):
        OpenSearchClient(replace(settings, opensearch_document_index='agentic-rag-test1-documents-v1'))


def test_alias_to_old_index_is_never_written(settings):
    requests = []
    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={'agentic-rag-test1-documents-v1': {'aliases': {}}})
    with OpenSearchClient(settings, transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(IndexingError, match='INDEX_ALIAS_OR_TARGET_MISMATCH'):
            client.request('PUT', '/' + client.index + '/_doc/doc_' + 'a' * 20, body={})
    assert [request.method for request in requests] == ['GET']


@pytest.mark.parametrize('name', ['RAG_OUTPUT_DIR', 'RAG_SOURCE_WEB_DIR', 'RAG_SOURCE_PDF_DIR'])
def test_external_and_parent_path_overrides_rejected(settings, monkeypatch, name):
    for value in ('../outside', str(settings.project_root.parent / 'outside')):
        monkeypatch.setenv(name, value)
        with pytest.raises(ConfigurationError):
            from agentic_rag._legacy_config import load_legacy_settings
            load_legacy_settings()


def test_project_root_escape_rejected(settings, monkeypatch):
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(Path(__file__).resolve().parents[3] / 'agentic-rag-test_1'))
    with pytest.raises(ConfigurationError):
        load_settings()


def test_external_llm_config_is_rejected(settings):
    with pytest.raises(LLMError) as error:
        load_llm_config(settings.project_root.parent / 'llm.config.toml', settings=settings)
    assert error.value.code == 'CONFIG_INVALID'


def test_local_host_validation_with_port_8002():
    client = TestClient(create_app(), base_url='http://127.0.0.1:8002', client=('127.0.0.1', 50001))
    assert client.get('/api/health').status_code == 200
    assert client.get('/api/health', headers={'Host': 'example.org'}).status_code == 403
    assert client.get('/api/health', headers={'Origin': 'http://127.0.0.1:8001'}).status_code == 403
