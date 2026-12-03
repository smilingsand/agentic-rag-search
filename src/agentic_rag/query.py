"""Minimal single-KB query application; concrete legacy tools remain reusable.

Session tokens stay inside the application. No Agent/LLM, Web, ingestion,
index administration or automatic publication selection is performed here.
"""
import secrets
from uuid import uuid4

from agentic_rag.domain.contracts import StaleQuerySession
from agentic_rag.repository.models import DocumentReference
from agentic_rag.tools.errors import SearchToolError
from agentic_rag.repository.published import PublishedDocumentRepository
from agentic_rag.retrieval.session_provider import SessionBoundProvider
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.query_debug import QueryDebug


class QueryApplication:
    def __init__(self, sessions, *, kb_id, session_id, token, debug=None):
        self.debug=debug if debug is not None else QueryDebug.from_environment()
        self._sessions, self._kb_id = sessions, kb_id
        self._session_id, self._token = session_id, token
        self.repository = PublishedDocumentRepository(sessions,kb_id=kb_id,session_id=session_id,token=token)
        self.search_tool = SearchDocumentsTool(SessionBoundProvider(self.repository),self.repository)
        self.read_tool = ReadDocumentTool(self.repository)
        self.find_tool = FindInDocumentTool(self.repository)

    @classmethod
    def open(cls, sessions, *, kb_id, ttl_seconds=3600):
        debug=QueryDebug.from_environment()  # reject invalid flag before Session writes
        token = secrets.token_urlsafe(32)
        snap = sessions.create_session(kb_id,operation_id='query-'+uuid4().hex,token=token,ttl_seconds=ttl_seconds)
        try:
            app=cls(sessions,kb_id=kb_id,session_id=snap.session_id,token=token,debug=debug)
            debug.record_tool('open','ok')
            return app
        except Exception:
            debug.record_tool('open','failed')
            sessions.close_session(kb_id,snap.session_id,token=token)
            raise

    def status(self):
        return self._sessions.get_session(self._kb_id,self._session_id,token=self._token)

    def renew(self, *, expected_revision, ttl_seconds=60):
        return self.debug.observe('renew',lambda:self._sessions.renew_session(self._kb_id,self._session_id,token=self._token,
            operation_id='renew-'+uuid4().hex,expected_revision=expected_revision,ttl_seconds=ttl_seconds))

    def close(self):
        return self.debug.observe('close',lambda:self._sessions.close_session(self._kb_id,self._session_id,token=self._token))

    def validate_reference(self, reference):
        ref = DocumentReference.model_validate(reference.model_dump() if isinstance(reference,DocumentReference) else reference)
        actual = self.repository.get_document(ref.document_id).document_reference
        if ref != actual:
            from agentic_rag.tools.document_errors import DocumentToolError
            raise DocumentToolError('DOCUMENT_VERSION_CHANGED',document_id=ref.document_id)
        return ref

    def execute(self, payload):
        action=payload.get('action') if isinstance(payload,dict) else 'input'
        return self.debug.observe(action,lambda:self._execute(payload),payload=payload)

    def _execute(self, payload):
        if not isinstance(payload,dict):
            raise ValueError('JSON object required')
        args = dict(payload)
        action = args.pop('action',None)
        if action in ('search','read','find'):
            try:
                with self.repository.query_operation():
                    if action != 'search' and args.get('expected_reference') is not None:
                        args['expected_reference'] = self.validate_reference(args['expected_reference'])
                    return {'search':self.search_tool,'read':self.read_tool,'find':self.find_tool}[action].execute(args)
            except StaleQuerySession:
                raise SearchToolError('RETRIEVAL_UNAVAILABLE',reason='repository_failure') from None
        if action == 'status' and not args:
            return self.status()
        if action == 'renew':
            return self.renew(**args)
        if action == 'close' and not args:
            return self.close()
        raise ValueError('Unsupported query action or arguments')
