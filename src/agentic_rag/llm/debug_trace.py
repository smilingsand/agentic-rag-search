"""Opt-in local observation, never a second transport or a business parser."""
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import wraps
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import uuid

from .diagnostic_policy import TracePolicy
from .errors import LLMError
from agentic_rag.debug_run import DebugRun, current_run

_LOCK = threading.RLock()
_HIDDEN = {'reasoning', 'reasoning_content', 'reasoning_details', 'chain_of_thought', 'internal_reasoning'}
_SECRET = re.compile(r'lease[_-]?token|session[_-]?token|authorization|api[_-]?key|password|secret|access[_-]?token|refresh[_-]?token|cookie|credential', re.I)


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def sanitize(value, key=''):
    """Remove hidden fields, redact credentials including nested encoded JSON strings."""
    if isinstance(value, dict):
        return {str(k).replace(key, '[REDACTED]') if key else str(k): '[REDACTED]' if _SECRET.search(str(k)) else sanitize(v, key)
                for k, v in value.items() if str(k).lower() not in _HIDDEN and
                not (str(k).lower() == 'thinking' and isinstance(v, str))}
    if isinstance(value, list):
        return [sanitize(v, key) for v in value]
    if not isinstance(value, str):
        return value
    text = value.replace(key, '[REDACTED]') if key else value
    text = re.sub(r'(?is)<(think|analysis|reasoning)>.*?(?:</\1>|$)', '[PRIVATE_CONTENT_OMITTED]', text)
    text = re.sub(r'(?i)\bBearer\s+[^\s"\\,;<>]+', 'Bearer [REDACTED]', text)
    text = re.sub(r'\bsk-[A-Za-z0-9_-]{8,}', '[REDACTED]', text)
    # Preserve ordinary content byte-for-byte. Encoded metadata is reserialized only
    # if it actually contains a secret or hidden field.
    if text.lstrip().startswith(('{', '[')):
        try:
            parsed = json.loads(text)
            safe = sanitize(parsed, key)
            if safe != parsed:
                return json.dumps(safe, ensure_ascii=False)
        except (ValueError, TypeError, RecursionError):
            pass
    text = re.sub(r'(?i)(\b(?:api[_-]?key|password|access[_-]?token|refresh[_-]?token|lease[_-]?token|session[_-]?token|authorization|secret)\b["\s]*[:=]\s*["\x27]?)[^\s"\x27,;}]+',
                  r'\1[REDACTED]', text)
    return text


def checked_directory(root: Path, relative: str):
    """Inspect lexical ancestors, including junctions, before resolving."""
    root = root.absolute()
    current = root
    for part in (root, *[root.joinpath(*Path(relative).parts[:i]) for i in range(1, len(Path(relative).parts) + 1)]):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise LLMError('DEBUG_PATH_INVALID')
        if part.exists() and (not part.is_dir() or
                getattr(part.lstat(), 'st_file_attributes', 0) & 0x400):
            raise LLMError('DEBUG_PATH_INVALID')
        current = part
    if not current.resolve().is_relative_to(root.resolve()):
        raise LLMError('DEBUG_PATH_INVALID')
    return current


def private_directory(path):
    path.mkdir(mode=0o700, parents=False, exist_ok=False)
    if os.name == 'nt':
        # Only this newly-created directory is changed. /grant:r alone does not
        # remove mkdir's explicit Administrators ACE or other explicit entries.
        identity = subprocess.check_output(['whoami', '/user', '/fo', 'csv', '/nh'],
                                           text=True, timeout=10)
        sid = re.search(r'S-1-5-(?:\d+-)*\d+', identity).group(0)
        executable = str(Path(os.environ['SYSTEMROOT']) / 'System32' / 'icacls.exe')
        def apply(*options):
            subprocess.run([executable,str(path),*options],check=True,
                           stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                           timeout=10,creationflags=subprocess.CREATE_NO_WINDOW)
        apply('/inheritance:r','/grant:r',f'*{sid}:(OI)(CI)F','*S-1-5-18:(OI)(CI)F')
        script = """
$ErrorActionPreference='Stop'
$acl=Get-Acl -LiteralPath $env:ARP_PRIVATE_NEW_DIRECTORY
$rules=@($acl.GetAccessRules($true,$true,[System.Security.Principal.SecurityIdentifier]) | ForEach-Object {
 @{sid=$_.IdentityReference.Value;type=$_.AccessControlType.ToString()}
})
ConvertTo-Json -InputObject $rules -Compress
"""
        env = {k:v for k,v in os.environ.items()
               if k.upper() in {'SYSTEMROOT','WINDIR','PATH','TEMP','TMP'}}
        env['ARP_PRIVATE_NEW_DIRECTORY'] = str(path.absolute())
        result = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-EncodedCommand',
                        base64.b64encode(script.encode('utf-16le')).decode()],
                       env=env,check=True,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,text=True,
                       timeout=15,creationflags=subprocess.CREATE_NO_WINDOW)
        for rule in json.loads(result.stdout):
            entry = rule['sid']
            if not re.fullmatch(r'S-1-(?:\d+-)*\d+', entry):
                raise LLMError('DEBUG_CAPTURE_UNSAFE')
            if rule['type'] == 'Deny':
                apply('/remove:d',f'*{entry}')
            elif entry not in (sid,'S-1-5-18'):
                apply('/remove:g',f'*{entry}')
        apply('/setowner',f'*{sid}')
    else:
        path.chmod(0o700)


