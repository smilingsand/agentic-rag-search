"""No-model diagnostic: frozen source Registry, temporary Session, live read-only index.

Refuses active connections and ALL SQLite sidecars. No online WAL copying or
source recovery/checkpoint. CLI requires explicit --allow-live-read.
"""
import argparse
from contextlib import contextmanager,closing
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
from threading import RLock
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4
import httpx
from agentic_rag.assets import AssetStore,windows_io
from agentic_rag.config import checked_local_path
from agentic_rag.registry import Registry
from agentic_rag.publication import PublicationService
from agentic_rag.query import QueryApplication
from agentic_rag.query_debug import QueryDebug,ERROR_CODES
from agentic_rag.sessions.service import SessionService
from agentic_rag.agent.assembly import published_dispatcher
from agentic_rag.llm.chat import ToolCall
from agentic_rag.agent.evidence_ledger import EvidenceLedger
from agentic_rag.agent.registration_diagnostics import registration_snapshot,tool_output_metadata,completion_metadata
from agentic_rag.agent.models import load_agent_settings
from agentic_rag.agent.safety import SafeData
from agentic_rag.agent.receipt_presentation import ReceiptPresentation
from agentic_rag.agent.reading_presentation import compact_verified_read
from agentic_rag.agent.context_presentation import compact_reference_metadata
from agentic_rag.debug_run import run_scope
from agentic_rag.query_timing import collect,TIMES,COUNTS
from agentic_rag.llm.debug_trace import private_directory
from agentic_rag.llm.local_capture import check_private

ROOT=Path(__file__).resolve().parents[1]
SIDECARS=('-wal','-shm','-journal')
class DiagnosticError(Exception):pass


def fingerprint(stream):
    stream.seek(0);digest=hashlib.sha256()
    for block in iter(lambda:stream.read(65536),b''):digest.update(block)
    stream.seek(0);return digest.hexdigest()


@contextmanager
def frozen_snapshot(source,destination):
    # Constructor only checks paths. NEVER call source Registry.connection().
    source=Registry(Path(source)).path;destination=Path(destination)
    checked_local_path(ROOT/'codex',destination)
    if destination.name!='registry.sqlite3' or destination.exists() or destination.parent==source.parent:
        raise DiagnosticError('INVALID_SNAPSHOT_PATH')
    def no_sidecars():
        if any(Path(str(source)+s).exists() for s in SIDECARS):
            raise DiagnosticError('SOURCE_SIDECARS_PRESENT')
    no_sidecars()
    try:holder=windows_io.open_read(source);stream=holder.__enter__()
    except OSError:raise DiagnosticError('SOURCE_BUSY_OR_UNSAFE') from None
    before=None;checksum=None
    try:
        no_sidecars();before=source.stat();checksum=fingerprint(stream)
        # The held Windows handle denies writers/deletion for the full diagnostic.
        # Immutable SQLite never creates source WAL/SHM or performs source recovery.
        with closing(sqlite3.connect(source.as_uri()+'?mode=ro&immutable=1',uri=True,timeout=1)) as src:
            src.execute('PRAGMA query_only=ON')
            if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:
                raise DiagnosticError('SOURCE_INTEGRITY_FAILED')
            with closing(sqlite3.connect(destination,timeout=1)) as dst:src.backup(dst,pages=128,sleep=0.01)
        no_sidecars()
        yield destination
    finally:
        try:
            if before is not None:
                no_sidecars();after=source.stat()
                if ((before.st_dev,before.st_ino,before.st_size,before.st_mtime_ns)!=
                        (after.st_dev,after.st_ino,after.st_size,after.st_mtime_ns)
                        or fingerprint(stream)!=checksum):raise DiagnosticError('SOURCE_CHANGED')
        finally:holder.__exit__(None,None,None)


class ReadTransport(httpx.BaseTransport):
    def __init__(self,url,index,delegate=None):
        parsed=urlsplit(url)
        try:local=parsed.hostname=='localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:local=False
        if (not local or parsed.scheme!='http' or parsed.username is not None or parsed.password is not None
                or parsed.path not in ('','/') or parsed.query or parsed.fragment):
            raise DiagnosticError('UNTRUSTED_ENDPOINT')
        self.origin=(parsed.scheme,parsed.hostname,parsed.port or 80);self.index=index
        self.delegate=delegate if delegate is not None else httpx.HTTPTransport(trust_env=False)
    def handle_request(self,request):
        if ((request.url.scheme,request.url.host,request.url.port or 80)!=self.origin
                or request.url.query or not ((request.method=='GET' and request.url.path in ('/','/'+self.index))
                or (request.method=='POST' and request.url.path=='/'+self.index+'/_search'))):
            raise DiagnosticError('READ_ONLY_HTTP_REFUSED')
        return self.delegate.handle_request(request)
    def close(self):self.delegate.close()


