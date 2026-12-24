"""Retired auxiliary surfaces cannot affect the formal settings path."""
from pathlib import Path
import json
import os
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest

from agentic_rag import config
from agentic_rag._legacy_config import load_legacy_settings

ROOT = Path(__file__).resolve().parents[2]
OLD_SCRIPTS = ('build_document_index.py', 'search_document_index.py', 'search_documents.py',
               'classify_documents.py', 'read_document.py', 'find_in_document.py',
               'follow_document_links.py', 'verify_document_repository.py')
OLD_KEYS = ('RAG_SOURCE_WEB_DIR', 'RAG_SOURCE_PDF_DIR', 'RAG_OUTPUT_DIR',
            'OPENSEARCH_INDEX_PREFIX', 'OPENSEARCH_DOCUMENT_INDEX',
            'OPENSEARCH_EXPECTED_NODE', 'OPENSEARCH_REQUEST_TIMEOUT')

def test_formal_settings_ignore_legacy_values(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'configuration_root', lambda: tmp_path)
    for key in OLD_KEYS:
        monkeypatch.setenv(key, '../invalid')
    settings = config.load_settings()
    assert settings.source_web_dir == tmp_path / 'source-web'
    assert settings.source_pdf_dir == tmp_path / 'source-pdf'
    assert settings.output_dir == tmp_path / 'output'
    assert settings.opensearch_request_timeout == 30
    assert settings.opensearch_index_prefix == 'arp-dev-'

@pytest.fixture
def simulate_symlink(monkeypatch):
    original = config.lstat_or_none

    def simulate(link):
        # Creating a real symlink needs a Windows privilege; answer like one instead.
        fake = SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_reparse_tag=0, st_file_attributes=0)
        monkeypatch.setattr(config, 'lstat_or_none', lambda path: fake if Path(path) == link else original(path))

    return simulate


@pytest.mark.parametrize(('name', 'key'), [
    ('source-web', 'RAG_SOURCE_WEB_DIR'),
    ('source-pdf', 'RAG_SOURCE_PDF_DIR'),
])
@pytest.mark.parametrize('override', [False, True], ids=['default', 'override'])
def test_legacy_source_links_are_checked_only_by_private_loader(
        tmp_path, monkeypatch, simulate_symlink, name, key, override):
    monkeypatch.setattr(config, 'configuration_root', lambda: tmp_path)
    link = tmp_path / name
    if override:
        link = tmp_path / 'custom-source'
        monkeypatch.setenv(key, link.name)
    simulate_symlink(link)

    settings = config.load_settings()
    assert settings.source_web_dir == tmp_path / 'source-web'
    assert settings.source_pdf_dir == tmp_path / 'source-pdf'
    with pytest.raises(config.ConfigurationError, match='cannot contain links'):
        load_legacy_settings()


def test_formal_output_still_rejects_links(tmp_path, monkeypatch, simulate_symlink):
    monkeypatch.setattr(config, 'configuration_root', lambda: tmp_path)
    simulate_symlink(tmp_path / 'output')
    with pytest.raises(config.ConfigurationError, match='cannot contain links'):
        config.load_settings()


def test_formal_root_still_rejects_links(monkeypatch, simulate_symlink):
    monkeypatch.setenv('RAG_PROJECT_ROOT', str(ROOT / 'linked-project'))
    simulate_symlink(ROOT / 'linked-project')
    with pytest.raises(config.ConfigurationError, match='cannot contain links'):
        config.load_settings()


def test_private_loader_still_checks_untrusted_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'configuration_root', lambda: tmp_path)
    monkeypatch.setenv('RAG_OUTPUT_DIR', '../outside')
    with pytest.raises(config.ConfigurationError):
        load_legacy_settings()

def test_public_scripts_and_configs_are_absent():
    for name in OLD_SCRIPTS:
        assert not (ROOT / 'scripts' / name).exists()
    for name in ('configs/retrieval.yaml', 'configs/intake-example.json',
                 'configs/profiles/tangerine/taxonomy.yaml'):
        assert not (ROOT / name).exists()

@pytest.fixture
def c_intake_inputs(tmp_path):
    source = tmp_path / 'example.md'
    source.write_bytes(b'# Synthetic document')
    config_path = tmp_path / 'intake.json'
    config_path.write_text(json.dumps({
        'kb_id': 'synthetic',
        'source_root': str(tmp_path),
        'formats': ['md'],
        'parser_profiles': {'md': 'markdown'},
        'document_ids': {'example.md': 'stable'},
        'apply_target': {
            'registry_path': str(tmp_path / 'registry.sqlite3'),
            'asset_root': str(tmp_path / 'assets'),
        },
    }), encoding='utf-8')
    return config_path


@pytest.mark.parametrize('arguments', [
    ('--help',),
    ('--config', 'intake.json'),
    ('--config', 'intake.json', '--apply'),
], ids=['help', 'preview', 'apply'])
def test_c_intake_module_rejects_direct_execution(c_intake_inputs, arguments):
    cwd = c_intake_inputs.parent
    before = {path: path.read_bytes() for path in cwd.iterdir()}
    result = subprocess.run(
        [sys.executable, '-B', '-m', 'agentic_rag.ingestion.c_intake', *arguments],
        cwd=cwd, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 2
    assert result.stdout == ''
    assert result.stderr.strip() == (
        'This module is not a supported CLI entrypoint; '
        'use agentic_rag.kb_admin for knowledge base administration.'
    )
    assert set(cwd.iterdir()) == before.keys()
    assert all(path.read_bytes() == contents for path, contents in before.items())


def test_c_intake_import_is_inert(c_intake_inputs):
    cwd = c_intake_inputs.parent
    before = {path: path.read_bytes() for path in cwd.iterdir()}
    result = subprocess.run(
        [sys.executable, '-B', '-c', 'from agentic_rag.ingestion.c_intake import main; assert callable(main)',
         '--config', c_intake_inputs.name, '--apply'],
        cwd=cwd, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == result.stderr == ''
    assert set(cwd.iterdir()) == before.keys()
    assert all(path.read_bytes() == contents for path, contents in before.items())

def test_retired_scripts_cannot_execute(tmp_path):
    before = set(tmp_path.iterdir())
    for name in ('build_document_index.py', 'classify_documents.py'):
        result = subprocess.run([sys.executable, '-B', str(ROOT / 'scripts' / name), '--help'],
                                cwd=tmp_path, env=os.environ.copy(), capture_output=True, text=True, timeout=30)
        assert result.returncode != 0
        assert set(tmp_path.iterdir()) == before
