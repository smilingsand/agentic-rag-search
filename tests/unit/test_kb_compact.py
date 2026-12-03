"""ACTIVE snapshot compaction: synthetic Registry/bytes and MockTransport only."""
import hashlib
import json
from types import SimpleNamespace as NS
import httpx
import pytest
from agentic_rag.assets import AssetStore, AssetIntegrityError
from agentic_rag.domain.contracts import Document, KnowledgeBase, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow
from agentic_rag.registry import Registry
from agentic_rag.kb_compact import compact, _filename
from test_m3_a_http import fake_state, UUID


@pytest.fixture(scope='module')
def source(tmp_path_factory):
    import socket
    import agentic_rag.kb_admin as cli
    import agentic_rag.indexing.generation_http as module
    from agentic_rag.publication.bootstrap import bootstrap_new_registry
    patch = pytest.MonkeyPatch()
    def forbidden(*a, **kw): raise AssertionError('Real network forbidden')
    patch.setattr(socket.socket,'connect',forbidden)
    patch.setattr(socket,'create_connection',forbidden)
    root = tmp_path_factory.mktemp('c')
    original_check = Registry._check_path
    def check(registry):
        assert registry.path.is_relative_to(root), 'Real Registry forbidden'
        original_check(registry)
    patch.setattr(Registry,'_check_path',check)
    registry, store = Registry(root/'k'/'registry.sqlite3'), AssetStore(root/'k')
    bootstrap_new_registry(kb_id='s',namespace='a'*32,registry=registry,store=store,enabled=True)
    persistence = DocumentPersistence(registry,store)
    def add(doc, version='v1', data=None, previous=None):
        register_c_document(persistence,document=Document(kb_id='s',document_id=doc,source_locator=doc+'.md'),
            version_id=version,revision_id='r1',source=data or ('# Original '+doc).encode(),extension='md',
            previous_version_id=previous)
    for i in range(8): add('d'+str(i))
    states = {}
    def handler(req):
        if req.url.path == '/':
            return httpx.Response(200,json={'cluster_uuid':'test-cluster','version':{'distribution':'opensearch'}})
        index = (json.loads(req.content.splitlines()[0])['create']['_index'] if req.url.path=='/_bulk'
                 else req.url.path.split('/')[1])
        if index not in states: states[index] = fake_state(index)
        return states[index][1].handler(req)
    transport = httpx.MockTransport(handler)
    original = module.httpx.Client
    patch.setattr(module.httpx,'Client',lambda *a,**kw: original(*a,**dict(kw,transport=transport)))
    patch.setattr(cli,'_service',lambda create: persistence)
    for key,value in dict(ARP_INDEX_ALLOWED_KB='s',ARP_INDEX_NAMESPACE='a'*32,
        ARP_OPENSEARCH_URL='http://127.0.0.1:9210',ARP_OPENSEARCH_CLUSTER_UUID='test-cluster').items():
        patch.setenv(key,value)
    service = PublicationService(registry,store)
    def publish(number, deleting=None):
        definition = IndexDefinition(kb_id='s',index_definition_id='bm25-m3a-v1',backend='opensearch',strategy='bm25',schema_version='1')
        generation = IndexGeneration(kb_id='s',generation_id='g'+str(number),index_definition_id=definition.index_definition_id,
            schema_version='1',generation_number=number,physical_index_name=physical_index_name(definition,number))
        m = prepare_full_kb_candidate(service,definition=definition,generation=generation,publication_id='p'+str(number),
            expected_head=service.get_head('s'),delete_document_id=deleting)
        workflow = ProductionWorkflow(PublicationService(registry,store))
        token = workflow.create(kb_id='s',publication_id=m.publication_id,action='delete' if deleting else 'insert',cluster_uuid='test-cluster')
        workflow.build_index(kb_id='s',workflow_id=token,url='http://127.0.0.1:9210',write_authorized=True)
        workflow.publish(kb_id='s',workflow_id=token,url='http://127.0.0.1:9210')
        return m
    try:
        publish(1)
        publish(2,'d0')
        add('d1','v2',b'# Published update','v1')
        active = publish(3)
        add('d1','v3',b'# Unpublished update','v2')
        add('pending')
        yield NS(p=persistence,registry=registry,store=store,service=service,manifest=active,
                 head=service.get_head('s'),cli=cli,states=states)
    finally:
        patch.undo()


