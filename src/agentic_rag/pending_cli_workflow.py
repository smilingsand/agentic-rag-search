"""Single-batch CLI adapter for an explicitly supplied isolated Pending workflow."""
import json
import os
import re
import time
import unicodedata
from fnmatch import fnmatchcase
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from agentic_rag.config import checked_local_path
from agentic_rag.ingestion.c_admin import capture, find_inputs
from agentic_rag.indexing.pending_candidate import build_candidate_spec
from agentic_rag.publication.manifest import digest
from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
from agentic_rag.registry import RegistryConflict
from agentic_rag.registry.pending import current_snapshot
from agentic_rag.storage_paths import PROJECT_ROOT



def scan_source_root(root, patterns=None, *, recursive=False, report=None, exact_files=None):
    """Validate a selection with relative locators without registering identity."""
    root = Path(root)
    if not root.is_absolute() or '..' in root.parts:
        raise ValueError('Source root must be an absolute path without parent traversal')
    for component in (root, *root.parents):
        if component.is_symlink() or (hasattr(component, 'is_junction') and component.is_junction()):
            raise ValueError('Source root cannot contain links or junctions')
        if component.exists() and getattr(component.lstat(), 'st_file_attributes', 0) & 0x400:
            raise ValueError('Source root cannot contain reparse points')
    if not root.is_dir():
        raise ValueError('Source root must be an accessible directory')
    supported = {'.md', '.docx', '.pdf', '.html'}
    if patterns is not None:
        if not patterns or any(not re.fullmatch(r'\*\.[A-Za-z0-9]+', p) for p in patterns):
            raise ValueError('File types must be extension patterns such as *.md')
        suffixes = {p[1:].lower() for p in patterns}
        if not suffixes <= supported:
            raise ValueError('Directory intake supports only *.md, *.docx, *.pdf and *.html')
    else:
        suffixes = supported
    wanted = None
    if exact_files is not None:
        if patterns is not None or not exact_files:
            raise ValueError('Exact root files cannot be combined with file types')
        wanted = {}
        for value in exact_files:
            path = Path(value)
            if (not path.is_absolute() or '..' in path.parts
                    or any(char in str(path) for char in '*?')):
                raise ValueError('Exact root files require absolute literal paths without traversal')
            try:
                path.relative_to(root)
            except ValueError:
                raise ValueError('Exact file must be inside the source root') from None
            key = os.path.normcase(str(path))
            if key in wanted:
                raise ValueError('Duplicate exact root file')
            wanted[key] = path
    selected = []
    counts = {'files_scanned': 0, 'selected': 0, 'ignored_unsupported': 0, 'ignored_by_filter': 0}
    keys = set()
    def onerror(error):
        raise error
    for directory, dirs, files in os.walk(root, topdown=True, followlinks=False, onerror=onerror):
        if recursive:
            for name in dirs:
                child = Path(directory) / name
                if child.is_symlink() or (hasattr(child, 'is_junction') and child.is_junction()) or getattr(child.lstat(), 'st_file_attributes', 0) & 0x400:
                    raise ValueError('Source tree cannot contain links or junctions')
        else:
            dirs.clear()
        for name in files:
            path = Path(directory) / name
            counts['files_scanned'] += 1
            if path.suffix.lower() not in supported:
                counts['ignored_unsupported'] += 1
                continue
            if path.suffix.lower() not in suffixes:
                counts['ignored_by_filter'] += 1
                continue
            locator = unicodedata.normalize('NFC', path.relative_to(root).as_posix())
            key = locator.casefold()
            if key in keys:
                raise ValueError('Input relative locators are ambiguous within the source root')
            keys.add(key)
            if wanted is not None and os.path.normcase(str(path)) not in wanted:
                counts['ignored_by_filter'] += 1
                continue
            if len(str(path)) > 240:
                raise ValueError('Source path is too long')
            # Validate each path without imposing basename uniqueness across directories.
            if find_inputs([str(path)], allow_html=True) != [path]:
                raise ValueError('Source path is ambiguous')
            capture(path)
            selected.append((path, locator))
            counts['selected'] += 1
    if wanted is not None and {os.path.normcase(str(path)) for path, _ in selected} != set(wanted):
        raise ValueError('An exact source-root file is missing or unsupported')
    if report is not None:
        report.update(counts)
    if not selected:
        raise ValueError('Source root selection is empty')
    return tuple(sorted(selected, key=lambda row: row[1]))


