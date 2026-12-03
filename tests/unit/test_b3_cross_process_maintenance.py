"""Cross-process admission ownership; does not prove remote calls are drained."""
import subprocess
import sys

from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf


def test_other_process_cannot_open_admit_or_steal_gate(wf):
    owner = SessionService.for_offline_tests(wf.pub.registry, wf.pub.store, wf.backend)
    assert owner.begin_maintenance('c', single_owner=True) is True
    code = r"""
import sys
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.sessions import SessionService
from agentic_rag.registry.session_maintenance import require_open, require_not_draining
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.publication.index_validation import IndexNotVerified
reg, store = Registry(sys.argv[1]), AssetStore(sys.argv[2])
service = SessionService.for_offline_tests(reg, store, OfflineGenerationVerifier(store, object()))
def must_block(fn, text):
    try: fn()
    except RegistrySchemaError as exc:
        assert text in str(exc), str(exc)
    else: raise AssertionError('operation unexpectedly allowed: ' + text)
must_block(lambda: service.begin_maintenance('c', single_owner=True), 'another process')
must_block(lambda: service.end_maintenance('c', single_owner=True), 'another process')
must_block(lambda: service.create_session('c', operation_id='child', token='x'*40), 'maintenance')
with reg.connection() as db:
    must_block(lambda: require_not_draining(db, 'c'), 'draining')
    require_open(db, 'other')
    require_not_draining(db, 'other')
try: service.create_session('other', operation_id='child-other', token='x'*40)
except IndexNotVerified as exc: assert 'no ACTIVE' in str(exc)
else: raise AssertionError('empty KB unexpectedly has an active publication')
print('cross-process gate verified')
"""
    result = subprocess.run([sys.executable, '-B', '-c', code, str(wf.pub.registry.path),
                             str(wf.pub.store.root)], capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert 'cross-process gate verified' in result.stdout
    with wf.pub.registry.connection() as db:
        assert tuple(db.execute("SELECT state FROM b3_maintenance WHERE kb_id='c'").fetchone()) == ('ready',)
    owner.end_maintenance('c', single_owner=True)
