"""ACTIVE snapshot compaction: synthetic Registry/bytes and MockTransport only."""
import json
from types import SimpleNamespace as NS
import httpx
import pytest
from agentic_rag.assets import AssetStore, AssetIntegrityError
from agentic_rag.domain.contracts import Document, IndexDefinition, IndexGeneration
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.publication import PublicationService, physical_index_name
from agentic_rag.publication.production_workflow import ProductionWorkflow
from agentic_rag.registry import Registry
from agentic_rag.kb_compact import compact, _filename
from test_m3_a_http import fake_state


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
