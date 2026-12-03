"""Read-only status subprocess against isolated synthetic roots."""
import hashlib
import json
import os
import subprocess
import sys

import pytest
from test_r2a6_subprocess_cli import offline_cli
from test_r2a8_production_registry import production
from test_r2a8_production_pending import http_state


def invoke(root, action, kb='demo', *extra):
    return subprocess.run([sys.executable,'-B',str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'),action,'--storage-root',str(root),'--kb',kb,*extra],
                          capture_output=True,text=True,timeout=35)


def test_status_and_plan_subprocess_are_read_only(offline_cli):
    parent, root, run = offline_cli
    run('init', '--kb', 'demo')
    run('new', '--kb', 'demo')
    document = parent/'flat.md'
    document.write_text('# safe synthetic',encoding='utf-8')
    assert run('insert','--kb','demo','--file',str(document))['status']=='activated'
    registry=root/'registry.sqlite3'
    before=hashlib.sha256(registry.read_bytes()).hexdigest()
    for action in ('b3-status','b3-plan'):
        p=invoke(root,action)
        assert p.returncode==0,(p.stdout,p.stderr)
        result=json.loads(p.stdout)
        assert result['read_only'] and not result['destructive_ready'] and not result['live_index_checked']
        assert result['manifest']['format']=='arp-publication-v1' and result['kb_id']=='demo'
        assert result['head_revision']==1 and result['active_sessions']==0
        assert result['index']['live_owner_verified'] is False
        assert bool(result.get('plan')) == (action=='b3-plan')
    assert hashlib.sha256(registry.read_bytes()).hexdigest()==before
    from agentic_rag.offline_cli import workflow
    from agentic_rag.registry import maintenance_admission
    flow=workflow(str(root))
    maintenance_admission.install(flow.pub)
    token=maintenance_admission.close(flow.pub,'demo')
    before_gate=hashlib.sha256(registry.read_bytes()).hexdigest()
    gated=invoke(root,'b3-status')
    assert gated.returncode==0,(gated.stdout,gated.stderr)
    report=json.loads(gated.stdout)
    assert report['admission_gate']=={'epoch':token['epoch'],'closed':1}
    assert report['tracked_leases']==[] and not report['destructive_ready']
    assert hashlib.sha256(registry.read_bytes()).hexdigest()==before_gate
    maintenance_admission.reopen(flow.pub,token)
    before=hashlib.sha256(registry.read_bytes()).hexdigest()
    p=invoke(root,'b3-status','demo','--force')
    assert p.returncode==2 and 'accepts only' in p.stderr
    assert hashlib.sha256(registry.read_bytes()).hexdigest()==before


def test_status_refuses_unmarked_and_foreign_roots(offline_cli):
    parent, root, run=offline_cli
    p=invoke(root,'b3-status')
    assert p.returncode==2
    assert not root.exists()
    p=invoke(parent.parent.parent.parent,'b3-status')
    assert p.returncode==2


def test_status_production_b_v2_and_schema_tamper(production,http_state):
    from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
    from agentic_rag.pending_cli_workflow import DirectoryInput, execute_batch
    from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
    from agentic_rag.registry.link_snapshots import analyze_production
    parent,marker,pub,prep=production
    _,transport=http_state
    backend=ProductionPendingBackend(prep,url='http://127.0.0.1:9200',namespace=marker['namespace'],
                                     cluster_uuid=marker['cluster_uuid'],enabled=True,_transport=transport)
    try:
        root=parent/'site';(root/'nested').mkdir(parents=True)
        (root/'index.html').write_text('<a href="nested/page.md">x</a>',encoding='utf-8')
        (root/'nested'/'page.md').write_text('# page',encoding='utf-8')
        workflow = PendingPublicationWorkflow(prep, experimental_relations=True)
        selection = [DirectoryInput(root / name, name) for name in ('index.html', 'nested/page.md')]
        result = execute_batch(workflow, kb_id='demo', action='insert', selection=selection, source_root=root)
        assert result['status'] == 'activated'
        analyze_production(pub, 'demo', backend, expected_publication_id=result['publication_id'])
        before=pub.get_head('demo')
        result=invoke(prep.store.root,'b3-status')
        assert result.returncode==0,(result.stdout,result.stderr)
        data=json.loads(result.stdout)
        assert data['mode']=='production' and data['manifest']['format']=='arp-publication-v2'
        assert data['source_root']['root_id']==data['manifest']['source_root_id']
        assert data['b2_snapshot_count']==1 and data['version_root_count']==2 and data['index']['index_uuid']
        assert not data['index']['live_owner_verified'] and not data['destructive_ready']
        assert pub.get_head('demo')==before
        with pub.registry.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('DROP TRIGGER b2_link_update')
            db.commit()
        bad=invoke(prep.store.root,'b3-status')
        assert bad.returncode==2 and 'Unknown B2' in bad.stderr
        assert pub.get_head('demo')==before
    finally:
        backend.close()


def test_status_refuses_sidecar_without_removing_it(offline_cli):
    parent, root, run = offline_cli
    run('init', '--kb', 'demo')
    run('new', '--kb', 'demo')
    sidecar=root/'registry.sqlite3-wal'
    sidecar.write_bytes(b'synthetic sidecar')
    before=(root/'registry.sqlite3').read_bytes()
    p=invoke(root,'b3-status')
    assert p.returncode == 2 and 'sidecars' in p.stderr
    assert sidecar.read_bytes()==b'synthetic sidecar'
    assert (root/'registry.sqlite3').read_bytes()==before
