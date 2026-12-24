"""Web-safe projection of Session results; no new research or presentation loop."""
from agentic_rag.debug_run import diagnostic_run
from threading import Lock


# The request was refused before or without touching the evidence: the fixed
# Session stays valid, so the user can correct the input and continue.
INPUT_ERRORS={'INVALID_SEARCH_QUERY','INVALID_TOP_K','INVALID_READ_REQUEST','INVALID_FIND_REQUEST',
              'INVALID_DOCUMENT_POSITION','READ_OUTPUT_LIMIT_EXCEEDED','FIND_OUTPUT_LIMIT_EXCEEDED',
              'DOCUMENT_TOO_LARGE'}


class BusyError(Exception):
    pass


class QueryWebError(Exception):
    def __init__(self,code,status=409):
        self.code,self.status=code,status
        super().__init__(code)


class WebQueryService:
    """Bounded, process-local browser owners over the shared QueryApplication.

    Browser cookies/view/candidate identifiers are opaque UI handles. Actual
    Session IDs/tokens, full references and continuations never leave this service.
    One gate serializes query/switch/close, including shutdown; no background Agent.
    """
    def __init__(self,catalog=None,*,application_factory=None,ttl_seconds=3600,max_browsers=8,research_provider_factory=None):
        import time
        self.catalog=catalog or {}
        self.ttl_seconds=ttl_seconds
        self.max_browsers=max_browsers
        self.gate=Lock()
        self._browsers={}
        self._clock=time.monotonic
        if application_factory is None:
            def application_factory(kb):
                from agentic_rag.query_cli import open_application
                from agentic_rag.kb_catalog import resolve_kb_config
                return open_application(resolve_kb_config(kb,catalog=self.catalog),
                    ttl_seconds=ttl_seconds,expected_kb_id=kb)
        self._factory=application_factory
        self._research_provider_factory=research_provider_factory
        self._catalog_loader=None

    @classmethod
    def from_config(cls,path=None):
        """Load explicit catalog or discover published KBs from the bound Registry."""
        from agentic_rag.kb_catalog import CatalogError,load_catalog
        try:
            service=cls(load_catalog(path))
            if path is None:service._catalog_loader=load_catalog
            return service
        except CatalogError as exc:
            service=cls()
            # A locked Registry is retried on the next request, still starting empty.
            if path is None and exc.code=='CATALOG_BUSY':service._catalog_loader=load_catalog
            return service
        except Exception:
            # Fail closed: never fall back to a legacy KB or a different catalog.
            return cls()

    def _refresh_catalog(self):
        if self._catalog_loader is None:return
        from agentic_rag.kb_catalog import CatalogError
        try:self.catalog=self._catalog_loader()
        except CatalogError as exc:
            # A short write lock says nothing about identity: keep the last verified
            # list. Opening a KB still performs its own complete checks.
            if exc.code!='CATALOG_BUSY':self.catalog={}
        except Exception:self.catalog={}

    def knowledge_bases(self):
        self._refresh_catalog()
        return [dict(kb_id=kb,name=row['name']) for kb,row in self.catalog.items()]

    @staticmethod
    def _opaque():
        import secrets
        return secrets.token_urlsafe(24)

    @staticmethod
    def _clear(state):
        state.update(view_id=None,candidates={},read=None,find=None)

    def _close(self,state):
        self._clear(state)
        if state.get('app') is not None:
            try:state['app'].close()
            except Exception:raise QueryWebError('SESSION_CLOSE_FAILED',503) from None
            state['app']=None

    def _prune(self):
        for owner,state in list(self._browsers.items()):
            if self._clock()-state['touched']>self.ttl_seconds:
                try:self._close(state)
                except QueryWebError:continue
                del self._browsers[owner]

    def _owner(self,owner):
        self._prune()
        if owner not in self._browsers:
            if len(self._browsers)>=self.max_browsers:
                raise QueryWebError('RUN_BUSY',409)
            owner=self._opaque()
            self._browsers[owner]=dict(app=None,touched=self._clock())
            self._clear(self._browsers[owner])
        state=self._browsers[owner]
        state['touched']=self._clock()
        return owner,state

    def _status(self,state):
        app=state.get('app')
        if app is None or state['view_id'] is None:
            raise QueryWebError('SESSION_REQUIRED',409)
        snap=app.status()
        if snap.state!='active':
            self._clear(state)
            raise QueryWebError('SESSION_EXPIRED',410)
        return dict(kb_id=snap.kb_id,name=state['name'],
                    view_id=state['view_id'],state=snap.state,expires_at=snap.expires_at)

    @staticmethod
    def _reference(ref):
        # Sources are display labels, never filesystem paths or clickable URLs.
        import re
        basename=lambda value:re.split(r'[/\\]',value)[-1]
        return dict(document_id=ref.document_id,title=basename(ref.title),source=basename(ref.source_path),
                    source_type=ref.source_type,unit_id=ref.published.unit.unit_id)

    def request(self,owner,action,payload):
        if not self.gate.acquire(blocking=False):raise BusyError
        state=None
        try:
            if action in ('ask','select'):self._refresh_catalog()
            owner,state=self._owner(owner)
            if action=='ask':
                result=self._ask(payload['kb_id'],payload['question'],payload.get('answer_mode','user'))
            elif action=='select':
                self._close(state)  # invalidate references before any new admission
                kb=payload['kb_id']
                if kb not in self.catalog:raise QueryWebError('KB_NOT_AVAILABLE',404)
                state['name']=self.catalog[kb]['name']
                state['app']=self._factory(kb)
                if state['app'].status().kb_id!=kb:
                    self._close(state)
                    raise QueryWebError('KB_NOT_AVAILABLE',503)
                state['view_id']=self._opaque()
                result=self._status(state)
            elif action=='close':
                if state['view_id'] is not None and payload.get('view_id')!=state['view_id']:
                    raise QueryWebError('VIEW_CHANGED',409)
                self._close(state)
                result=dict(state='closed')
            else:
                if payload.get('view_id')!=state['view_id'] or state['view_id'] is None:
                    raise QueryWebError('VIEW_CHANGED',409)
                self._status(state)
                result=self._execute(state,action,payload)
                self._status(state)  # expiry/close during execution wins
            return owner,result
        except BusyError:raise
        except QueryWebError as exc:
            exc.owner=owner
            raise
        except Exception as exc:
            code=getattr(exc,'code',None)
            expired=False
            if state is not None and state.get('app') is not None:
                try:
                    expired=state['app'].status().state!='active'
                    if not expired and code in INPUT_ERRORS:
                        error=QueryWebError(code,422)
                        error.owner=owner
                        raise error from None
                except QueryWebError:raise
                except Exception:pass
                try:self._close(state)
                except QueryWebError as close_error:
                    close_error.owner=owner
                    raise
            error=QueryWebError('SESSION_EXPIRED' if expired else code if code in INPUT_ERRORS else 'QUERY_UNAVAILABLE',
                                410 if expired else 503)
            error.owner=owner
            raise error from None
        finally:self.gate.release()

    @diagnostic_run(fresh=True)
    def _ask(self,kb,question,answer_mode='user'):
        from agentic_rag.research import PublishedResearch,remote_provider_factory,ResearchDisabled,web_answer
        from agentic_rag.llm.errors import LLMError
        if kb not in self.catalog:raise QueryWebError('KB_NOT_AVAILABLE',404)
        # Reject disabled/configuration errors before opening a Query Session.
        try:provider_factory=self._research_provider_factory or remote_provider_factory()
        except ResearchDisabled:raise QueryWebError('AGENT_DISABLED',403) from None
        except LLMError as exc:raise QueryWebError('LLM_'+exc.code,503) from None
        except Exception:raise QueryWebError('AGENT_UNAVAILABLE',503) from None
        app=None
        try:
            app=self._factory(kb)
            if app.status().kb_id!=kb:raise QueryWebError('KB_NOT_AVAILABLE',503)
            return web_answer(PublishedResearch(app,provider_factory=provider_factory).answer(question,answer_mode=answer_mode))
        except QueryWebError:raise
        except Exception:raise QueryWebError('AGENT_UNAVAILABLE',503) from None
        finally:
            # A question owns a separate fixed Session, never the Basic UI's Session.
            if app is not None:
                try:app.close()
                except Exception:raise QueryWebError('SESSION_CLOSE_FAILED',503) from None

    def _execute(self,state,action,payload):
        app=state['app']
        if action=='status':return self._status(state)
        if action=='search':
            state.update(candidates={},read=None,find=None)
            response=app.execute(dict(action='search',query=payload['query'],top_k=payload['top_k']))
            hits=[]
            for hit in response.results:
                candidate=self._opaque()
                state['candidates'][candidate]=hit.document_reference
                hits.append(dict(candidate=candidate,rank=hit.rank,score=hit.score,
                                 **self._reference(hit.document_reference)))
            return dict(total=response.total,results=hits,result_kind='candidate')
        candidate=payload['candidate']
        ref=state['candidates'].get(candidate)
        if ref is None:raise QueryWebError('CANDIDATE_NOT_AVAILABLE',409)
        if action=='read':
            if payload['more']:
                prior=state['read']
                if not prior or prior[0]!=candidate or prior[1] is None:
                    raise QueryWebError('CONTINUATION_NOT_AVAILABLE',409)
                request=dict(action='read',**prior[1].model_dump())
            else:
                request=dict(action='read',document_id=ref.document_id,expected_reference=ref,
                             start_line=payload['start_line'],max_lines=payload['max_lines'])
            response=app.execute(request)
            state['read']=(candidate,response.continuation)
            return dict(text=response.text or '',start_line=response.start_line,end_line=response.end_line,
                        lines=[dict(number=(response.start_line or 1)+i,text=line)
                               for i,line in enumerate((response.text or '').splitlines())],
                        total_lines=response.total_lines,has_more=response.has_more,**self._reference(ref))
        if action=='find':
            args=dict(action='find',document_id=ref.document_id,query=payload['query'],
                      case_sensitive=payload['case_sensitive'],max_matches=payload['max_matches'],
                      context_lines=payload['context_lines'],expected_reference=ref)
            offset=0
            if payload['more']:
                prior=state['find']
                if (not prior or prior[0]!=candidate or prior[1] is None
                        or prior[1].query!=payload['query'] or prior[1].case_sensitive!=payload['case_sensitive']):
                    raise QueryWebError('CONTINUATION_NOT_AVAILABLE',409)
                args['cursor']=prior[1]
                offset=prior[1].match_offset
            response=app.execute(args)
            state['find']=(candidate,response.next_cursor)
            return dict(matches=[m.model_dump() for m in response.matches],has_more=response.has_more,
                        match_offset=offset,returned_matches=len(response.matches),total_lines=response.total_lines,
                        **self._reference(ref))
        raise QueryWebError('INVALID_QUERY_REQUEST',422)

    def close_all(self):
        with self.gate:
            for state in self._browsers.values():
                try:self._close(state)
                except QueryWebError:pass  # Lease expiry remains the crash/failed-close fallback.
            self._browsers.clear()