@dataclass(frozen=True)
class DirectoryInput:
    path: Path
    locator: str

    def __str__(self):
        return self.locator


def plan_source_root(root, patterns=None, *, recursive=False):
    """Keep the Pending boundary flat until nested identities are supported."""
    selected = scan_source_root(root, patterns, recursive=recursive)
    if any('/' in locator for _, locator in selected):
        raise ValueError('Nested source locators are not yet supported by Pending publication')
    return tuple(find_inputs([str(path) for path, _ in selected]))


def plan_inputs(action, files, *, allow_external=False):
    if not files:
        raise ValueError('At least one input is required')
    if action == 'delete':
        if len(files) != 1 or any(c in files[0] for c in '/\\:*?[]'):
            raise ValueError('Delete requires one exact flat filename')
        return tuple(files)
    if action not in ('insert', 'update'):
        raise ValueError('Unsupported action')
    paths = find_inputs(files, allow_html=True)
    if not allow_external:
        for path in paths:
            checked_local_path(PROJECT_ROOT / 'codex', path)
    return tuple(paths)


def plan_batch_file(path):
    file = Path(path)
    if not file.is_absolute():
        raise ValueError('Batch file must be an absolute path')
    checked_local_path(PROJECT_ROOT / 'codex', file)
    if not file.is_file() or file.stat().st_size > 1024 * 1024:
        raise ValueError('Batch file must be a file no larger than 1 MiB')
    rows = json.loads(capture(file).decode('utf-8-sig'))
    if not isinstance(rows, list) or not rows or len(rows) > 1000:
        raise ValueError('Batch must contain 1..1000 items')
    result = []
    for row in rows:
        if not isinstance(row, dict) or row.get('action') not in ('insert', 'update', 'delete'):
            raise ValueError('Invalid batch action')
        action = row['action']
        key = 'name' if action == 'delete' else 'file'
        if set(row) != {'action', key} or not isinstance(row[key], str):
            raise ValueError('Invalid batch item fields')
        selected = plan_inputs(action, [row[key]])
        if len(selected) != 1:
            raise ValueError('Each batch item must select exactly one file')
        result.append((action, selected[0]))
    return tuple(result)



def match_relative_glob(locator, pattern):
    """Match POSIX path components; ** alone matches zero or more components.

    Matching does not itself authorize deletion.
    """
    for value in (locator, pattern):
        if (not isinstance(value, str) or not value or '\\' in value or ':' in value
                or any(part in ('', '.', '..') for part in value.split('/'))):
            raise ValueError('Expected a safe relative POSIX locator or pattern')
    components, patterns = locator.split('/'), pattern.split('/')
    if any('**' in part and part != '**' for part in patterns):
        raise ValueError('** must be a whole path component')
    @lru_cache(None)
    def match(i, j):
        if j == len(patterns):
            return i == len(components)
        if patterns[j] == '**':
            return match(i, j + 1) or (i < len(components) and match(i + 1, j))
        return i < len(components) and fnmatchcase(components[i], patterns[j]) and match(i + 1, j + 1)
    return match(0, 0)


