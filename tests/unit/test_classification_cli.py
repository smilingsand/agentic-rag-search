import json
from pathlib import Path
import runpy
from unittest.mock import Mock

import pytest

from agentic_rag.classification import pipeline

pytestmark = pytest.mark.usefixtures('offline_http')
ROOT = Path(__file__).resolve().parents[2]


def cli():
    return runpy.run_path(str(ROOT / 'tests/support/legacy_scripts/classify_documents.py'))['main']


def test_cli_default_dry_run_and_limit(automation_workspace, capsys, monkeypatch):
    ws = automation_workspace
    forbidden = Mock(side_effect=AssertionError('No client allowed'))
    monkeypatch.setattr('agentic_rag.llm.factory.create_llm_client', forbidden)
    assert cli()(['--all', '--limit', '2']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['run_mode'] == 'dry_run' and len(report['documents']) == 2
    assert not ws.output.exists()
    forbidden.assert_not_called()


@pytest.mark.parametrize('arguments', [[], ['--all', '--document-id', 'abc'], ['--all', '--execute'], ['--all', '--execute', '--dry-run'], ['--all', '--limit', '0'], ['--document-id', 'abc', '--limit', '1'], ['--all', '--validate-only', '--overwrite']])
def test_cli_rejects_unsafe_arguments(automation_workspace, arguments):
    with pytest.raises(SystemExit) as exc:
        cli()(arguments)
    assert exc.value.code == 2


def test_cli_validate_only_without_config_or_key(automation_workspace, capsys):
    ws = automation_workspace
    ws.config_path.unlink()
    # Missing outputs cause a clear failure, but no config/key or request is needed.
    assert cli()(['--all', '--validate-only']) == 1
    report = json.loads(capsys.readouterr().out)
    assert report['llm'] is None and report['run_mode'] == 'validate_only'
    assert not ws.output.exists()


def test_cli_config_error_does_not_echo_input(automation_workspace, capsys):
    ws = automation_workspace
    ws.config_path.write_text('secret = "FAKE_TEST_SECRET"\n[api]\n[api]')
    assert cli()(['--all']) == 1
    output = capsys.readouterr()
    assert 'FAKE_TEST_SECRET' not in output.err and 'CONFIG_INVALID' in output.err


def test_cli_dry_run_without_local_config(automation_workspace, capsys):
    automation_workspace.config_path.unlink()
    assert cli()(['--all', '--dry-run']) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['llm'] is None
    assert all(item['status'] == 'WOULD_CLASSIFY' for item in report['documents'])
