"""Explicit, isolated C ingestion. No publication or external indexing."""
import hashlib
import json
from pathlib import Path

from agentic_rag.config import checked_local_path
from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import Document, KnowledgeBase
from agentic_rag.ingestion import DocumentPersistence
from agentic_rag.registry import Registry
from .c_pipeline import _identity, register_parsed_document
from .version_chain import latest_version

PROJECT = Path(__file__).resolve().parents[3]
CODEX = PROJECT / 'codex'
MARKER = 'c-intake-owner.json'
LOCK = '.c-intake-lock'


def apply_batch(config, rows, *, registry_path, asset_root, resume=False):
    """Register selected immutable snapshots in a new or explicitly resumed sandbox.

    Only cooperating batch runs acquire this lock; unrelated administrative
    writers are outside this isolated experimental interface's contract.
    """
    registry_path, asset_root = Path(registry_path), Path(asset_root)
    if not registry_path.is_absolute() or not asset_root.is_absolute():
        raise ValueError('Registry and asset paths must be absolute')
    target = registry_path.parent
    if registry_path.name != 'registry.sqlite3' or asset_root != target / 'a':
        raise ValueError('Expected target/registry.sqlite3 and target/a')
    for path in (target, registry_path, asset_root, target / MARKER, target / LOCK):
        checked_local_path(CODEX, path)
    if target == CODEX or any(target.is_relative_to(CODEX / p) for p in ('m3k', 'm3_a')):
        raise ValueError('Protected or invalid isolated target')
    source_root = Path(config.source_root)
    checked_local_path(CODEX, source_root)
    if source_root.is_relative_to(target) or target.is_relative_to(source_root):
        raise ValueError('Source and target must not overlap')
    owner = {'format': 'arp-c-intake-isolated-v1', 'kb_id': config.kb_id,
             'source_root': str(source_root)}
    if not any(row.get('status') == 'parsed' for row in rows):
        return [dict(row) for row in rows]
    marker = target / MARKER
    if target.exists():
        if (not resume or not marker.is_file() or marker.stat().st_nlink != 1
                or json.loads(marker.read_text(encoding='utf-8')) != owner):
            raise ValueError('Existing target requires --resume and matching ownership marker')
        if not registry_path.is_file():
            raise ValueError('Incomplete isolated target; inspect manually')
        new = False
    else:
        if resume:
            raise ValueError('Cannot resume a missing isolated target')
        target.mkdir(parents=False, exist_ok=False)
        with marker.open('x', encoding='utf-8') as f:
            json.dump(owner, f, sort_keys=True)
        new = True
    lock = target / LOCK
    with lock.open('x', encoding='ascii') as f:
        f.write('isolated batch in progress\n')
    try:
        registry = Registry(registry_path)
        if new:
            registry.initialize()
        else:
            with registry.connection() as db:
                kb_rows = db.execute('SELECT kb_id FROM knowledge_bases').fetchall()
                if any(row['kb_id'] != config.kb_id for row in kb_rows):
                    raise ValueError('Registry contains an unexpected KB')
        service = DocumentPersistence(registry, AssetStore(asset_root))
        kb = KnowledgeBase(kb_id=config.kb_id, name='Isolated C intake', status='active', config_revision='1')
        output = []
        for row in rows:
            item = dict(row)
            parsed = item.pop('result', None)
            if item['status'] != 'parsed':
                output.append(item)
                continue
            try:
                path = checked_local_path(source_root, source_root / item['source_locator'])
                before = path.stat()
                content = path.read_bytes()
                after = path.stat()
                if ((before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino)
                        or hashlib.sha256(content).hexdigest() != parsed.source_sha256):
                    raise ValueError('Source changed after parsing')
                with registry.connection() as db:
                    latest = latest_version(db, config.kb_id, item['document_id'])
                head = latest['version_id'] if latest else None
                changed = latest is not None and latest['source_sha256'] != parsed.source_sha256
                if changed:
                    version_id = _identity('v-', head, parsed.source_sha256)
                    previous = head
                elif latest:
                    version_id = head
                    previous = latest['previous_version_id']
                else:
                    version_id = 'v-' + parsed.source_sha256
                    previous = None
                document = Document(kb_id=config.kb_id, document_id=item['document_id'], source_locator=item['source_locator'])
                result = register_parsed_document(service, document=document, source=content, parsed=parsed,
                                                  create_kb=kb, enforce_c_source_identity=True,
                                                  version_id=version_id, previous_version_id=previous,
                                                  enforce_version_head=True, expected_version_head=head)
                item.update(status='updated' if changed else result.outcome, source_sha256=parsed.source_sha256,
                            derived_sha256=parsed.output_sha256, version_id=result.registered.version.ref.version_id,
                            previous_version_id=previous,
                            revision_id=_identity('r-', parsed.processor, parsed.processor_version,
                                                  parsed.config_fingerprint))
            except Exception as exc:
                item.update(status='failed', error=f'{type(exc).__name__}: {exc}')
            output.append(item)
        return output
    finally:
        lock.unlink()
