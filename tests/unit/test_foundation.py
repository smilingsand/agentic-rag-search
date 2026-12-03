from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock
from urllib.error import HTTPError, URLError

import pytest

from agentic_rag import config, healthcheck
from agentic_rag.__main__ import main


@pytest.fixture
def settings(tmp_path, monkeypatch):
    # Isolate tests from local credentials and ambient shell configuration.
    for key in tuple(config.os.environ):
        if key.startswith(('RAG_', 'POSTGRES_', 'OPENSEARCH_')):
            monkeypatch.delenv(key)
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(tmp_path))
    return config.load_settings()


def test_default_root_ignores_cwd(settings, tmp_path, monkeypatch):
    monkeypatch.delenv('RAG_PROJECT_ROOT')
    monkeypatch.chdir(tmp_path)
    assert config.load_settings().project_root == Path(config.__file__).resolve().parents[2]


def test_dotenv_environment_and_special_paths(settings, tmp_path, monkeypatch):
    root = tmp_path / '中文 空格 & 文档'
    root.mkdir()
    (root / '.env').write_text('RAG_OUTPUT_DIR=派生 结果 &\nRAG_HEALTHCHECK_TIMEOUT=4\n', encoding='utf-8')
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(root))
    assert config.load_settings().healthcheck_timeout == 4
    monkeypatch.setenv('RAG_HEALTHCHECK_TIMEOUT', '5')
    monkeypatch.chdir(tmp_path)
    from agentic_rag._legacy_config import load_legacy_settings
    loaded = load_legacy_settings()
    assert loaded.output_dir == root / '派生 结果 &'
    assert loaded.healthcheck_timeout == 5
    assert not loaded.output_dir.exists()


def test_legacy_aliases_and_repr(settings, monkeypatch):
    monkeypatch.setenv('OPENSEARCH_HOST', 'http://user:SECRET@localhost:9210')
    loaded = config.load_settings()
    assert loaded.opensearch_url.endswith(':9210')
    assert 'SECRET' not in repr(loaded)
    monkeypatch.setenv('OPENSEARCH_URL', 'http://localhost:9211')
    assert config.load_settings().opensearch_url.endswith(':9211')


@pytest.mark.parametrize('key,value', [
    ('RAG_HEALTHCHECK_TIMEOUT', 'SECRET'),
    ('RAG_HEALTHCHECK_TIMEOUT', '0'),
    ('OPENSEARCH_URL', 'http://SECRET:bad'),
])
def test_invalid_config_hides_values(settings, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(config.ConfigurationError) as error:
        config.load_settings()
    assert 'SECRET' not in str(error.value)


def test_removed_postgres_environment_is_ignored(settings, monkeypatch):
    for suffix in ('DATABASE_URL', 'HOST', 'PORT', 'DB', 'USER', 'PASSWORD', 'SCHEMA'):
        monkeypatch.setenv(f'POSTGRES_{suffix}', 'obsolete value')
    assert config.load_settings() == settings


def test_cli_healthcheck_success_with_reachable_red_cluster(settings, monkeypatch, capsys):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value.read.return_value = b'{"status":"red"}'
    monkeypatch.setattr(healthcheck, 'build_opener', MagicMock(return_value=opener))
    assert main(['healthcheck']) == 0
    output = capsys.readouterr()
    assert output.out == 'OpenSearch: OK - Cluster reachable; health=red\n'
    assert output.err == ''


def test_failures_do_not_expose_secrets(settings, monkeypatch, capsys):
    monkeypatch.setenv('OPENSEARCH_URL', 'http://user:SECRET@localhost:9210')
    monkeypatch.setattr(healthcheck, 'build_opener', MagicMock(side_effect=URLError('SECRET')))
    assert main(['healthcheck']) == 1
    output = capsys.readouterr()
    assert 'SECRET' not in output.out
    assert output.out.startswith('OpenSearch: UNREACHABLE - ')
    assert output.err == ''


def test_cli_healthcheck_invalid_config_does_not_connect(settings, monkeypatch, capsys):
    monkeypatch.setenv('OPENSEARCH_URL', 'http://user:SECRET@localhost:bad-port')
    build_opener = MagicMock()
    monkeypatch.setattr(healthcheck, 'build_opener', build_opener)
    assert main(['healthcheck']) == 1
    output = capsys.readouterr()
    assert output.out == 'Configuration: NOT_CONFIGURED - OpenSearch URL must be a valid HTTP(S) URL\n'
    assert output.err == ''
    build_opener.assert_not_called()


@pytest.mark.parametrize('body,status', [(b'{"status":"yellow"}', 'OK'), (b'{}', 'UNREACHABLE'), (b'invalid', 'UNREACHABLE')])
def test_opensearch_response(settings, monkeypatch, body, status):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value.read.return_value = body
    monkeypatch.setattr(healthcheck, 'build_opener', MagicMock(return_value=opener))
    assert healthcheck.check_opensearch(settings).status == status
    request = opener.open.call_args.args[0]
    assert request.get_method() == 'GET'
    assert request.full_url.endswith('/_cluster/health')
    assert opener.open.call_args.kwargs['timeout'] == 3


def test_opensearch_http_failure(settings, monkeypatch):
    monkeypatch.setattr(healthcheck, 'build_opener', MagicMock(side_effect=HTTPError('SECRET', 401, 'SECRET', {}, None)))
    result = healthcheck.check_opensearch(settings)
    assert result.status == 'UNREACHABLE'
    assert '401' in result.detail
    assert 'SECRET' not in result.detail


def test_cli_help_from_other_directory(settings, tmp_path):
    result = subprocess.run([sys.executable, '-m', 'agentic_rag', '--help'], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0
    assert 'healthcheck' in result.stdout