class DebugTrace:
    """Bounded internal writer shared by platform summaries and local model capture."""
    def __init__(self, config: TracePolicy, root: Path, provider: str, model: str, key: str, *, run_context=None):
        self.config = TracePolicy.model_validate(config.model_dump())
        self.key = key
        self.provider, self.model = provider, model
        self.root = Path(root)
        self.base = checked_directory(self.root, config.output_dir)
        self.run_context = run_context or current_run() or DebugRun()
        self.run_id = self.run_context.run_id
        self.channel = 'platform' if provider == 'query' and model == 'no_llm' else 'llm'
        self.event_sequence = 0
        self.path = None
        self.sequence = 0
        self.request_count = self.response_count = 0
        self.failures = []
        self.records = {}
        self.ids = {}
        self.diagnostics = {}
        self.current = ContextVar('llm_debug_' + uuid.uuid4().hex, default=None)
        self._mutex = threading.RLock()

    @property
    def status(self):
        return sanitize(dict(run_id=self.run_id, diagnostic_id=self.run_context.diagnostic_id, provider=self.provider, model=self.model,
                    request_count=self.request_count, response_count=self.response_count,
                    captured_response_count=sum(n.startswith('response_') and s == 'SAVED' for n, s in self.records.items()),
                    enabled=True,enabled_source='independent_capture_flags', redacted=True,
                    capture_categories={k:getattr(self.config,k) for k in ('capture_requests','capture_responses','capture_validation_errors')},
                    integrity_status='COMPLETE' if not self.failures else 'INCOMPLETE',
                    failures=list(self.failures), records=dict(self.records)), self.key)

    def _failure(self, status):
        if status not in self.failures:
            self.failures.append(status)

    def _prepare(self):
        checked_directory(self.root, self.config.output_dir)
        self.base.mkdir(parents=True, exist_ok=True)
        self.owner = self.base / self.run_context.user_directory
        self.run_path = self.owner / self.run_id
        for candidate in (self.owner,self.run_path,self.run_path/self.channel):
            checked_directory(self.root,candidate.relative_to(self.root).as_posix())
            if not candidate.exists():
                try:private_directory(candidate)
                except FileExistsError:pass
        self.path = self.run_path/self.channel

    def _write(self, name, value, *, manifest=False):
        """No log exception escapes. A busy cross-process quota lock drops capture."""
        with _LOCK, self._mutex:
            lock = None
            temp = None
            try:
                self._prepare()
                lock_path = self.path / '.writer.lock'
                lock = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                for p in self.path.rglob('*'):
                    if p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & 0x400:
                        raise OSError('Unsafe debug tree')
                target = self.path / name
                if target.is_symlink():
                    raise OSError('Unsafe record')
                payload = json.dumps(sanitize(value, self.key), ensure_ascii=False, indent=2).encode('utf-8')
                cap = self.config.max_file_size_mb * 1024 * 1024
                too_large = len(payload) > cap
                if too_large:
                    self._failure('TOO_LARGE')
                    summary = {k: value[k] for k in ('run_id', 'request_id', 'sequence', 'attempt') if k in value}
                    summary.update(capture_status='TOO_LARGE', original_bytes=len(payload),
                                   sanitized_sha256=hashlib.sha256(payload).hexdigest())
                    payload = json.dumps(summary).encode()
                used = sum(p.stat().st_size for p in self.path.rglob('*') if p.is_file())
                old = target.stat().st_size if target.exists() else 0
                # Reserve 16 KiB for this Run's manifest before any full capture.
                reserve = 0 if manifest else 16384
                if used - old + len(payload) + reserve > self.config.max_total_size_mb * 1024 * 1024:
                    self._failure('TOTAL_LIMIT')
                    self.records[name] = 'TOTAL_LIMIT'
                    return
                fd, temp = tempfile.mkstemp(prefix='.capture_', dir=self.path)
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(payload)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temp, target)
                temp = None
                if not manifest:
                    self.records[name] = 'TOO_LARGE' if too_large else 'SAVED'
            except Exception:
                self._failure('WRITE_FAILED')
                if not manifest:
                    self.records[name] = 'WRITE_FAILED'
            finally:
                if temp is not None:
                    try: os.unlink(temp)
                    except OSError: pass
                if lock is not None:
                    os.close(lock)
                    try: os.unlink(self.path / '.writer.lock')
                    except OSError: pass

    def manifest(self):
        self._write('manifest.json', self.status, manifest=True)

    def request(self, body, endpoint, attempt):
        with self._mutex:
            self.sequence += 1
            self.request_count += 1
            seq = self.sequence
        request_id = uuid.uuid4().hex
        meta = dict(run_id=self.run_id, diagnostic_id=self.run_context.diagnostic_id, request_id=request_id, sequence=seq, attempt=attempt,
                    timestamp=datetime.now(timezone.utc).isoformat())
        self.current.set((meta, f'{seq:06d}'))
        self.ids[request_id] = f'{seq:06d}'
        if self.config.capture_requests:
            self._write(f'request_{seq:06d}.json', dict(**meta, endpoint=endpoint,
                provider=self.provider, model=self.model, capture_status='COMPLETE_REDACTED', body=body))
        self.manifest()

    def response(self, response, elapsed):
        meta, seq = self.current.get()
        self.response_count += 1
        if self.config.capture_responses:
            # Parsing here is observation only; the original response is untouched.
            try:
                payload = sanitize(response.json(), self.key)
                form = 'json'
            except (ValueError, TypeError, RecursionError):
                payload=dict(capture_status='NON_JSON_BODY_OMITTED',content_chars=len(response.text))
                form = 'non_json'
                try:
                    json.loads(response.text)
                except json.JSONDecodeError as exc:
                    self.diagnostic(json_parsing_status='FAILED', json_error_type='JSONDecodeError',
                                    json_error_position=exc.pos, json_error_line=exc.lineno,
                                    json_error_column=exc.colno)
            summaries = []
            if isinstance(payload, dict):
                for choice in payload.get('choices', []) if isinstance(payload.get('choices'), list) else []:
                    content = choice.get('message', {}).get('content') if isinstance(choice, dict) and isinstance(choice.get('message'), dict) else None
                    if isinstance(content, str):
                        summaries.append(dict(content_chars=len(content), content_sha256=digest(content)))
            self._write(f'response_{seq}.json', dict(**meta, http_status=response.status_code,
                elapsed_seconds=elapsed, capture_status='COMPLETE_REDACTED', body_format=form,
                body=payload, content_summaries=summaries))
        self.manifest()

    def diagnostic(self, **values):
        current = self.current.get()
        if current is None or not self.config.capture_validation_errors:
            return
        meta, seq = current
        self.diagnostics.setdefault(seq, {}).update(values)
        self._write(f'diagnostics_{seq}.json', dict(**meta, **self.diagnostics[seq]))
        self.manifest()

    def parser_error(self, exc):
        from pydantic import ValidationError
        values = dict(parser_exception_type=type(exc).__name__)
        if isinstance(exc, json.JSONDecodeError):
            values.update(json_error_position=exc.pos, json_error_line=exc.lineno,
                          json_error_column=exc.colno, json_error_type='JSONDecodeError')
        if isinstance(exc, ValidationError):
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
            known = {'usage', 'prompt_tokens', 'completion_tokens', 'total_tokens',
                     'content', 'tool_calls', 'finish_reason', 'elapsed_seconds', 'retries',
                     'provider', 'model', 'response_model', 'request_id'}
            values.update(schema_validation_status='FAILED', schema_error_count=len(errors),
                schema_error_types=[e['type'] for e in errors[:100]],
                schema_error_locations=[[p if type(p) is int or p in known else 'sha256:' + digest(str(p))
                                         for p in e['loc']] for e in errors[:100]])
        self.diagnostic(**values)

    def record_validation(self, request_id, *, phase, status, json_error_type=None,
                          json_error_position=None, schema_error_locations=(), schema_error_types=(), error_code=None, protocol=None):
        """Explicit cross-layer API. No exception text, input values or raw content."""
        if not self.config.capture_validation_errors:
            return
        if not re.fullmatch(r'[0-9a-f]{32}', request_id):
            raise ValueError('Invalid debug request ID')
        status=status.upper() if isinstance(status,str) else status
        if phase not in {'research', 'final', 'finalization','presentation'} or status not in {'PASSED', 'INVALID_JSON', 'SCHEMA_INVALID', 'REJECTED'}:
            raise ValueError('Invalid validation category')
        allowed_errors = {'JSONDecodeError', 'ValueError', 'TypeError', 'RecursionError', None}
        if json_error_type not in allowed_errors or (json_error_position is not None and (type(json_error_position) is not int or json_error_position < 0)):
            raise ValueError('Invalid JSON error category')
        fields = {'choices', 'message', 'content', 'tool_calls', 'function', 'arguments',
                  'usage', 'prompt_tokens', 'completion_tokens', 'total_tokens', 'requirements',
                  'assessments', 'conflicts', 'claims', 'requirement_id', 'evidence_ids',
                  'question_start', 'question_end', 'description', 'semantic_support'}
        paths = [[part if (type(part) is int and part >= 0) or (isinstance(part, str) and part in fields)
                  else 'sha256:' + digest(str(part)) for part in path[:20]]
                 for path in list(schema_error_locations)[:100] if isinstance(path, (list, tuple))]
        allowed_types = {'missing', 'extra_forbidden', 'string_type', 'int_type', 'list_type',
                         'dict_type', 'literal_error', 'value_error', 'greater_than', 'less_than_equal',
                         'greater_than_equal', 'string_too_long', 'string_too_short', 'too_long', 'too_short'}
        types = [t if t in allowed_types else 'other_validation_error' for t in list(schema_error_types)[:100]]
        known = self.ids.get(request_id)
        if known is None:
            raise ValueError('Unknown debug request ID')
        self._write(f'validation_{known}.json', dict(run_id=self.run_id, request_id=request_id,
            phase=phase, status=status, error_code=safe_code(error_code), protocol=protocol if protocol in ('semantic-lite-v1','semantic-v3','presentation') else None, json_error_type=json_error_type,
            json_error_position=json_error_position, schema_error_locations=paths,
            schema_error_types=types, schema_error_count=len(paths)))
        self.manifest()

    def run_summary(self,result,limits):
        if not self.config.capture_validation_errors:return
        ledger=(result.evidence_report or {}).get('ledger') or {}
        run_id=result.run_id if re.fullmatch(r'a52-[0-9a-f]{32}',result.run_id) else 'unknown'
        self._write('run_summary_'+run_id+'.json',dict(run_id=self.run_id,agent_run_id=run_id,
            timestamp=datetime.now(timezone.utc).isoformat(),status=result.status,
            stop_reason=safe_code(result.stop_reason),model_calls=result.llm_attempts,
            tool_calls=result.executed_tool_calls,evidence_count=ledger.get('item_count',0),
            error_codes=[safe_code(e.get('code')) for e in result.errors[:16]],
            tool_errors=[dict(tool=e.get('name') if e.get('name') in {'search_documents','read_document','find_in_document'} else 'other',
                code=safe_code(e.get('code'))) for e in result.errors[:16] if e.get('kind')=='tool'],
            token_admission={k:v for k,v in (result.retrieval_statistics.get('token_admission') or {}).items()
                if k in {'known_total_tokens','prompt_token_reserve','remaining_completion_tokens','refused'}
                and type(v) in (int,bool) and 0<=v<=10**12},
            budget_package=result.retrieval_statistics.get('budget_package'),
            limits={k:getattr(limits,k) for k in ('max_llm_rounds','max_llm_attempts','max_tool_calls','max_wall_time_seconds','max_total_tokens','max_tool_result_chars')},
            capture_run_id=self.run_id))
        self.manifest()


