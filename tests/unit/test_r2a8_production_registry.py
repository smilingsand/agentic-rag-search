"""R2a-8 production-mode Pending preparation on new synthetic registries."""
import pytest

from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.indexing.index_scope import initialize_scope
from agentic_rag.ingestion.pending_c import PendingCPreparation
from agentic_rag.kb_lifecycle import create_kb
from agentic_rag.kb_storage import _isolated_targets
from agentic_rag.publication.index_validation import IndexNotVerified
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.indexing.offline_generation import OfflineGenerationVerifier
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.migrations import RegistrySchemaError
from test_r2a3_pending_publication import MemoryIndex
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import migrations
from agentic_rag.registry import pending_preparation_schema as rev1, pending_publication_schema as rev2
from agentic_rag.registry import pending_production_schema as rev3
from agentic_rag.registry.pending import PendingService
from test_m2_a_publication import forbid_network


@pytest.fixture
def production(tmp_path_factory):
    parent=tmp_path_factory.mktemp('x');root=parent/'k'
    marker=initialize_scope(str(root),cluster_uuid='synthetic-cluster')
    rev3.install(str(root),namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True)
    rev3.install(str(root),namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True)
    registry,store=_isolated_targets(str(root))
    create_kb(registry,store,kb_id='demo',namespace=marker['namespace'])
    pub=PublicationService(registry,store)
    pending=PendingService.for_isolated_production(pub,ttl_us=3_600_000_000,namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=True)
    return parent,marker,pub,PendingCPreparation(pending)


def test_production_changeset_prepares_but_cannot_publish(production):
    parent,marker,pub,prep=production
    source=parent/'a.md';data=b'# Production mode synthetic';source.write_bytes(data)
    head=pub.get_head('demo')
    cs=prep.pending.register('demo',expected_head=head,changes=[dict(action='insert',name='a.md',source_sha256=digest(data),processing_profile='markdown')])
    prep.enable('demo',cs)
    ticket=prep.work_item('demo',cs,'a.md')
    prep.parse_item(prep.capture_source(ticket,source))
    spec=build_candidate_spec(prep,'demo',cs)
    assert spec.base==head and len(spec.entries)==1
    pub._backend=OfflineGenerationVerifier(pub.store,MemoryIndex())
    with pytest.raises(RegistryConflict,match='scoped production full-generation verifier'):
        PendingPublicationWorkflow(prep)
    with pytest.raises(IndexNotVerified,match='Production requires'):
        pub._proof(None,marker['namespace'])
    assert pub.get_head('demo')==head and head.active_publication_id is None
    with pub.registry.connection() as db:
        assert db.execute('PRAGMA user_version').fetchone()[0]==6
        assert db.execute('PRAGMA foreign_keys').fetchone()[0]==1
        assert not db.execute('PRAGMA foreign_key_check').fetchall()
        assert db.execute('SELECT checksum FROM schema_migrations WHERE version=6').fetchone()[0]==migrations._V6_CHECKSUM
        assert tuple(db.execute('SELECT * FROM pending_preparation_migrations').fetchone())==(1,rev1.BASE_SHA256,rev1.EXTENSION_SHA256)
        assert tuple(db.execute('SELECT * FROM pending_publication_migration').fetchone())==(2,rev1.EXTENSION_SHA256,rev2.CHECKSUM)
        assert tuple(db.execute('SELECT * FROM r2a8_production_migration').fetchone())==(3,rev2.CHECKSUM,rev3.CHECKSUM)
        assert rev1.preparation_enabled(db)
        assert db.execute('SELECT count(*) FROM publication_validations').fetchone()[0]==0


def test_production_permission_and_schema_drift_fail_closed(production):
    parent,marker,pub,prep=production
    with pytest.raises(RegistryConflict,match='authorization'):
        PendingService.for_isolated_production(pub,ttl_us=1000,namespace=marker['namespace'],cluster_uuid=marker['cluster_uuid'],enabled=False)
    with pytest.raises(RegistrySchemaError,match='marker differs'):
        PendingService.for_isolated_production(pub,ttl_us=1000,namespace=marker['namespace'],cluster_uuid='wrong',enabled=True)
    # Only this freshly created synthetic registry is modified; no triggers are disabled in the implementation.
    with pub.registry.connection() as db:
        db.execute('BEGIN IMMEDIATE');db.execute('DROP TRIGGER pending_result_v1');db.commit()
    with pytest.raises(RegistrySchemaError,match='constraints'):
        prep.pending._check_offline_paths()
    assert pub.get_head('demo').active_publication_id is None


def test_unbound_production_pending_service_fails_closed(production):
    _,_,pub,_=production
    with pytest.raises(RegistryConflict,match='offline-test'):
        PendingService(pub,ttl_us=1000)._check_offline_paths()


def test_production_prepare_cli_independent_processes(tmp_path_factory):
    import json, os, subprocess, sys
    parent=tmp_path_factory.mktemp('c');root=parent/'k'
    (parent/'sitecustomize.py').write_text("import socket\ndef deny(*a,**k): raise AssertionError('network forbidden')\nsocket.socket.connect=deny\nsocket.create_connection=deny\n",encoding='utf-8')
    env={k:v for k,v in os.environ.items() if not k.startswith(('RAG_','ARP_','OPENSEARCH_','POSTGRES_','OPENAI_','LLM_','TEST_LLM_'))}
    env.update(PYTHONPATH=str(parent),PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1')
    def run(*args):
        p=subprocess.run([sys.executable,'-B',str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'),*args,'--storage-root',str(root),'--production-prepare-only','--cluster-uuid','synthetic-cluster'],capture_output=True,text=True,env=env,timeout=90)
        assert p.returncode==0,(p.stdout,p.stderr)
        return json.loads(p.stdout)
    init=run('init','--kb','demo','--enable-production-bootstrap');ns=init['namespace']
    assert init['status']=='initialized' and init['published'] is False
    assert run('new','--kb','demo','--namespace',ns)['status']=='created'
    (parent/'a.md').write_bytes(b'# alpha')
    (parent/'b.md').write_bytes(b'# beta')
    result=run('insert','--kb','demo','--namespace',ns,'--file',str(parent/'*.md'))
    assert result['status']=='prepared' and result['selected_documents']==2 and result['published'] is False
    registry,_=_isolated_targets(str(root))
    with registry.connection() as db:
        assert tuple(db.execute("SELECT active_publication_id,revision FROM kb_heads WHERE kb_id='demo'").fetchone())==(None,0)
        assert db.execute('SELECT count(*) FROM publication_validations').fetchone()[0]==0
