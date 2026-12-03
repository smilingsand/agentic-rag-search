"""The opted-in gate covers managed batch and standalone index build."""
import json
import subprocess
import sys

import pytest
from agentic_rag.pending_cli_workflow import execute_batch
from agentic_rag.registry import maintenance_admission
from agentic_rag.registry.migrations import RegistrySchemaError
from test_m2_a_publication import forbid_network, platform
from test_r2a3_pending_publication import wf, prepared
from test_r2a2_pending_c import batch, content


def test_closed_gate_blocks_batch_and_index_build(wf,tmp_path):
    pin=prepared(wf,tmp_path/'a.md',b'# synthetic')
    maintenance_admission.install(wf.pub)
    token=maintenance_admission.close(wf.pub,'c')
    head=wf.pub.get_head('c')
    with pytest.raises(RegistrySchemaError,match='closed'):
        execute_batch(wf,kb_id='c',action='insert',selection=())
    with pytest.raises(RegistrySchemaError,match='closed'):
        wf.build(pin)
    assert wf.pub.get_head('c') == head
    assert not wf.backend.io.indices
    assert not maintenance_admission.status(wf.pub,token)['destructive_ready']
    maintenance_admission.reopen(wf.pub,token)
    wf.build(pin)
    assert wf.publish(pin).status == 'activated'


def test_cross_process_capture_lease_drains_and_new_writers_rejected(wf,tmp_path):
    source=tmp_path/'a.md'; source.write_bytes(b'# synthetic')
    cs=batch(wf.prep,[content('a.md',source.read_bytes())])
    ticket=wf.prep.work_item('c',cs,'a.md')
    maintenance_admission.install(wf.pub)
    code=r"""
import sys
from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry.pending import PendingService
from agentic_rag.ingestion import pending_c
from agentic_rag.ingestion.pending_c import PendingCPreparation,WorkPin
r=Registry(sys.argv[1]);s=AssetStore(sys.argv[2])
p=PublicationService.for_offline_tests(r,s,OfflineGenerationVerifier(s,object()))
prep=PendingCPreparation(PendingService(p,ttl_us=3600000000))
original=pending_c.capture
def barrier(path):
    print('capture_active',flush=True)
    input()
    return original(path)
pending_c.capture=barrier
prep.capture_source(WorkPin.model_validate_json(sys.argv[3]),sys.argv[4])
print('capture_finished',flush=True)
"""
    proc=subprocess.Popen([sys.executable,'-u','-B','-c',code,str(wf.pub.registry.path),str(wf.pub.store.root),
                           ticket.model_dump_json(),str(source)],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True)
    try:
        assert proc.stdout.readline().strip()=='capture_active'
        token=maintenance_admission.close(wf.pub,'c')
        assert maintenance_admission.status(wf.pub,token)['tracked_operations']==1
        with pytest.raises(RegistrySchemaError,match='not drained'):
            maintenance_admission.reopen(wf.pub,token)
        for fn in (lambda: wf.prep.pending.register('c',expected_head=wf.pub.get_head('c'),changes=[content('new.md',b'n')]),
                   lambda: wf.prep.enable('c',cs),
                   lambda: wf.prep.work_item('c',cs,'a.md'),
                   lambda: wf.prep.capture_source(ticket,source),
                   lambda: wf.prep.parse_item(ticket),
                   lambda: wf.prepare('c',cs,None)):
            with pytest.raises(RegistrySchemaError,match='closed'): fn()
        other=wf.prep.pending.register('other',expected_head=wf.pub.get_head('other'),changes=[content('other.md',b'other')])
        assert other
        proc.stdin.write('continue\n');proc.stdin.flush()
        out,err=proc.communicate(timeout=40)
        assert proc.returncode==0,(out,err)
        assert maintenance_admission.status(wf.pub,token)['tracked_operations']==0
        assert wf.pub.get_head('c').active_publication_id is None
        maintenance_admission.reopen(wf.pub,token)
    finally:
        if proc.poll() is None:
            proc.terminate();proc.communicate(timeout=10)


def test_closed_gate_blocks_direct_sealed_recovery(wf,tmp_path):
    pin=prepared(wf,tmp_path/'a.md',b'# synthetic')
    wf.build(pin)
    maintenance_admission.install(wf.pub)
    token=maintenance_admission.close(wf.pub,'c')
    with pytest.raises(RegistrySchemaError,match='closed'):
        wf.recover_sealed_build(pin)
    assert wf.pub.get_head('c').active_publication_id is None
    maintenance_admission.reopen(wf.pub,token)
    assert wf.publish(pin).status=='activated'
