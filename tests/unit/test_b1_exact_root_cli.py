"""Public bound CLI exact B update; synthetic PDF parser and offline Fake index."""
import json
import os
import subprocess
import sys

import pytest
from agentic_rag.offline_cli import workflow
from agentic_rag.registry.instance_lock import hold
from agentic_rag.registry.pending import current_snapshot

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Windows bound lock required')


def test_bound_cli_exact_html_pdf_update_and_insert(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('x')
    root, site, hook = tmp / 'i', tmp / 's', tmp / 'h'
    (site / 'pages').mkdir(parents=True)
    (site / 'documents').mkdir()
    hook.mkdir()
    (hook / 'sitecustomize.py').write_text(
        "import socket, hashlib\n"
        "def no(*a, **kw): raise AssertionError('network disabled')\n"
        "socket.socket.connect = no\n"
        "from agentic_rag.ingestion.parsers import DoclingParser, ParseResult\n"
        "from agentic_rag.publication.manifest import canonical, digest\n"
        "def parse(self, source):\n"
        "    options = self.profile_options(source.extension)\n"
        "    output = b'# synthetic PDF text\\n' + source.content\n"
        "    return ParseResult(output, source.sha256, hashlib.sha256(output).hexdigest(), 'docling', '2.148.0', digest(canonical(options)), effective_options=tuple(sorted(options.items())))\n"
        "DoclingParser.parse = parse\n", encoding='utf-8')
    page = site / 'pages' / 'Internet nbn-plans.html'
    pdf = site / 'documents' / 'Promo T&Cs.pdf'
    keep = site / 'pages' / 'other.md'
    page.write_text('<p>old</p>', encoding='utf-8')
    pdf.write_bytes(b'old pdf')
    keep.write_text('# retain', encoding='utf-8')
    env = dict(os.environ, PYTHONPATH=str(hook), PYTHONUTF8='1')
    def cli(action, *args):
        process = subprocess.run([sys.executable, '-B', str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'), action, '--offline-test',
            '--bound-instance', '--storage-root', str(root), *args], capture_output=True, text=True, env=env, timeout=180)
        assert process.returncode == 0, (action, process.stdout, process.stderr)
        return json.loads(process.stdout)
    cli('init')
    cli('new', '--kb', 'demo')
    assert cli('insert', '--kb', 'demo', '--source-root', str(site), '--recursive')['status'] == 'activated'
    with hold(root):
        before = {r['source_locator']: r for r in current_snapshot(workflow(str(root)).pub, 'demo').documents}
    page.write_text('<p>new</p>', encoding='utf-8')
    pdf.write_bytes(b'new pdf')
    update = cli('update', '--kb', 'demo', '--source-root', str(site), '--file', str(page), str(pdf))
    assert update['status'] == 'activated' and update['intake']['selected'] == 2
    with hold(root):
        from agentic_rag.domain.contracts import VersionRef
        from agentic_rag.registry.version_roots import lookup
        w = workflow(str(root))
        after = {r['source_locator']: r for r in current_snapshot(w.pub, 'demo').documents}
        with w.pub.registry.connection() as db:
            root_id = db.execute("SELECT root_id FROM b1_source_roots WHERE kb_id='demo'").fetchone()[0]
            for name in ('pages/Internet nbn-plans.html', 'documents/Promo T&Cs.pdf'):
                assert before[name]['document_id'] == after[name]['document_id']
                assert before[name]['version_id'] != after[name]['version_id']
                ref = VersionRef(kb_id='demo', document_id=after[name]['document_id'], version_id=after[name]['version_id'])
                assert lookup(db, ref) == root_id
        assert before['pages/other.md']['version_id'] == after['pages/other.md']['version_id']
    new = site / 'documents' / 'fresh.md'
    new.write_text('# fresh', encoding='utf-8')
    assert cli('insert', '--kb', 'demo', '--source-root', str(site), '--file', str(new))['status'] == 'activated'