def plan_delete(publications, kb_id, patterns):
    """Resolve case-sensitive patterns against one sealed ACTIVE snapshot."""
    if not patterns:
        raise ValueError('Delete requires document names or patterns')
    for pattern in patterns:
        match_relative_glob('validation', pattern)
    snapshot = current_snapshot(publications, kb_id)
    from agentic_rag.registry.repositories import _source_locator_key
    by_name = {}
    reservation_keys = set()
    for row in snapshot.documents:
        name = row['source_locator']
        if row['source_base'] is not None or '\\' in name:
            continue
        key = _source_locator_key(name)
        if name in by_name or key in reservation_keys:
            raise ValueError('Ambiguous active document name')
        reservation_keys.add(key)
        by_name[name] = row['document_id']
    selected = set()
    for pattern in patterns:
        # An exact registered name is literal even when it contains glob characters.
        matches = [pattern] if pattern in by_name else [name for name in by_name if match_relative_glob(name, pattern)]
        if not matches:
            raise ValueError('Document name or pattern matched nothing: ' + pattern)
        selected.update(matches)
    names = sorted(selected)
    if len(names) >= len(snapshot.documents):
        raise ValueError('Cannot delete the last effective document')
    return snapshot, names


def delete_preview(snapshot, names):
    return {'dry_run': True, 'action': 'delete', 'documents': names, 'count': len(names),
            'publication_id': snapshot.head.active_publication_id, 'head_revision': snapshot.head.revision}