def kb_rows(s):
    with s.registry.connection() as db:
        names=[r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        result = {}
        for name in names:
            if any(r[1]=='kb_id' for r in db.execute(f'PRAGMA table_info("{name}")')):
                rows = [tuple(r) for r in db.execute(f'SELECT * FROM "{name}" WHERE kb_id=?', ('s',))]
                if rows: result[name] = rows
        return result


def call(s,capsys,*args):
    code=s.cli._legacy_main(list(args));out=capsys.readouterr()
    return code,json.loads(out.out),out.err


def test_active_only_prepare_and_separate_index_publish(source,capsys,monkeypatch):
    s=source
    before=kb_rows(s)
    files={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in s.store.root.rglob('*') if p.is_file()}
    code,plan,err=call(s,capsys,'compact','--source-kb','s','--kb','c','--dry-run')
    assert code==0 and not err and plan['summary']['outcome']=='dry_run'
    assert plan['compact']['input_document_count']==7
    assert {d['name'] for d in plan['compact']['selection']}=={f'd{i}.md' for i in range(1,8)}
    assert next(d for d in plan['compact']['selection'] if d['name']=='d1.md')['source_version_id']=='v2'
    assert files=={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in s.store.root.rglob('*') if p.is_file()}
    code,result,err=call(s,capsys,'compact','--source-kb','s','--kb','c','--until','parse')
    assert code==0 and result['stage']=='parsed'
    assert result['summary']['documents']==dict(total=7,succeeded=7,failed=0)
    token=result['workflow_id'];assert json.loads(err)['workflow_id']==token
    with pytest.raises(SystemExit) as exc:
        s.cli._legacy_main(['insert','--kb','c','--from','index','--workflow',token])
    assert exc.value.code==2;capsys.readouterr()
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','c')
    assert call(s,capsys,'insert','--kb','c','--from','index','--until','index','--workflow',token,'--enable-production-indexing')[0]==0
    workflow=ProductionWorkflow(PublicationService(s.registry,s.store))
    row=workflow.get(kb_id='c',workflow_id=token)
    # A fresh publish rejects a changed write block, while the old KB stays usable.
    state=s.states[row['physical_index_name']][0];state['blocked']=False
    with pytest.raises(SystemExit):
        call(s,capsys,'insert','--kb','c','--from','publish','--workflow',token,'--enable-production-indexing')
    capsys.readouterr();assert s.service.get_head('s')==s.head
    state['blocked']=True
    assert call(s,capsys,'insert','--kb','c','--from','publish','--workflow',token,'--enable-production-indexing')[0]==0
    m=s.service.get_manifest('c',s.service.get_head('c').active_publication_id)
    assert len(m.entries)==7 and all(e.version.previous_version_id is None for e in m.entries)
    assert all(e.document.document_id.startswith('doc-') and e.version.source_asset.kb_id=='c' for e in m.entries)
    expected={e.document.source_locator:e.version.source_sha256 for e in s.manifest.entries}
    assert {e.document.source_locator:e.version.source_sha256 for e in m.entries}==expected
    indexed = s.states[row['physical_index_name']][0]['documents']
    assert len(indexed)==7
    expected_texts = {s.store.read_asset('s',e.units[0].ref.content_asset).decode('utf-8') for e in s.manifest.entries}
    assert {doc['text'] for doc in indexed.values()} == expected_texts
    assert all('Unpublished' not in doc['text'] and 'pending' not in doc['text'] for doc in indexed.values())
    assert kb_rows(s)==before and s.service.get_manifest('s','p3')==s.manifest
    assert s.service.get_head('s')==s.head
    with pytest.raises(SystemExit):
        s.cli._legacy_main(['compact','--source-kb','s','--kb','C','--dry-run'])
    capsys.readouterr()


def test_invalid_targets_before_writes(source,capsys):
    s=source;before=kb_rows(s)
    for target in ('s','S','../bad','bad/name'):
        with pytest.raises(SystemExit) as exc:
            s.cli._legacy_main(['compact','--source-kb','s','--kb',target])
        assert exc.value.code==2;capsys.readouterr()
    assert kb_rows(s)==before


@pytest.mark.parametrize('failure',['head','head_before_create','manifest','asset'])
def test_snapshot_failure_has_no_target(source,monkeypatch,failure):
    s=source
    if failure in ('head','head_before_create'):
        original=PublicationService.get_head;calls=[]
        def changed(service,kb):
            row=original(service,kb);calls.append(1)
            return row if len(calls)<(2 if failure=='head' else 3) else row.model_copy(update={'revision':row.revision+1})
        monkeypatch.setattr(PublicationService,'get_head',changed)
    elif failure=='manifest':
        monkeypatch.setattr(PublicationService,'get_manifest',lambda *a: (_ for _ in ()).throw(ValueError('Manifest mismatch')))
    else:
        original=s.store.read_asset_with_kind
        def corrupt(kb,ref):
            if ref.asset_id.startswith('source-'): raise AssetIntegrityError('Synthetic bad source hash')
            return original(kb,ref)
        monkeypatch.setattr(s.store,'read_asset_with_kind',corrupt)
    with pytest.raises((ValueError,AssetIntegrityError)):
        compact(s.p,source_kb='s',target_kb='f',announce=lambda t:pytest.fail('No token'))
    with s.registry.connection() as db:
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='f'").fetchone() is None


def test_parse_failure_is_partial_target_only(source,monkeypatch):
    from agentic_rag.ingestion.parsers import LocalTextParser
    before=kb_rows(source)
    def fail(*a):raise ValueError('Synthetic parse failure')
    monkeypatch.setattr(LocalTextParser,'parse',fail)
    result=compact(source.p,source_kb='s',target_kb='e',announce=lambda t:pytest.fail('No token'))
    assert result['status']=='failed' and 'workflow_id' not in result
    assert kb_rows(source)==before and source.service.get_head('e').active_publication_id is None


@pytest.mark.parametrize('name',['../a.md','a/b.md','A?.md','a[1].md','a%.md','con.md','LPT1.pdf','a.docx ','a.txt','a.md.'])
def test_unsafe_export_names(name):
    with pytest.raises(ValueError): _filename(Document(kb_id='s',document_id='d',source_locator=name))


def test_empty_target_no_active_and_mapping_ambiguity(source,monkeypatch):
    from agentic_rag.kb_lifecycle import create_kb
    s=source
    create_kb(s.registry,s.store,kb_id='z',kb_type='C')
    with pytest.raises(ValueError,match='new KB'):
        compact(s.p,source_kb='s',target_kb='z',announce=lambda t:None)
    with pytest.raises(ValueError,match='no ACTIVE'):
        compact(s.p,source_kb='z',target_kb='u',announce=lambda t:None)
    s.store._directory(s.store.root/s.store._kb('j'))
    with pytest.raises(ValueError,match='directory already exists'):
        compact(s.p,source_kb='s',target_kb='j',announce=lambda t:None)
    # Exercise the duplicate export mapping guard without corrupting the source
    # fixture's already sealed immutable Manifest.
    monkeypatch.setattr('agentic_rag.kb_compact._filename',lambda doc:'same.md')
    with pytest.raises(ValueError,match='ambiguous'):
        compact(s.p,source_kb='s',target_kb='u',announce=lambda t:None)
    assert s.service.get_head('s')==s.head


@pytest.mark.parametrize('flags',[['--until','intake'],['--from','index'],['--from','parse'],['--from','intake'],['--from','publish','--until','index']])
def test_cli_stages_reject_before_storage(monkeypatch,flags):
    import agentic_rag.kb_admin as cli
    monkeypatch.setattr(cli,'_service',lambda *a:pytest.fail('Must reject before storage'))
    with pytest.raises(SystemExit) as exc:
        cli._legacy_main(['compact','--source-kb','s','--kb','c',*flags])
    assert exc.value.code==2


@pytest.mark.parametrize('name',['a.md','b.pdf','c.docx','some spaces.md'])
def test_supported_names(name):
    assert _filename(Document(kb_id='s',document_id='d',source_locator=name))==name


@pytest.mark.parametrize('from_stage,until,expected',[(None,'publish',('parse','index','publish')),
    (None,'parse',('parse',)),(None,'index',('parse','index')),('index','index',('index',)),
    ('index','publish',('index','publish')),('publish','publish',('publish',))])
def test_compact_stage_plans(from_stage,until,expected):
    from agentic_rag.kb_compact import compact_plan
    assert compact_plan(from_stage,until).stages==expected


def test_default_auth_and_dry_run_before_creating(source,capsys,monkeypatch):
    s=source;before=kb_rows(s)
    for args in ([],['--enable-production-indexing']):
        with pytest.raises(SystemExit) as exc:
            s.cli._legacy_main(['compact','--source-kb','s','--kb','b',*args])
        assert exc.value.code==2;capsys.readouterr()
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','b')
    for variable,value in [('ARP_INDEX_NAMESPACE','b'*32),('ARP_OPENSEARCH_CLUSTER_UUID','wrong'),
                           ('ARP_OPENSEARCH_URL','http://example.com:9210')]:
        with monkeypatch.context() as m:
            m.setenv(variable,value)
            with pytest.raises(SystemExit):
                s.cli._legacy_main(['compact','--source-kb','s','--kb','b','--enable-production-indexing'])
            capsys.readouterr()
        assert s.service.get_head('s')==s.head
    with s.registry.connection() as db:
        assert db.execute("SELECT 1 FROM knowledge_bases WHERE kb_id='b'").fetchone() is None
    monkeypatch.delenv('ARP_INDEX_NAMESPACE')
    monkeypatch.delenv('ARP_OPENSEARCH_URL')
    monkeypatch.delenv('ARP_OPENSEARCH_CLUSTER_UUID')
    files={str(p):p.read_bytes() for p in s.store.root.rglob('*') if p.is_file()}
    code,result,err=call(s,capsys,'compact','--source-kb','s','--kb','b','--dry-run','--enable-production-indexing')
    assert code==0 and not err and result['plan']==['parse','index','publish']
    assert files=={str(p):p.read_bytes() for p in s.store.root.rglob('*') if p.is_file()}
    assert kb_rows(s)==before


def test_default_full_publish_and_preexisting_target(source,capsys,monkeypatch):
    s=source;before=kb_rows(s)
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','b')
    code,result,err=call(s,capsys,'compact','--source-kb','s','--kb','b','--enable-production-indexing')
    assert code==0 and result['stage']=='published' and result['summary']['achieved_stage']=='published'
    assert json.loads(err)['resume_action']=='compact'
    manifest=s.service.get_manifest('b',s.service.get_head('b').active_publication_id)
    assert {e.document.source_locator:e.version.source_sha256 for e in manifest.entries}=={
        e.document.source_locator:e.version.source_sha256 for e in s.manifest.entries}
    assert len(manifest.entries)==7 and kb_rows(s)==before
    assert all(e.document.document_id.startswith('doc-') and e.version.previous_version_id is None for e in manifest.entries)
    with pytest.raises(SystemExit):
        s.cli._legacy_main(['compact','--source-kb','s','--kb','b','--enable-production-indexing'])
    capsys.readouterr()


def test_compact_parse_index_publish_resumption_and_binding(source,capsys,monkeypatch):
    s=source;before=kb_rows(s)
    code,parsed,_=call(s,capsys,'compact','--source-kb','s','--kb','t','--until','parse')
    assert code==0 and parsed['stage']=='parsed'
    token=parsed['workflow_id']
    # Local resume preview must not bind a backend even without authorization.
    code,preview,err=call(s,capsys,'compact','--kb','t','--from','index','--workflow',token,'--dry-run')
    assert code==0 and preview['stage']=='parsed' and not err
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','t')
    for target,src in [('t','wrong'),('s',None)]:
        with pytest.raises(SystemExit):
            s.cli._legacy_main(['compact','--kb',target,'--source-kb',src or 's','--from','index','--workflow',token,'--enable-production-indexing'])
        capsys.readouterr()
    code,ready,_=call(s,capsys,'compact','--kb','t','--source-kb','s','--from','index','--until','index',
        '--workflow',token,'--enable-production-indexing')
    assert code==0 and ready['stage']=='ready'
    assert s.service.get_head('t').active_publication_id is None
    assert call(s,capsys,'compact','--kb','t','--from','publish','--until','publish',
        '--workflow',token,'--enable-production-indexing')[1]['stage']=='published'
    assert kb_rows(s)==before
    # A valid ordinary Insert token is not a Compact token.
    source=s.store.root/'ordinary.md';source.write_bytes(b'# Ordinary target')
    code,ordinary,_=call(s,capsys,'insert','--kb','o','--file',str(source),'--until','parse')
    assert code==0
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','o')
    with pytest.raises(SystemExit):
        s.cli._legacy_main(['compact','--kb','o','--from','index','--workflow',ordinary['workflow_id'],'--enable-production-indexing'])
    assert 'No authenticated Compact receipt' in capsys.readouterr().err


def test_from_index_default_runs_publish(source,capsys,monkeypatch):
    s=source
    token=call(s,capsys,'compact','--source-kb','s','--kb','q','--until','parse')[1]['workflow_id']
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','q')
    result=call(s,capsys,'compact','--kb','q','--from','index','--workflow',token,'--enable-production-indexing')[1]
    assert result['stage']=='published' and s.service.get_head('s')==s.head


def test_until_index_and_real_cas_conflict(source,capsys,monkeypatch):
    from agentic_rag.domain.contracts import ActivationRequest
    s=source;before=kb_rows(s)
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','i')
    result=call(s,capsys,'compact','--source-kb','s','--kb','i','--until','index','--enable-production-indexing')[1]
    assert result['stage']=='ready' and s.service.get_head('i').active_publication_id is None
    original=PublicationService.activate
    def conflict(service,request,**kw):
        request=ActivationRequest(**{**request.model_dump(),'expected_revision':99})
        return original(service,request,**kw)
    monkeypatch.setattr(PublicationService,'activate',conflict)
    with pytest.raises(SystemExit) as exc:
        s.cli._legacy_main(['compact','--kb','i','--from','publish','--workflow',result['workflow_id'],'--enable-production-indexing'])
    assert exc.value.code==2
    err=capsys.readouterr().err
    assert 'stage=publish' in err and result['workflow_id'] in err and 'CAS conflict' in err
    assert s.service.get_head('i').active_publication_id is None and kb_rows(s)==before


def test_index_failure_keeps_target_token_and_source(source,capsys,monkeypatch):
    s=source;before=kb_rows(s)
    monkeypatch.setenv('ARP_INDEX_ALLOWED_KB','f')
    original=ProductionWorkflow.build_index
    def partial(workflow,**kw):
        # Existing fake transport's short/failed acknowledgement path.
        row=workflow.get(kb_id=kw['kb_id'],workflow_id=kw['workflow_id'])
        state,transport=fake_state(row['physical_index_name'])
        state['partial']=True
        s.states[row['physical_index_name']]=(state,transport)
        return original(workflow,**kw)
    monkeypatch.setattr(ProductionWorkflow,'build_index',partial)
    with pytest.raises(SystemExit) as exc:
        s.cli._legacy_main(['compact','--source-kb','s','--kb','f','--enable-production-indexing'])
    assert exc.value.code==2
    err=capsys.readouterr().err
    assert 'stage=index' in err and 'workflow_id=wr-' in err and 'target=f' in err
    assert s.service.get_head('f').active_publication_id is None and kb_rows(s)==before
    with s.registry.connection() as db:
        row=db.execute("SELECT * FROM production_workflows WHERE kb_id='f'").fetchone()
        assert row['stage']=='uncertain'
        receipt=db.execute("SELECT * FROM compact_workflows_v1 WHERE kb_id='f'").fetchone()
        assert receipt['workflow_id']==row['workflow_id']
