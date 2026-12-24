"""C administration: explicit names, source-first M1 registration, no publication."""
import glob
import fnmatch
import hashlib
import os
from pathlib import Path, PurePosixPath
from uuid import uuid4

from agentic_rag.assets import windows_io
from agentic_rag.domain.contracts import Document, KnowledgeBase, VersionRef
from agentic_rag.registry import RegistryConflict, RegistryNotFound
from agentic_rag.registry.repositories import _source_locator_key
from .c_pipeline import _identity, register_parsed_document
from .parsers import SourceSnapshot, LocalTextParser, DoclingParser
from .version_chain import latest_version


def audit_c_name(repo, document):
    """Final-transaction check against all same-KB basename collisions."""
    from agentic_rag.registry.withdrawals import assert_available
    assert_available(repo._db, document.kb_id, document.document_id)
    name = _source_locator_key(PurePosixPath(document.source_locator).name)
    for other in repo.list_effective_documents(document.kb_id):
        if other.document_id != document.document_id and _source_locator_key(PurePosixPath(other.source_locator).name) == name:
            raise RegistryConflict('Document name is ambiguous in this KB')


def find_inputs(patterns, *, allow_html=False):
    found = {}
    for pattern in patterns:
        if not Path(pattern).is_absolute() or '..' in Path(pattern).parts:
            raise ValueError('Each input must be an absolute path without parent traversal')
        # An existing path is literal, even when its name contains [ or ].
        matches = [pattern] if os.path.lexists(pattern) else glob.glob(pattern)
        if not matches:
            raise ValueError('Input pattern matched no files: ' + pattern)
        for name in matches:
            path = Path(name)
            for component in (path, *path.parents):
                if component.is_symlink() or (hasattr(component, 'is_junction') and component.is_junction()):
                    raise ValueError('Input cannot contain links or junctions')
                if component.exists() and getattr(component.lstat(), 'st_file_attributes', 0) & 0x400:
                    raise ValueError('Input cannot contain reparse points')
            if not path.is_file() or path.suffix.lower() not in (('.md', '.docx', '.pdf', '.html') if allow_html else ('.md', '.docx', '.pdf')):
                raise ValueError('Input must be a supported regular file')
            found[os.path.normcase(str(path))] = path
    paths = sorted(found.values(), key=lambda p: os.path.normcase(str(p)))
    keys = [_source_locator_key(path.name) for path in paths]
    if len(set(keys)) != len(keys):
        raise ValueError('Input basenames are ambiguous within the KB')
    return paths


def capture(path):
    before = path.stat()
    with windows_io.open_read(path) as f:
        content = f.read(64 * 1024 * 1024 + 1)
    after = path.stat()
    if len(content) > 64 * 1024 * 1024:
        raise ValueError('Input exceeds asset limit')
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise ValueError('Input changed while reading')
    return content


def ingest_one(service, *, kb_id, path, action, include_identity=False):
    """Register an immutable Source Version, without parsing or publishing."""
    if action not in ('insert', 'update'):
        raise ValueError('Unsupported action')
    name = path.name
    source = capture(path)
    checksum = hashlib.sha256(source).hexdigest()
    with service.registry.transaction() as repo:
        try:
            kb = repo.get_knowledge_base(kb_id)
            documents = repo.list_effective_documents(kb_id)
        except RegistryNotFound:
            if action == 'update':
                raise ValueError('Knowledge base does not exist') from None
            kb = KnowledgeBase(kb_id=kb_id, name=kb_id, status='active', config_revision='1')
            documents = ()
        if kb.status != 'active':
            raise ValueError('Knowledge base is disabled')
        matches = [d for d in documents if _source_locator_key(PurePosixPath(d.source_locator).name) == _source_locator_key(name)]
        from agentic_rag.registry.withdrawals import assert_available
        for match in matches:
            assert_available(repo._db, kb_id, match.document_id)
        if action == 'insert':
            if matches:
                raise RegistryConflict('Document name already exists in this KB')
            document = Document(kb_id=kb_id, document_id='doc-' + uuid4().hex, source_locator=name)
        else:
            if not matches:
                raise RegistryConflict('Document does not exist in the effective collection; use insert')
            if len(matches) != 1 or matches[0].source_locator != name or matches[0].source_base is not None:
                raise RegistryConflict('Document name is missing, ambiguous or not a C source')
            document = matches[0]
        head_row = latest_version(repo._db, kb_id, document.document_id)
    head = head_row['version_id'] if head_row else None
    changed = bool(head_row and head_row['source_sha256'] != checksum)
    if changed:
        version_id, previous = _identity('v-', head, checksum), head
    elif head_row:
        version_id, previous = head, head_row['previous_version_id']
    else:
        version_id, previous = 'v-' + checksum, None
    saved = service.register_document_source(document, version_id, source, create_kb=kb,
        previous_version_id=previous, enforce_version_head=True, expected_version_head=head,
        enforce_c_name_identity=True)
    result = {'name': name, 'status': 'updated' if changed else saved.outcome,
              'version_id': version_id, 'source_sha256': checksum}
    if include_identity:
        result['_document_id'] = document.document_id
    return result