@contextmanager
def read_backend(pins,index,transport=None):
    from agentic_rag.indexing import generation_http
    original=httpx.Client
    def client(*args,**kwargs):
        if kwargs.get('transport') is not None:raise DiagnosticError('UNEXPECTED_TRANSPORT')
        kwargs['transport']=ReadTransport(pins['url'],index,transport)
        return original(*args,**kwargs)
    def no_model(*a,**k):raise DiagnosticError('MODEL_FORBIDDEN')
    with patch.object(generation_http,'httpx',SimpleNamespace(**{**vars(httpx),'Client':client})),patch('agentic_rag.llm.providers.DeepSeekAdapter',no_model):
        yield


class MemoryTrace:
    def __init__(self,context):
        self._mutex=RLock();self.event_sequence=0;self.run_id=context.run_id;self.run_context=context;self.events=[]
    def _write(self,name,value):self.events.append(value)


def run_snapshot(config,snapshot,options,*,transport=None):
    began=perf_counter()
    pins=config['publication'];registry=Registry(snapshot);store=AssetStore(Path(config['asset_root']))
    manifest=PublicationService(registry,store).get_manifest(pins['kb_id'],pins['publication_id'])
    if manifest.sha256!=pins['manifest_sha256'] or manifest.generation.generation_id!=pins['generation_id']:
        raise DiagnosticError('PIN_MISMATCH')
    with read_backend(pins,manifest.generation.physical_index_name,transport),run_scope() as context:
        debug=QueryDebug(False);debug.enabled=True;debug._trace=MemoryTrace(context)
        sessions=SessionService.for_verified_publication(registry,store,**pins)
        token=secrets.token_urlsafe(32);snap=sessions.create_session(pins['kb_id'],operation_id='diag-'+uuid4().hex,token=token,ttl_seconds=3600)
        app=None;closed_ok=False;steps=[]
        try:
            app=QueryApplication(sessions,kb_id=pins['kb_id'],session_id=snap.session_id,token=token,debug=debug)
            dispatcher=published_dispatcher(app)
            limits=load_agent_settings().evidence.model_copy(update={'enabled':True})
            presentation=ReceiptPresentation(safe=SafeData(),record=lambda e:None)
            ledger=EvidenceLedger(dispatcher._tools,limits,run_id=context.diagnostic_id,safe=SafeData(),
                record=presentation.ledger_event,delivery_validator=dispatcher.validate_delivery,compact_receipts=True)
            setup_ms=(perf_counter()-began)*1000
            def execute(name,args,purpose):
                call=ToolCall(id=f'diag-{len(steps)}', name=name, arguments=json.dumps(args, ensure_ascii=False));t=perf_counter()
                result=dispatcher.dispatch(call);dispatch_ms=(perf_counter()-t)*1000
                registration_before=registration_snapshot(ledger);registration_output=tool_output_metadata(name,result)
                data=json.loads(result.payload_json).get('data',{})
                row=dict(tool=name,purpose=purpose,read_mode=data.get('mode') if name=='read_document' else None,
                    text_chars=len(data.get('text') or ''),match_count=len(data.get('matches',[])),output_limited=result.output_limited,
                    dispatcher_ms=round(dispatch_ms,3))
                event=debug._trace.events[-1] if debug._trace.events else {}
                row['dispatcher_metrics']={k:v for k,v in event.items() if k in TIMES|COUNTS}
                before_items=len(ledger.items);probes=ledger.registration_validation_probes;dropped=ledger.dropped_items;t=perf_counter();presentation.begin()
                with collect(True) as timing:
                    result=ledger.decorate(call,result,max_payload_chars=dispatcher.max_result_chars)
                    result=presentation.present(call,result,max_payload_chars=dispatcher.max_result_chars,
                        ledger_before=before_items,ledger_after=len(ledger.items),request_id=None)
                    result=compact_verified_read(result,safe=dispatcher.safe,record=lambda e:None)
                    result=compact_reference_metadata(result,safe=dispatcher.safe,record=lambda e:None)
                row.update(outcome=result.status,error_code=result.error_code if result.error_code in ERROR_CODES else 'OTHER_ERROR' if result.error_code else None,
                    registration_skip_reason=ledger.registration_skip_reason,probes=ledger.registration_validation_probes-probes,
                    dropped=ledger.dropped_items-dropped,receipts=len(json.loads(result.payload_json).get('evidence_receipts',[])),
                    evidence_count=len(ledger.items),ledger_ms=round((perf_counter()-t)*1000,3),ledger_metrics=timing.metrics(),
                    payload_chars=len(result.payload_json))
                steps.append(row)
                row.update(phase='agent_pipeline',**completion_metadata(result,ledger,registration_before,output=registration_output))
                return json.loads(result.payload_json).get('data',{})
            search=execute('search_documents',dict(query=options['query'],top_k=1),'target' if options['mode']=='search' else 'candidate_selection')
            candidates=search.get('results',[])
            if options['mode']!='search' and candidates:
                doc=candidates[0]['document_id']  # Actual pinned Search handle; no fabricated ID.
                if options['mode'] in ('find','chain'):execute('find_in_document',dict(document_id=doc,query=options['literal'],max_matches=1),'target')
                if options['mode'] in ('read','chain'):
                    args=dict(document_id=doc,mode=options['read_mode'])
                    if options['read_mode']=='lines':args.update(start_line=1,max_lines=options['max_lines'])
                    execute('read_document',args,'target')
            closed=app.close();closed_ok=True;app=None
            return dict(status='success' if all(s['outcome']=='success' for s in steps) else 'failed',mode='snapshot_live_readonly',source_registry_writes=False,model_calls=0,
                session_store='temporary',temporary_session_closed=closed.state=='closed',pins_verified=True,
                setup_ms=round(setup_ms,3),steps=steps,empty_candidates=not bool(candidates))
        finally:
            if not closed_ok and app is not None:app.close()
            elif not closed_ok:sessions.close_session(pins['kb_id'],snap.session_id,token=token)


