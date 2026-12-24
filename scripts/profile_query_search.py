"""Isolated production-path Search profiler. No real KB, network or LLM mode."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
import httpx
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import ActivationRequest,Document,IndexDefinition,IndexGeneration,KnowledgeBase
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.ingestion.c_pipeline import register_c_document
from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
from agentic_rag.indexing.generation_http import M3AOpenSearch
from agentic_rag.indexing.verified_opensearch import VerifiedOpenSearchBackend
from agentic_rag.indexing.generation_http import index_spec
from agentic_rag.publication import PublicationService,physical_index_name
from agentic_rag.registry import Registry
from agentic_rag.sessions.service import SessionService
from agentic_rag.query import QueryApplication
from agentic_rag.query_debug import QueryDebug
from agentic_rag.debug_run import run_scope
from agentic_rag.agent.assembly import published_dispatcher
from agentic_rag.llm.chat import ToolCall

ROOT=Path(__file__).resolve().parents[1]
QUESTION='AI Agent 的三个核心组成部分是什么？'


class Deadline:
    def __init__(self,seconds):self.end=perf_counter()+seconds
    def check(self):
        if perf_counter()>self.end:raise TimeoutError('PROFILE_TIME_LIMIT')


class MockIndex:
    """Stateful protocol simulation; ranking is NOT a real OpenSearch BM25 benchmark."""
    uuid='profile-index-uuid'
    def __init__(self,index,deadline):
        self.index=index;self.deadline=deadline;self.created=False;self.blocked=False
        self.documents={};self.calls=0;self.search_calls=0;self.query_chars=0
    def __call__(self,request):
        self.deadline.check();self.calls+=1;path=request.url.path;method=request.method
        if path=='/':return httpx.Response(200,json=dict(cluster_uuid='profile-cluster',version=dict(distribution='opensearch')))
        if path=='/'+self.index:
            if method=='PUT':self.created=True;return httpx.Response(200,json={'acknowledged':True})
            if not self.created:return httpx.Response(404,json={})
            return httpx.Response(200,json={self.index:dict(aliases={},settings={'index':dict(uuid=self.uuid,
                number_of_shards='1',number_of_replicas='0',blocks={'write':'true' if self.blocked else 'false'})},mappings=index_spec()['mappings'])})
        if path=='/'+self.index+'/_settings' and method=='PUT':
            self.blocked=True;return httpx.Response(200,json={'acknowledged':True})
        if path=='/_bulk':
            lines=request.content.decode().splitlines();items=[]
            for i in range(0,len(lines),2):
                identity=json.loads(lines[i])['create'];key=identity['_id']
                assert identity['_index']==self.index and not self.blocked
                self.documents[key]=json.loads(lines[i+1]);items.append({'create':dict(_index=self.index,_id=key,status=201)})
            return httpx.Response(200,json=dict(errors=False,items=items))
        if path=='/'+self.index+'/_refresh':return httpx.Response(200,json={'_shards':{'failed':0}})
        if path=='/'+self.index+'/_search':
            body=json.loads(request.content);rows=[]
            query=body.get('query',{}).get('multi_match',{}).get('query')
            if query is not None:self.search_calls+=1;self.query_chars=len(query)
            tokens=re.findall(r'[a-z0-9]+|[\u4e00-\u9fff]+',(query or '').lower())
            for key,value in self.documents.items():
                score=sum(value.get('text','').lower().count(word) for word in tokens)
                if query is not None and score==0:continue
                rows.append(dict(_index=self.index,_id=key,_source=value,_score=float(score)))
            rows.sort(key=lambda row:(-row['_score'],row['_id']))
            return httpx.Response(200,json=dict(timed_out=False,_shards={'failed':0},hits=dict(
                total={'value':len(rows),'relation':'eq'},hits=rows[:body.get('size',10)])))
        raise AssertionError('Unexpected mock protocol request')


class MemoryTrace:
    def __init__(self,context):
        from threading import RLock
        self._mutex=RLock();self.event_sequence=0;self.run_id=context.run_id
        self.run_context=context;self.events=[]
    def _write(self,name,value):self.events.append(dict(value))


@contextmanager
def isolated_dependencies(root,index):
    from agentic_rag.indexing import generation_http
    original=httpx.Client
    def client(*args,**kwargs):
        if kwargs.get('transport') is None:kwargs['transport']=httpx.MockTransport(index)
        return original(*args,**kwargs)
    def deny(*a,**k):raise RuntimeError('NETWORK_AND_LLM_FORBIDDEN')
    with run_scope() as context:
        observer=QueryDebug(False,root=root);observer.enabled=True;observer._trace=MemoryTrace(context)
        # M3 alone receives the Mock dependency view; HTTPX's global class stays intact.
        view=SimpleNamespace(**{**vars(httpx),'Client':client})
        with patch.object(generation_http,'httpx',view),patch.object(QueryDebug,'from_environment',return_value=observer),\
             patch.object(httpx.HTTPTransport,'handle_request',deny),patch.object(socket,'create_connection',deny),\
             patch.object(socket.socket,'connect',deny),patch.object(socket.socket,'connect_ex',deny),\
             patch('agentic_rag.llm.providers.DeepSeekAdapter',deny):
            yield observer,context


def safe_remove(root,parent):
    target=root.resolve();base=parent.resolve()
    if target.parent!=base or not target.name.startswith('qp_') or root.is_symlink() or root.is_junction():
        raise RuntimeError('UNSAFE_TEMP_CLEANUP')
    shutil.rmtree(target)


def profile(question=QUESTION,top_k=5,documents=1,timeout_seconds=20,*,_root=None):
    parent=ROOT/'codex';parent.mkdir(exist_ok=True)
    root=Path(tempfile.mkdtemp(prefix='qp_',dir=parent)) if _root is None else Path(_root)
    if (root.resolve().parent!=parent.resolve() or not root.name.startswith('qp_')
            or root.is_symlink() or root.is_junction() or not root.is_dir() or any(root.iterdir())):
        raise ValueError('Only a fresh isolated temporary directory is allowed')
    app=None
    deadline=Deadline(timeout_seconds);started=perf_counter();report={}
    try:
        kb='profile';definition=IndexDefinition(kb_id=kb,index_definition_id='bm25',backend='opensearch',strategy='bm25',schema_version='s2')
        generation=IndexGeneration(kb_id=kb,generation_id='g1',index_definition_id='bm25',schema_version='s2',generation_number=1,physical_index_name=physical_index_name(definition,1))
        backend=MockIndex(generation.physical_index_name,deadline)
        with isolated_dependencies(root,backend) as (observer,context):
            registry=Registry(root/'registry.sqlite3');store=AssetStore(root/'a');registry.initialize()
            persistence=DocumentPersistence(registry,store)
            for i in range(documents):
                deadline.check()
                text=('# Synthetic '+str(i)+'\n'+QUESTION+'\n合成测试：规划、记忆、工具使用。\n').encode('utf-8')
                register_c_document(persistence,document=Document(kb_id=kb,document_id='doc-'+str(i),source_locator='synthetic-'+str(i)+'.md'),version_id='v1',revision_id='r1',source=text,extension='md',create_kb=KnowledgeBase(kb_id=kb,name='Isolated profile',status='active',config_revision='1') if i==0 else None)
            service=PublicationService(registry,store)
            manifest=prepare_full_kb_candidate(service,definition=definition,generation=generation,publication_id='p1',expected_head=service.get_head(kb))
            with registry.connection() as db:namespace=db.execute('select namespace from publication_environment').fetchone()[0]
            pins=dict(kb_id=kb,publication_id='p1',generation_id='g1',namespace=namespace,url='http://127.0.0.1:9210',cluster_uuid='profile-cluster',index_uuid=backend.uuid,manifest_sha256=manifest.sha256)
            adapter=M3AOpenSearch(service=service,environment='production',transport=httpx.MockTransport(backend),**{k:v for k,v in pins.items() if k not in ('index_uuid','manifest_sha256')})
            try:adapter.build_and_audit()
            finally:adapter.close()
            service.bind_verified_opensearch(VerifiedOpenSearchBackend(service=service,**pins))
            service.validate(kb,'p1');head=service.get_head(kb)
            assert service.activate(ActivationRequest(kb_id=kb,candidate_publication_id='p1',expected_publication_id=head.active_publication_id,expected_revision=head.revision,operation_id='activate'),require_full_kb=True).status=='activated'
            sessions=SessionService.for_verified_publication(registry,store,**pins)
            app=QueryApplication.open(sessions,kb_id=kb,ttl_seconds=3600);deadline.check()
            setup_ms=(perf_counter()-started)*1000;before=backend.calls;t=perf_counter()
            call=ToolCall(id='profile-search', name='search_documents',
                          arguments=json.dumps({'query': question, 'top_k': top_k}, ensure_ascii=False))
            result=published_dispatcher(app).dispatch(call)
            search_ms=(perf_counter()-t)*1000;search_round_trips=backend.calls-before;deadline.check()
            event=next(e for e in reversed(observer._trace.events) if e['action']=='search_documents')
            value=json.loads(result.payload_json);t=perf_counter();closed=app.close();app=None
            report=dict(mode='isolated_production_path_mock_opensearch',ranking='mock_token_count_not_real_bm25',
                network=False,llm_called=False,real_registry_used=False,temporary_session_closed=closed.state=='closed',
                run_id=context.run_id,diagnostic_id=context.diagnostic_id,documents=documents,top_k=top_k,
                query_chars=len(question),status=result.status,error_code=result.error_code,
                setup_ms=round(setup_ms,3),raw_search_ms=round(search_ms,3),close_ms=round((perf_counter()-t)*1000,3),
                metrics={k:v for k,v in event.items() if k.endswith('_ms') or k in ('backend_round_trips','scope_validation_calls','scope_resolutions','session_auth_checks','asset_read_count','asset_read_bytes','backend_search_calls')},
                observed_mock_round_trips=search_round_trips,matched_query_calls=backend.search_calls,
                returned=value.get('data',{}).get('returned'),payload_chars=len(result.payload_json),within_12000=len(result.payload_json)<=12000,
                timings_overlap=True)
    finally:
        if app is not None:
            try:app.close()
            except Exception:pass
        safe_remove(root,parent)
    report['temporary_data_removed']=not root.exists()
    return report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--question',default=QUESTION)
    parser.add_argument('--top-k',type=int,default=5)
    parser.add_argument('--documents',type=int,default=1)
    parser.add_argument('--timeout-seconds',type=int,default=20)
    args=parser.parse_args(argv)
    if not 1<=args.top_k<=20 or not 1<=args.documents<=8 or not 1<=args.timeout_seconds<=120 or not args.question.strip() or len(args.question)>1000:
        parser.error('Invalid bounded profiling options')
    parent=ROOT/'codex';parent.mkdir(exist_ok=True)
    root=Path(tempfile.mkdtemp(prefix='qp_',dir=parent))
    try:
        payload=dict(question=args.question,top_k=args.top_k,documents=args.documents,
                     timeout_seconds=args.timeout_seconds,_root=str(root))
        try:
            # subprocess.run kills and waits for this exact owned child on timeout.
            completed=subprocess.run([sys.executable,'-B',str(Path(__file__).resolve()),'--_worker'],
                input=json.dumps(payload),capture_output=True,text=True,
                timeout=args.timeout_seconds,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        except subprocess.TimeoutExpired:
            report=dict(mode='isolated_production_path_mock_opensearch',status='timeout',
                error_type='PROFILE_WALL_TIME_LIMIT',wall_limit_seconds=args.timeout_seconds,
                search_measurement_available=False,network=False,llm_called=False,real_registry_used=False)
        else:
            try:report=json.loads(completed.stdout)
            except (ValueError,TypeError):report=dict(status='failed',error_type='WORKER_FAILED')
    finally:
        if root.exists():safe_remove(root,parent)
    report['temporary_data_removed']=not root.exists()
    print(json.dumps(report,ensure_ascii=True,indent=2))
    return 0 if report.get('status')=='success' and report.get('temporary_session_closed') else 1


def worker():
    try:
        payload=json.load(sys.stdin)
        report=profile(**payload)
    except Exception as error:
        report=dict(mode='isolated_production_path_mock_opensearch',status='failed',error_type=type(error).__name__)
    print(json.dumps(report,ensure_ascii=True))
    return 0 if report.get('status')=='success' else 1


if __name__=='__main__':raise SystemExit(worker() if sys.argv[1:]==['--_worker'] else main())