def safe_code(value):
    return value if isinstance(value,str) and re.fullmatch(r'[A-Z][A-Z0-9_]{0,79}',value) else None


def observe(method):
    """Keep original parser/exception semantics; only report fixed outcomes."""
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        debug = self._debug
        token = debug.current.set(None) if debug else None
        try:
            result = method(self, *args, **kwargs)
        except Exception as exc:
            if debug:
                self._capture('diagnostic', parser_status='FAILED', error_code=exc.code if isinstance(exc, LLMError) else type(exc).__name__)
            raise
        else:
            if debug:
                self._capture('diagnostic', parser_status='PARSED', finish_reason=getattr(result, 'finish_reason', None))
            return result
        finally:
            if debug:
                current = debug.current.get()
                self._last_debug_request.set(current[0]['request_id'] if current else None)
                debug.current.reset(token)
    return wrapper


def trace_for_run(config, root, provider, model, key):
    context = current_run()
    if context is None:
        return DebugTrace(config,root,provider,model,key)
    channel = 'platform' if provider == 'query' and model == 'no_llm' else 'llm'
    identity = (str(Path(root).absolute()),channel)
    with context.lock:
        trace = context.writers.get(identity)
        if trace is None:
            trace = DebugTrace(config,root,provider,model,key,run_context=context)
            context.writers[identity] = trace
        elif (trace.provider,trace.model,trace.key,trace.config) != (provider,model,key,config):
            raise LLMError('DEBUG_CAPTURE_UNSAFE')
        return trace
