"""Delete option validation occurs before opening any Registry or backend."""
import pytest

from agentic_rag.kb_admin import main
from tests.support.legacy_kb_admin import main as legacy_main


@pytest.mark.parametrize('mode', [[], ['--offline-test', '--storage-root', 'codex/not-opened'],
    ['--production-pending', '--storage-root', 'codex/not-opened', '--namespace', 'a'*32,
     '--cluster-uuid', 'synthetic', '--opensearch-url', 'http://127.0.0.1:9200', '--enable-production-indexing'],
    ['--from', 'publish', '--workflow', 'obsolete']])
@pytest.mark.parametrize(('options', 'message'), [
    (['--name', 'a.md'], 'requires --doc_name'),
    (['--file', 'a.md'], 'requires --doc_name'),
    ([], 'requires --doc_name'),
])
def test_delete_rejects_unsafe_selection_before_admission(monkeypatch, capsys, mode, options, message):
    def forbidden(*_a, **_kw):
        raise AssertionError('No Registry or backend may be opened')
    monkeypatch.setattr('agentic_rag.kb_admin._admin_targets', forbidden)
    monkeypatch.setattr('agentic_rag.production_default.execute', forbidden)
    with pytest.raises(SystemExit) as exc:
        (legacy_main if mode or '--name' in options else main)(['delete', '--kb', 'synthetic', *options, *mode])
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
