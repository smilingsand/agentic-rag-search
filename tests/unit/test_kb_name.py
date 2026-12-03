"""Catalog name selection only; synthetic admission and providers."""
import json
import sys
from io import StringIO
import pytest
from agentic_rag.__main__ import main
from agentic_rag.kb_catalog import resolve_kb_name, CatalogError, load_catalog
from test_kb_catalog import configured
from test_m6_user_presentation import Factory


@pytest.mark.parametrize('command', ['query', 'ask'])
@pytest.mark.parametrize('flag', ['--kb_name', '--kb-name'])
def test_unique_name_routes_through_existing_id(configured, monkeypatch, command, flag):
    factory = Factory()
    monkeypatch.setattr('agentic_rag.research_cli.remote_provider_factory', lambda: factory)
    output = StringIO()
    monkeypatch.setattr(sys, 'stdout', output)
    monkeypatch.setattr(sys, 'stdin', StringIO('{"action":"close"}\n'))
    args = [command, flag, 'Synthetic']
    if command == 'ask': args += ['--question', 'Explain', '--output', 'json']
    assert main(args) == 0, output.getvalue()
    assert configured.opened[-1][1]['expected_kb_id'] == 'c'
    assert configured.opened[-1][2].status().state == 'closed'


@pytest.mark.parametrize('command', ['query', 'ask'])
@pytest.mark.parametrize('name', ['synthetic', ' Synthetic', 'Synthetic ', 'unknown', ''])
def test_unknown_name_before_admission(configured, monkeypatch, command, name):
    def forbidden(): raise AssertionError('No provider before name resolution')
    monkeypatch.setattr('agentic_rag.research_cli.remote_provider_factory', forbidden)
    output = StringIO(); monkeypatch.setattr(sys, 'stdout', output)
    args = [command, '--kb_name', name]
    if command == 'ask': args += ['--question', 'x', '--output', 'json']
    assert main(args) == 1
    assert 'KB_NAME_NOT_AVAILABLE' in output.getvalue() and not configured.opened


@pytest.mark.parametrize('command', ['query', 'ask'])
def test_duplicate_name_rejects_and_web_labels_remain_legal(configured, monkeypatch, command):
    data = json.loads(configured.catalog.read_text())
    data['knowledge_bases'].append(dict(kb_id='other',name='Synthetic',query_config=str(configured.query)))
    configured.catalog.write_text(json.dumps(data))
    assert len(load_catalog()) == 2
    output = StringIO(); monkeypatch.setattr(sys, 'stdout', output)
    args = [command, '--kb_name', 'Synthetic']
    if command == 'ask': args += ['--question', 'x', '--output', 'json']
    assert main(args) == 1
    assert 'KB_NAME_AMBIGUOUS' in output.getvalue() and not configured.opened


@pytest.mark.parametrize('command', ['query', 'ask'])
@pytest.mark.parametrize('other', [['--config','x']])
def test_name_is_exclusive(configured, command, other):
    with pytest.raises(SystemExit) as exc:
        main([command,'--kb_name','Synthetic',*other]+(['--question','x'] if command=='ask' else []))
    assert exc.value.code == 2 and not configured.opened


def test_unicode_and_spaces_are_exact():
    catalog = {'a':dict(name='中文 Name'), 'b':dict(name='中文 name')}
    assert resolve_kb_name('中文 Name',catalog=catalog) == 'a'
    with pytest.raises(CatalogError): resolve_kb_name('中文  Name',catalog=catalog)
