import os

import httpx
import pytest

from agentic_rag.llm.config import CaptureConfig, load_llm_config
from agentic_rag.llm.errors import LLMError
from agentic_rag.llm.factory import create_llm_client

pytestmark = pytest.mark.usefixtures('offline_http')


def test_toml_relative_path_ignores_cwd(automation_workspace, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = load_llm_config('configs/llm.config.toml')
    assert config.api.model == 'test-model'
    assert config.classification.temperature is None
    assert config.classification.response_format == 'none'


def test_key_precedence_and_environment_unchanged(automation_workspace, monkeypatch):
    ws = automation_workspace
    direct = ws.config.api.api_key.get_secret_value()
    assert load_llm_config().execution_key() == direct
    assert 'api_key' not in ws.config_path.read_text()
    monkeypatch.delenv('LLM_API_KEY')
    key = 'FAKE_ENV_VALUE'
    (ws.root / '.env').write_text('LLM_API_KEY=FAKE_DOTENV_VALUE\n', encoding='utf-8')
    assert load_llm_config().execution_key() == 'FAKE_DOTENV_VALUE'
    assert 'LLM_API_KEY' not in os.environ
    monkeypatch.setenv('TEST_LLM_KEY', 'IGNORED_LEGACY_KEY')
    assert load_llm_config().execution_key() == 'FAKE_DOTENV_VALUE'
    monkeypatch.setenv('LLM_API_KEY', key)
    config = load_llm_config()
    assert config.execution_key() == key
    assert os.environ['LLM_API_KEY'] == key
    assert key not in repr(config)
    assert key not in repr(config.api)
    monkeypatch.setenv('LLM_API_KEY', '')
    with pytest.raises(LLMError) as exc:
        load_llm_config().execution_key()
    assert exc.value.code == 'KEY_MISSING'


@pytest.mark.parametrize('text', ['[api]\n[api]', 'mode = "secret-value"', 'api_key = "FAKE_SECRET"', 'enabled = true\nmode = 42'])
def test_bad_toml_sanitized(automation_workspace, text):
    automation_workspace.config_path.write_text(text)
    with pytest.raises(LLMError) as exc:
        load_llm_config()
    assert exc.value.code == 'CONFIG_INVALID'
    assert 'secret' not in str(exc.value).lower()


@pytest.mark.parametrize('host,unauthenticated,valid', [
    ('http://127.0.0.1:11434/v1', True, False), ('http://localhost:1234/v1', True, False),
    ('http://[::1]:11434/v1', True, False), ('https://example.test/v1', False, True),
    ('http://127.0.0.1:11434/v1', False, True), ('http://localhost:1234/v1', False, True),
    ('http://[::1]:11434/v1', False, True),
    ('https://example.test/v1', True, False), ('http://example.test/v1', False, False),
    ('http://127.0.0.1.example.test/v1', True, False), ('http://localhost.example.test', True, False),
    ('https://user:FAKE_SECRET@example.test/v1', False, False), ('https://example.test/v1?key=FAKE_SECRET', False, False),
    ('file:///tmp/model', False, False), ('http://127.0.0.1:bad', True, False),
])
def test_endpoint_safety(automation_workspace, host, unauthenticated, valid):
    ws = automation_workspace
    text = ws.config_path.read_text().replace('https://example.test/v1', host)
    text = text.replace('[classification]', f'allow_unauthenticated = {str(unauthenticated).lower()}\n[classification]')
    ws.config_path.write_text(text)
    if valid:
        assert load_llm_config().api.allow_unauthenticated is unauthenticated
    else:
        with pytest.raises(LLMError) as exc:
            load_llm_config()
        assert exc.value.code == 'CONFIG_INVALID'
        assert 'FAKE_SECRET' not in str(exc.value)


def test_missing_key_and_explicit_local_auth(automation_workspace, monkeypatch):
    ws = automation_workspace
    monkeypatch.delenv('LLM_API_KEY')
    text = ws.config_path.read_text()
    ws.config_path.write_text(text)
    with pytest.raises(LLMError) as exc:
        create_llm_client(load_llm_config())
    assert exc.value.code == 'KEY_MISSING'
    ws.config_path.write_text(text.replace('https://example.test/v1', 'http://127.0.0.1:11434/v1'))
    with pytest.raises(LLMError) as exc:
        create_llm_client(load_llm_config())
    assert exc.value.code == 'KEY_MISSING'
    monkeypatch.setenv('LLM_API_KEY', 'FAKE_LOCAL_KEY')
    client = create_llm_client(load_llm_config(), transport=httpx.MockTransport(lambda request: None))
    client.close()


@pytest.mark.parametrize('mode,adapter', [('cli', 'codex_cli'), ('cli', 'claude_cli'), ('api', 'anthropic_native'), ('api', 'gemini_native'), ('api', 'codex_cli')])
def test_unimplemented_adapter_is_explicit(automation_workspace, mode, adapter):
    ws = automation_workspace
    ws.config_path.write_text(ws.config_path.read_text().replace('mode = "api"', f'mode = "{mode}"').replace('adapter = "openai_compatible"', f'adapter = "{adapter}"'))
    with pytest.raises(LLMError) as exc:
        load_llm_config()
    assert exc.value.code == 'CONFIG_INVALID'


def test_disabled_and_placeholder_are_not_executed(automation_workspace):
    ws = automation_workspace
    for text, code in [(ws.config_path.read_text().replace('enabled = true', 'enabled = false'), 'DISABLED'),
                       (ws.config_path.read_text().replace('test-model', 'REPLACE_WITH_MODEL'), 'MODEL_PLACEHOLDER')]:
        ws.config_path.write_text(text)
        with pytest.raises(LLMError) as exc:
            create_llm_client(load_llm_config())
        assert exc.value.code == code


def test_whitespace_key_is_missing(automation_workspace, monkeypatch):
    ws = automation_workspace
    monkeypatch.setenv('LLM_API_KEY', '   ')
    with pytest.raises(LLMError) as exc:
        create_llm_client(load_llm_config())
    assert exc.value.code == 'KEY_MISSING'


def test_toml_secret_is_rejected_even_with_environment_key(automation_workspace):
    ws = automation_workspace
    ws.config_path.write_text(ws.config_path.read_text().replace('[api]', '[api]\napi_key = "FAKE_SECRET"'))
    with pytest.raises(LLMError) as exc:
        load_llm_config()
    assert exc.value.code == 'CONFIG_INVALID'
    assert 'FAKE_SECRET' not in str(exc.value)


def test_capture_config_defaults_and_explicit_flags(automation_workspace):
    ws = automation_workspace
    assert isinstance(ws.config.debug, CaptureConfig)
    assert not ws.config.debug.requested
    ws.config_path.write_text(ws.config_path.read_text() + '\n[debug]\ncapture_requests = true\n')
    config = load_llm_config()
    assert config.debug.requested and config.debug.capture_requests
    assert not config.debug.capture_responses and not config.debug.capture_validation_errors


@pytest.mark.parametrize('provider', ['', 'invalid@provider'])
def test_invalid_provider_is_rejected(automation_workspace, provider):
    ws = automation_workspace
    ws.config_path.write_text(ws.config_path.read_text().replace('offline-test', provider))
    with pytest.raises(LLMError) as exc:
        load_llm_config()
    assert exc.value.code == 'CONFIG_INVALID'