def safe_remove(root):
    if root.parent.resolve()!=(ROOT/'codex').resolve() or not root.name.startswith('dt_') or root.is_symlink() or root.is_junction():
        raise DiagnosticError('UNSAFE_CLEANUP')
    if root.exists():shutil.rmtree(root)


def worker():
    payload=json.load(sys.stdin);root=Path(payload['root']);report={};started=perf_counter()
    try:
        checked_local_path(ROOT/'codex',root)
        if root.exists() or not root.name.startswith('dt_'):raise DiagnosticError('INVALID_TEMP_ROOT')
        private_directory(root);check_private([root])
        from agentic_rag.kb_catalog import resolve_kb_config
        from agentic_rag.query_cli import read_query_config
        config=read_query_config(resolve_kb_config(payload['kb']),expected_kb_id=payload['kb'])
        t=perf_counter()
        with frozen_snapshot(Path(config['registry_path']),root/'registry.sqlite3') as snapshot:
            copy_ms=(perf_counter()-t)*1000
            report=run_snapshot(config,snapshot,payload['options'])
        report.update(source_unchanged=True,snapshot_ms=round(copy_ms,3))
    except Exception as error:
        report=dict(status='failed',error=error.args[0] if type(error) is DiagnosticError else 'DIAGNOSTIC_REFUSED',model_calls=0)
    finally:
        safe_remove(root)
    report.update(total_ms=round((perf_counter()-started)*1000,3),temporary_data_removed=not root.exists())
    print(json.dumps(report,ensure_ascii=True));return 0 if report['status']=='success' else 1


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kb',required=True);parser.add_argument('--mode',choices=['search','read','find','chain'],default='read')
    parser.add_argument('--query',required=True);parser.add_argument('--literal');parser.add_argument('--read-mode',choices=['lines','overview'],default='lines')
    parser.add_argument('--max-lines',type=int,default=5);parser.add_argument('--timeout-seconds',type=int,default=90)
    parser.add_argument('--allow-live-read',action='store_true');args=parser.parse_args(argv)
    if not args.allow_live_read:parser.error('Explicit --allow-live-read required; no snapshot/session/network started')
    if (not args.query.strip() or len(args.query)>1000 or not 1<=args.max_lines<=100 or not 1<=args.timeout_seconds<=180
            or args.mode in ('find','chain') and (not args.literal or not args.literal.strip() or len(args.literal)>500)):
        parser.error('Invalid bounded diagnostic options')
    parent=ROOT/'codex';parent.mkdir(exist_ok=True);root=parent/('dt_'+uuid4().hex)
    options=dict(mode=args.mode,query=args.query,literal=args.literal,read_mode=args.read_mode,max_lines=args.max_lines)
    try:
        try:
            done=subprocess.run([sys.executable,'-B',str(Path(__file__).resolve()),'--_worker'],
                input=json.dumps(dict(root=str(root),kb=args.kb,options=options)),capture_output=True,text=True,
                timeout=args.timeout_seconds,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            try:report=json.loads(done.stdout)
            except ValueError:report=dict(status='failed',error='WORKER_FAILED')
        except subprocess.TimeoutExpired:report=dict(status='timeout',error='WALL_TIME_LIMIT',model_calls=0)
    finally:safe_remove(root)
    report['temporary_data_removed']=not root.exists()
    print(json.dumps(report,ensure_ascii=True,indent=2));return 0 if report['status']=='success' else 1

if __name__=='__main__':raise SystemExit(worker() if sys.argv[1:]==['--_worker'] else main())