def select_documents(service, kb_id, patterns=None):
    """Resolve explicit C names/globs against Registry metadata, never blob paths."""
    patterns = patterns or ['*']
    if any(not isinstance(p, str) or not p or '/' in p or '\\' in p or ':' in p or p in ('.', '..') for p in patterns):
        raise ValueError('Expected KB document name or basename glob')
    with service.registry.transaction() as repo:
        kb = repo.get_knowledge_base(kb_id)
        if kb.status != 'active':
            raise ValueError('Knowledge base is disabled')
        documents = repo.list_effective_documents(kb_id)
    selected = []
    for pattern in patterns:
        matches = [d for d in documents if fnmatch.fnmatchcase(d.source_locator.casefold(), pattern.casefold())]
        if not matches:
            raise RegistryNotFound('KB document pattern matched no documents: ' + pattern)
        selected.extend(matches)
    unique = {d.document_id: d for d in selected}
    for d in unique.values():
        if (d.source_base is not None or PurePosixPath(d.source_locator).name != d.source_locator
                or Path(d.source_locator).suffix.lower() not in ('.md', '.docx', '.pdf')):
            raise RegistryConflict('Source name/format is not a supported flat C document')
        if sum(_source_locator_key(PurePosixPath(x.source_locator).name) == _source_locator_key(d.source_locator)
               for x in documents) != 1:
            raise RegistryConflict('Document name is ambiguous in this KB')
    return sorted(unique.values(), key=lambda d: (d.source_locator.casefold(), d.document_id))


def parse_one(service, *, document, profile=None, expected_version_id=None):
    """Parse only the current registered Source AssetRef; never open external input."""
    with service.registry.transaction() as repo:
        current = repo.get_document(document.kb_id, document.document_id)
        if current != document:
            raise RegistryConflict('Document metadata changed')
        audit_c_name(repo, document)
        latest = latest_version(repo._db, document.kb_id, document.document_id)
    if latest is None:
        raise RegistryNotFound('Document has no registered Source Version')
    version_id = latest['version_id']
    if expected_version_id is not None and version_id != expected_version_id:
        raise RegistryConflict('Source Version changed since intake')
    ref = VersionRef(kb_id=document.kb_id, document_id=document.document_id, version_id=version_id)
    immutable = service.read_registered_source(ref)
    if hashlib.sha256(immutable).hexdigest() != latest['source_sha256']:
        raise ValueError('Registered Source hash mismatch')
    ext = Path(document.source_locator).suffix.lower().lstrip('.')
    selected = profile or ('markdown' if ext == 'md' else 'docling')
    parser = DoclingParser() if selected == 'docling' else LocalTextParser(selected)
    parsed = parser.parse(SourceSnapshot(immutable, latest['source_sha256'], ext))
    result = register_parsed_document(service, document=document, source=immutable, parsed=parsed,
        previous_version_id=latest['previous_version_id'], version_id=version_id,
        enforce_version_head=True, expected_version_head=version_id, enforce_c_name_identity=True)
    return {'name': document.source_locator, 'status': result.outcome, 'version_id': version_id,
            'source_sha256': latest['source_sha256'], 'derived_sha256': parsed.output_sha256}


def select_delete_document(service, kb_id, name):
    """One exact, unique flat filename; no wildcard deletion."""
    if (not isinstance(name, str) or not name or any(c in name for c in '/\\:*?[]')
            or name in ('.', '..')):
        raise ValueError('Delete requires one exact filename without globs or paths')
    documents = select_documents(service, kb_id, [name])
    if len(documents) != 1 or documents[0].source_locator != name:
        raise RegistryConflict('Delete requires one exact unique filename')
    from agentic_rag.registry.publications import PublicationRepositories
    from agentic_rag.registry.withdrawals import validate_delete_target
    with service.registry.connection() as db:
        db.execute('BEGIN')
        head = PublicationRepositories(db).get_head(kb_id)
        validate_delete_target(db, kb_id, documents[0].document_id, head)
    return documents[0], head
