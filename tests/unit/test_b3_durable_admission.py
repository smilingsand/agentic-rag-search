"""Isolated durable operation admission; not a production drain proof."""
import json
import subprocess
import sys

import pytest
from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.registry import maintenance_admission
from agentic_rag.registry.migrations import RegistrySchemaError
from agentic_rag.sessions import SessionService
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf, prepared


def child(code, *args):
    return subprocess.Popen([sys.executable, '-u', '-B', '-c', code, *map(str,args)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_real_query_lease_blocks_cross_process_maintenance(wf, tmp_path):
    pin = prepared(wf, tmp_path / 'a.md', b'# synthetic')
    wf.build(pin)
    assert wf.publish(pin).status == 'activated'
    service = SessionService.for_offline_tests(wf.pub.registry,wf.pub.store,wf.backend)
    session = service.create_session('c', operation_id='owner', token='x'*40)
    maintenance_admission.install(wf.pub)
    index_file = tmp_path/'i.json'
    index_file.write_text(json.dumps(wf.backend.io.indices), encoding='utf-8')
    code = r"""
import json,sys
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.sessions import SessionService
class Index:
    cluster_uuid='isolated-cluster'
    def __init__(self,p): self.indices=json.load(open(p,encoding='utf-8'))
    def read(self,target): return self.indices[target.physical_index_name]
reg=Registry(sys.argv[1]); store=AssetStore(sys.argv[2])
s=SessionService.for_offline_tests(reg,store,OfflineGenerationVerifier(store,Index(sys.argv[3])))
scope=s.resolve_session('c',sys.argv[4],token='x'*40)
with s._query_operation('c',scope,token='x'*40):
    print('active',flush=True)
    input()
print('finished',flush=True)
"""
    proc=child(code,wf.pub.registry.path,wf.pub.store.root,index_file,session.session_id)
    try:
        assert proc.stdout.readline().strip() == 'active'
        token=maintenance_admission.close(wf.pub,'c')
        assert maintenance_admission.status(wf.pub,token)=={'tracked_operations':1,'destructive_ready':False}
        with wf.pub.registry.connection() as db:
            assert db.execute("SELECT epoch FROM b3_admission_leases WHERE kb_id='c'").fetchone()[0] == token['epoch'] - 1
        with pytest.raises(RegistrySchemaError,match='not drained'):
            maintenance_admission.reopen(wf.pub,token)
        with pytest.raises(RegistrySchemaError,match='closed'):
            service.create_session('c',operation_id='blocked',token='y'*40)
        scope = service.resolve_session('c',session.session_id,token='x'*40)
        with pytest.raises(RegistrySchemaError,match='closed'):
            with service._query_operation('c',scope,token='x'*40):
                pass
        with pytest.raises(RegistrySchemaError,match='closed'):
            with maintenance_admission.operation(wf.pub,'c','publish'):
                pass
        with maintenance_admission.operation(wf.pub,'other','query'):
            pass
        with pytest.raises(RegistrySchemaError,match='Legacy maintenance'):
            service.begin_maintenance('c',single_owner=True)
        proc.stdin.write('done\n'); proc.stdin.flush()
        out,err=proc.communicate(timeout=30)
        assert proc.returncode==0,(out,err)
        assert maintenance_admission.status(wf.pub,token)['tracked_operations']==0
        wrong=dict(token,epoch=token['epoch']+1)
        with pytest.raises(RegistrySchemaError,match='owner or epoch'):
            maintenance_admission.reopen(wf.pub,wrong)
        maintenance_admission.reopen(wf.pub,token)
        with maintenance_admission.operation(wf.pub,'c','query'):
            with wf.pub.registry.connection() as db:
                assert db.execute("SELECT epoch FROM b3_admission_leases WHERE kb_id='c'").fetchone()[0] == token['epoch']
    finally:
        if proc.poll() is None:
            proc.terminate(); proc.communicate(timeout=10)


def test_crashed_child_lease_is_never_expired(wf):
    maintenance_admission.install(wf.pub)
    code = r"""
import sys
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry, maintenance_admission
from agentic_rag.publication.service import PublicationService
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
r=Registry(sys.argv[1]); s=AssetStore(sys.argv[2])
p=PublicationService.for_offline_tests(r,s,OfflineGenerationVerifier(s,object()))
with maintenance_admission.operation(p,'c','publish'):
    print('active',flush=True)
    input()
"""
    proc=child(code,wf.pub.registry.path,wf.pub.store.root)
    try:
        assert proc.stdout.readline().strip() == 'active'
        token=maintenance_admission.close(wf.pub,'c')
        proc.terminate();proc.communicate(timeout=10)
        assert maintenance_admission.status(wf.pub,token)=={'tracked_operations':1,'destructive_ready':False}
        with pytest.raises(RegistrySchemaError,match='not drained'):
            maintenance_admission.reopen(wf.pub,token)
    finally:
        if proc.poll() is None:
            proc.terminate();proc.communicate(timeout=10)


def test_closed_gate_blocks_real_pending_publish(wf,tmp_path):
    pin=prepared(wf,tmp_path/'a.md',b'# publish')
    wf.build(pin)
    maintenance_admission.install(wf.pub)
    token=maintenance_admission.close(wf.pub,'c')
    before=wf.pub.get_head('c')
    with pytest.raises(RegistrySchemaError,match='closed'):
        wf.publish(pin)
    assert wf.pub.get_head('c')==before
    assert maintenance_admission.status(wf.pub,token)['destructive_ready'] is False
    maintenance_admission.reopen(wf.pub,token)
    assert wf.publish(pin).status == 'activated'


def test_schema_tamper_and_legacy_drop_rejected(wf):
    from agentic_rag.registry import offline_drop_gate
    maintenance_admission.install(wf.pub)
    maintenance_admission.install(wf.pub)
    with wf.pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        offline_drop_gate.install(db)
        with pytest.raises(RegistrySchemaError, match='partial durable admission'):
            offline_drop_gate.close(db,'c')
        assert not db.execute("SELECT 1 FROM offline_drop_gates WHERE kb_id='c'").fetchone()
        db.execute('DROP TRIGGER b3_admission_lease_delete')
        with pytest.raises(RegistrySchemaError, match='definitions or checksum'):
            maintenance_admission.verify(db)
        db.rollback()
    with wf.pub.registry.connection() as db:
        maintenance_admission.verify(db)


def test_terminated_gate_owner_leaves_closed_epoch(wf):
    maintenance_admission.install(wf.pub)
    code = r"""
import json,sys
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry,maintenance_admission
from agentic_rag.publication.service import PublicationService
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
r=Registry(sys.argv[1]);s=AssetStore(sys.argv[2])
p=PublicationService.for_offline_tests(r,s,OfflineGenerationVerifier(s,object()))
print(json.dumps(maintenance_admission.close(p,'c')),flush=True)
input()
"""
    proc=child(code,wf.pub.registry.path,wf.pub.store.root)
    try:
        token=json.loads(proc.stdout.readline())
        proc.terminate();proc.communicate(timeout=10)
        assert not maintenance_admission.status(wf.pub,token)['destructive_ready']
        with pytest.raises(RegistrySchemaError,match='owner or epoch'):
            maintenance_admission.reopen(wf.pub,dict(token,owner_id='different'))
        with pytest.raises(RegistrySchemaError,match='closed'):
            with maintenance_admission.operation(wf.pub,'c','query'):
                pass
        with wf.pub.registry.connection() as db:
            assert tuple(db.execute("SELECT epoch,closed FROM b3_admission_gate WHERE kb_id='c'").fetchone()) == (token['epoch'],1)
    finally:
        if proc.poll() is None:
            proc.terminate();proc.communicate(timeout=10)