def cancel_unfinished(pending, kb_id, *, expired_only=False):
    """Release the names held by batches that were interrupted before publication.

    Only open or frozen ChangeSets are touched, so ACTIVE never moves. Each
    cancellation rechecks the header revision under the write lock: a batch
    that advances or commits meanwhile is not cancelled.
    """
    with pending.publications.registry.connection() as db:
        if db.execute('SELECT 1 FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone() is None:
            raise ValueError('KB not found')
        rows = db.execute("""SELECT change_set_id,revision FROM change_sets WHERE kb_id=?
            AND state IN ('open','frozen') AND (? OR expires_at_us<=?) ORDER BY created_at_us,change_set_id""",
            (kb_id, int(not expired_only), time.time_ns() // 1000)).fetchall()
    released = []
    for row in rows:
        try:
            pending.cancel(kb_id, row['change_set_id'], expected_revision=row['revision'])
        except RegistryConflict:
            if not expired_only:
                raise RegistryConflict('The batch changed while being cancelled; it may still be running') from None
            continue
        with pending.publications.registry.connection() as db:
            state = db.execute('SELECT state FROM change_sets WHERE kb_id=? AND change_set_id=?',
                               (kb_id, row['change_set_id'])).fetchone()[0]
        released.append({'change_set_id': row['change_set_id'], 'state': state})
    return released


def release_failed(pending, kb_id, change_set_id):
    """Close one failed batch so the same files can be submitted again at once."""
    with pending.publications.registry.connection() as db:
        row = db.execute('SELECT state,revision FROM change_sets WHERE kb_id=? AND change_set_id=?',
                         (kb_id, change_set_id)).fetchone()
    if row['state'] in ('open', 'frozen'):
        pending.cancel(kb_id, change_set_id, expected_revision=row['revision'])
        return True
    return row['state'] in ('cancelled', 'expired')


def execute_batch(workflow, *, kb_id, action, selection, source_guard=None, snapshot=None, source_root=None):
    """Hold admission across the managed batch and its index operations."""
    if type(workflow) is not PendingPublicationWorkflow:
        raise ValueError('Exact isolated Pending workflow required')
    workflow.prep.pending._check_offline_paths()
    if workflow.pub._mode == 'production' and not workflow.experimental_relations:
        from agentic_rag.publication.rooted_publication_guard import require_unverified_root_disabled
        with workflow.pub.registry.connection() as db:
            db.execute('BEGIN')
            require_unverified_root_disabled(workflow.pub, db, kb_id, source_root)
    from agentic_rag.registry.maintenance_admission import operation
    with operation(workflow.pub, kb_id, 'publish'):
        return _execute_batch_admitted(workflow, kb_id=kb_id, action=action, selection=selection,
                                       source_guard=source_guard, snapshot=snapshot, source_root=source_root)


def _execute_batch_admitted(workflow, *, kb_id, action, selection, source_guard=None, snapshot=None, source_root=None):
    """Freeze the request, prepare every item, then publish the complete batch."""
    snapshot = snapshot if snapshot is not None else current_snapshot(workflow.pub, kb_id)
    current = {row['source_locator']: row for row in snapshot.documents if row['source_base'] is None}
    changes = []
    paths = {}
    for selected in selection:
        item_action, item = selected if action == 'batch' else (action, selected)
        if isinstance(item, DirectoryInput):
            if source_root is None or action not in ('insert', 'update'):
                raise ValueError('Directory items require isolated insert/update and a source root')
            name, item = item.locator, item.path
            root = Path(source_root)
            checked_local_path(root, item)
            if unicodedata.normalize('NFC', item.relative_to(root).as_posix()) != name:
                raise ValueError('Source path differs from the planned relative locator')
            if find_inputs([str(item)], allow_html=True) != [item]:
                raise ValueError('Source path is ambiguous')
        else:
            name = item if item_action == 'delete' else item.name
        row = current.get(name)
        change = {'action': item_action, 'name': name}
        if item_action != 'insert':
            if row is None:
                raise ValueError('Exact current document not found: ' + name)
            change['expected'] = {'version': {'kb_id': kb_id, 'document_id': row['document_id'],
                                              'version_id': row['version_id']},
                                  'revision_id': row['revision_id']}
        if item_action != 'delete':
            if not getattr(workflow.prep.pending, '_default_inputs', False):
                checked_local_path(PROJECT_ROOT / 'codex', item)
            profile = {'.md': 'markdown', '.docx': 'docx-fallback', '.pdf': 'docling', '.html': 'html-text'}[item.suffix.lower()]
            change.update(source_sha256=digest(capture(item)), processing_profile=profile)
            paths[name] = item
        changes.append(change)
    cancel_unfinished(workflow.prep.pending, kb_id, expired_only=True)
    cs = workflow.prep.pending.register(kb_id, expected_head=snapshot.head, changes=changes, source_root=source_root,
                                       nested_delete=action == 'delete' and any('/' in name for name in selection))
    result = {'change_set_id': cs, 'action': action, 'status': 'failed', 'items': []}
    try:
        _run_batch(workflow, kb_id, cs, changes, paths, source_guard, result)
    except Exception as exc:
        result.update(error=f'{type(exc).__name__}: {exc}')
    finally:  # also when interrupted with Ctrl+C
        if result['status'] == 'failed':
            try:
                result['released'] = release_failed(workflow.prep.pending, kb_id, cs)
            except Exception as exc:
                result.update(released=False, release_error=f'{type(exc).__name__}: {exc}')
    return result


def _run_batch(workflow, kb_id, cs, changes, paths, source_guard, result):
    """Record progress in ``result``; the caller settles a batch that did not publish."""
    workflow.prep.enable(kb_id, cs)
    for change in changes:
        name = change['name']
        try:
            ticket = workflow.prep.work_item(kb_id, cs, name)
            if change['action'] != 'delete':
                ticket = workflow.prep.capture_source(ticket, paths[name])
            workflow.prep.parse_item(ticket)
            result['items'].append({'name': name, 'status': 'ready'})
        except Exception as exc:
            result['items'].append({'name': name, 'status': 'failed',
                                    'error': f'{type(exc).__name__}: {exc}'})
    if any(item['status'] != 'ready' for item in result['items']):
        result['stage'] = 'preparation'
        return
    spec = build_candidate_spec(workflow.prep, kb_id, cs)
    pin = workflow.prepare(kb_id, cs, spec)
    result['publication_id'] = pin.target.publication_id
    result['stage'] = 'build'
    workflow.build(pin)
    result['stage'] = 'publish'
    receipt = workflow.publish(pin, source_guard=source_guard)
    result.update(status=receipt.status, stage='published' if receipt.status == 'activated' else 'conflict',
                  result=receipt.model_dump(mode='json'))
