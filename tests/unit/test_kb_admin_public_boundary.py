"""Public CLI syntax and option validation stay within the supported surface."""
import os
from pathlib import Path

import pytest
from agentic_rag import kb_admin

_PUBLIC_DISPATCH = kb_admin._main
_LEGACY_MAIN = kb_admin._legacy_main

OLD_ACTIONS = (
    'init', 'batch', 'inspect', 'cancel', 'b3-status', 'b3-plan',
    'b3-maintenance-begin', 'b3-maintenance-status', 'b3-maintenance-end',
    'b3-maintenance-rehearse', 'b3-maintenance-recover',
)
OLD_OPTIONS = (
    '--from', '--until', '--workflow', '--storage-root', '--offline-test',
    '--bound-instance', '--experimental-b', '--production-prepare-only',
    '--production-pending', '--enable-production-bootstrap', '--enable-production-indexing',
    '--namespace', '--opensearch-url', '--cluster-uuid', '--confirm', '--change-set',
    '--batch-file', '--type', '--prepare-drop', '--inventory-drop', '--rehearse-drop',
    '--drop-task', '--name',
)

@pytest.fixture(autouse=True)
def forbid_dispatch(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Invalid syntax reached dispatch or storage')
    monkeypatch.setattr(kb_admin, '_main', forbidden)
    monkeypatch.setattr(kb_admin, '_legacy_main', forbidden)
    monkeypatch.setattr(kb_admin, '_admin_targets', forbidden)
    for name in ('ARP_INDEX_ALLOWED_KB', 'ARP_INDEX_NAMESPACE', 'ARP_OPENSEARCH_URL',
                 'ARP_OPENSEARCH_CLUSTER_UUID', 'B3_SYNTHETIC_OWNER_TOKEN'):
        monkeypatch.setenv(name, 'synthetic')

@pytest.mark.parametrize('action', OLD_ACTIONS)
def test_old_actions_rejected_before_dispatch(action):
    with pytest.raises(SystemExit) as exc:
        kb_admin.main([action])
    assert exc.value.code == 2

@pytest.mark.parametrize('option', OLD_OPTIONS)
@pytest.mark.parametrize('suffix', ['', '=synthetic'])
def test_old_options_rejected_before_dispatch(option, suffix):
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(['list', option + suffix])
    assert exc.value.code == 2

@pytest.mark.parametrize('option', ['--sou', '--dry', '--doc-n', '--for', '--recur', '--kb-n'])
def test_abbreviations_rejected_before_dispatch(option):
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(['list', option])
    assert exc.value.code == 2

def test_help_contains_only_public_actions_and_options(capsys):
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(['--help'])
    assert exc.value.code == 0
    help_text = capsys.readouterr().out
    for action in OLD_ACTIONS: assert action not in help_text
    for option in OLD_OPTIONS: assert option not in help_text
    for action in ('new','insert','update','delete','rename','list','list-docs','status','query','compact','drop'):
        assert action in help_text

def test_values_are_not_treated_as_flags():
    args = kb_admin._public_parser().parse_args(['query', '--kb', 'demo', '--text=--from'])
    assert args.text == '--from'
    args = kb_admin._public_parser().parse_args(['insert', '--kb', 'demo', '--file', 'name --offline-test.md'])
    assert args.file == ['name --offline-test.md']

def test_main_does_not_accept_test_injection():
    with pytest.raises(TypeError):
        kb_admin.main(['list'], pending_workflow_factory=lambda _: None)

@pytest.mark.parametrize('tokens', [['init'], ['list', '--offline-test'],
                                    ['list', '--from=index'], ['list', '--work']])
def test_real_module_rejects_old_syntax_without_writes(tmp_path, tokens):
    import os, subprocess, sys
    env = dict(os.environ, RAG_PROJECT_ROOT=str(tmp_path / 'must-not-open'))
    before = set(tmp_path.iterdir())
    result = subprocess.run([sys.executable, '-B', '-m', 'agentic_rag.kb_admin', *tokens],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 2
    assert set(tmp_path.iterdir()) == before
    assert 'error:' in result.stderr

def test_end_of_options_marker():
    assert kb_admin._public_parser().parse_args(['list', '--']).action == 'list'

def test_public_default_never_reads_legacy_environment(monkeypatch, capsys):
    import agentic_rag.production_default as production
    # Override the autouse dispatch sentinel only for this positive path.
    monkeypatch.setattr(kb_admin, '_main', _PUBLIC_DISPATCH)
    def forbidden(*args, **kwargs):
        raise AssertionError('Legacy setting read')
    monkeypatch.setattr(kb_admin._legacy_settings, 'read', forbidden)
    monkeypatch.setattr(production, 'execute', lambda args: {'status': 'created'})
    assert kb_admin.main(['new', '--kb', 'synthetic']) == 0
    assert 'created' in capsys.readouterr().out


@pytest.fixture
def validate_without_storage(monkeypatch):
    monkeypatch.setattr(kb_admin, '_main', _PUBLIC_DISPATCH)
    monkeypatch.setattr(kb_admin, '_legacy_main', _LEGACY_MAIN)
    monkeypatch.setattr('agentic_rag.production_default.execute', kb_admin._admin_targets)


@pytest.mark.parametrize(('argv', 'message'), [
    (['delete', '--kb', 'demo', '--file', 'a.md'], 'delete requires --doc_name; --file is not supported'),
    (['delete', '--kb', 'demo'], 'delete requires --doc_name'),
    (['list', '--kb-name', 'Demo'], 'list does not accept --kb_name'),
    (['drop', '--kb', 'demo', '--force', '--dry-run'], 'drop cannot combine --force and --dry-run'),
    (['drop', '--force'], 'drop requires --kb or --kb_name'),
    (['rename', '--kb', 'demo'], 'rename requires --kb ID and --kb_name NEW_DISPLAY_NAME'),
    (['list-docs', '--kb', 'demo', '--kb-name', 'Demo'], 'list-docs requires --kb or --kb_name in the default store'),
    (['insert', '--source-root', 'site', '--file', 'site/a.md', '--no-recursive'],
     '--source-root --file cannot be combined with --no-recursive'),
    (['update', '--source-root', 'site', '--file', 'site/a.md', '--file-type', '*.md'],
     '--source-root --file cannot be combined with --file_type'),
])
def test_public_option_errors_use_supported_syntax(validate_without_storage, capsys, argv, message):
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(argv)
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert captured.out == ''
    assert captured.err == f'kb_admin: ValueError: {message}\n'


@pytest.mark.parametrize(('argv', 'message'), [
    (['delete', '--kb', 'demo', '--name', 'a.md'], 'delete requires --doc_name; --name and --file are not supported'),
    (['list', '--kb-name', 'Demo'], 'list/init do not accept --kb_name'),
    (['drop', '--kb', 'demo', '--confirm', 'demo'], 'drop no longer accepts --confirm; use interactive confirmation or --force'),
])
def test_internal_option_errors_keep_existing_messages(validate_without_storage, capsys, argv, message):
    with pytest.raises(SystemExit) as exc:
        kb_admin._legacy_main(argv)
    assert exc.value.code == 2
    assert capsys.readouterr().err == f'kb_admin: ValueError: {message}\n'


@pytest.mark.parametrize('selector', ['--kb', '--kb-name'])
def test_public_list_docs_accepts_a_single_selector(validate_without_storage, monkeypatch, capsys, selector):
    def execute(args):
        assert args.action == 'list-docs'
        assert (args.kb, args.kb_name) == (('demo', None) if selector == '--kb' else (None, 'demo'))
        return {'count': 0}

    monkeypatch.setattr('agentic_rag.production_default.execute', execute)
    assert kb_admin.main(['list-docs', selector, 'demo']) == 0
    assert '"count": 0' in capsys.readouterr().out


@pytest.fixture
def root_inputs(tmp_path, monkeypatch):
    root = tmp_path / 'site'
    pages = root / 'pages'
    pages.mkdir(parents=True)
    (pages / 'a.md').write_text('# A', encoding='utf-8')
    (pages / 'b.md').write_text('# B', encoding='utf-8')
    (pages / 'a.txt').write_text('unsupported', encoding='utf-8')
    (tmp_path / 'outside.md').write_text('# Outside', encoding='utf-8')
    monkeypatch.chdir(tmp_path)
    return root


@pytest.mark.parametrize('action', ['insert', 'update'])
def test_public_exact_root_inputs_are_cwd_relative(
        validate_without_storage, root_inputs, monkeypatch, action):
    root = root_inputs
    locators = ['pages/a.md', 'pages/b.md']
    selections = []

    def execute(args):
        selections.append((args.source_root, args.file, args.directory_selection))
        return {'status': 'activated'}

    monkeypatch.setattr('agentic_rag.production_default.execute', execute)
    absolute = [str(root / locator) for locator in locators]
    relative = [f'./site/{locator}' for locator in locators]
    argv = [action, '--kb', 'demo', '--source-root']
    assert kb_admin.main([*argv, str(root), '--file', *absolute]) == 0
    assert kb_admin.main([*argv, './site', '--file', *relative]) == 0
    assert kb_admin.main([*argv, './site', '--file', *absolute]) == 0
    assert kb_admin.main([*argv, str(root), '--file', *relative]) == 0
    assert kb_admin.main([*argv, './site', '--file', relative[0], *absolute[1:]]) == 0
    assert all(selection == selections[0] for selection in selections)
    source_root, files, selection = selections[0]
    assert (source_root, files) == (str(root), absolute)
    assert [item.locator for item in selection] == locators


@pytest.mark.parametrize(('source_root', 'files', 'message'), [
    ('site/../site', ['site/pages/a.md'], 'parent traversal'),
    ('site', ['site/pages/../pages/a.md'], 'parent traversal'),
    ('site', ['outside.md'], 'inside the source root'),
    ('site', ['pages/a.md'], 'inside the source root'),
    ('site', ['site/pages/*.md'], 'absolute literal paths'),
    ('site', ['./site/pages/a.md', '{absolute}'], 'Duplicate exact root file'),
    ('site', ['site/pages/a.txt'], 'missing or unsupported'),
])
def test_public_invalid_root_inputs_stop_before_dispatch(
        validate_without_storage, root_inputs, capsys, source_root, files, message):
    files = [value.format(absolute=root_inputs / 'pages/a.md') for value in files]
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(['insert', '--kb', 'demo', '--source-root', source_root, '--file', *files])
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_public_relative_root_does_not_hide_links(
        validate_without_storage, root_inputs, monkeypatch, capsys):
    is_symlink = Path.is_symlink
    monkeypatch.setattr(Path, 'is_symlink', lambda path: path == root_inputs or is_symlink(path))
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(['insert', '--kb', 'demo', '--source-root', 'site'])
    assert exc.value.code == 2
    assert 'Source root cannot contain links or junctions' in capsys.readouterr().err


@pytest.mark.skipif(os.name != 'nt', reason='Windows path syntax')
@pytest.mark.parametrize(('source_root', 'file', 'option'), [
    ('C:site', 'site/pages/a.md', '--source-root'),
    (r'\site', 'site/pages/a.md', '--source-root'),
    ('site', 'C:site/pages/a.md', '--file'),
    ('site', r'\site\pages\a.md', '--file'),
])
def test_public_rejects_ambiguous_windows_root_inputs(
        validate_without_storage, root_inputs, capsys, source_root, file, option):
    with pytest.raises(SystemExit) as exc:
        kb_admin.main(['update', '--kb', 'demo', '--source-root', source_root, '--file', file])
    assert exc.value.code == 2
    assert f'{option} requires a fully qualified absolute path' in capsys.readouterr().err


@pytest.mark.skipif(os.name != 'nt', reason='Windows path syntax')
def test_public_absolute_unc_paths_reach_scanner_without_access(validate_without_storage, monkeypatch):
    root = Path(r'\\server\share\site')
    file = root / 'a.md'

    def scan_source_root(source_root, patterns, *, recursive, report, exact_files):
        assert (Path(source_root), list(map(Path, exact_files))) == (root, [file])
        report['selected'] = 1
        return [(file, 'a.md')]

    monkeypatch.setattr('agentic_rag.pending_cli_workflow.scan_source_root', scan_source_root)
    monkeypatch.setattr('agentic_rag.production_default.execute', lambda args: {'status': 'activated'})
    assert kb_admin.main(['insert', '--kb', 'demo', '--source-root', str(root), '--file', str(file)]) == 0


def test_private_root_paths_still_require_absolute_input(validate_without_storage, root_inputs, capsys):
    with pytest.raises(SystemExit) as exc:
        kb_admin._legacy_main(['insert', '--kb', 'demo', '--source-root', 'site'])
    assert exc.value.code == 2
    assert 'Source root must be an absolute path' in capsys.readouterr().err
