"""Configuration-driven C intake; writes require an explicit isolated apply."""
from dataclasses import dataclass
import argparse
import json
import hashlib
import fnmatch
import sys
import re
from collections import Counter
from pathlib import Path
from .parsers import DoclingParser, LocalTextParser, SourceSnapshot

PROJECT_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class IntakeConfig:
    kb_id: str
    source_root: Path
    formats: tuple[str, ...]
    parser_profiles: dict[str, str]
    document_ids: dict[str, str]
    include: tuple[str, ...] = ('*',)
    exclude: tuple[str, ...] = ()
    recursive: bool = False


def _patterns(patterns):
    if not isinstance(patterns, (list, tuple)):
        raise ValueError('include and exclude must be arrays of relative patterns')
    for pattern in patterns:
        if (not isinstance(pattern, str) or not pattern or '\\' in pattern or ':' in pattern
                or pattern.startswith('/') or any(p in ('', '.', '..') for p in pattern.split('/'))
                or any('**' in p and p != '**' for p in pattern.split('/'))):
            raise ValueError('Invalid relative selection pattern')
    return tuple(patterns)


def _matches(locator, pattern):
    parts, rules = locator.split('/'), pattern.split('/')
    if len(rules) == 1 and rules[0] != '**':
        return fnmatch.fnmatchcase(parts[-1], rules[0])

    def match(i, j):
        if j == len(rules):
            return i == len(parts)
        if rules[j] == '**':
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatch.fnmatchcase(parts[i], rules[j]) and match(i + 1, j + 1)
    return match(0, 0)


def _files(root, recursive):
    pending, files = [root], []
    while pending:
        directory = pending.pop()
        for path in directory.iterdir():
            if path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction()):
                raise ValueError('Source collection contains a link')
            if path.is_dir():
                if recursive:
                    pending.append(path)
            elif path.is_file():
                files.append(path)
    return sorted(files, key=lambda path: path.relative_to(root).as_posix())


def preview(config: IntakeConfig):
    """Read-only preview. Every file requires a caller-supplied stable ID.

    Identity reconciliation/moves and persistence are intentionally not inferred.
    """
    root = Path(config.source_root)
    project = PROJECT_ROOT
    if '..' in root.parts or not root.is_relative_to(project):
        raise ValueError('Source root must remain within project')
    for n in range(1, len(root.relative_to(project).parts) + 1):
        part = project.joinpath(*root.relative_to(project).parts[:n])
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise ValueError('Source path contains a link')
    if not config.kb_id or not root.is_absolute() or not root.is_dir() or root.is_symlink():
        raise ValueError('Invalid KB or source root')
    if hasattr(root, 'is_junction') and root.is_junction():
        raise ValueError('Source root cannot be a junction')
    formats = set(config.formats)
    if not formats or any(x not in ('md', 'docx', 'pdf') for x in formats):
        raise ValueError('Unsupported configured format')
    if set(config.parser_profiles) != formats:
        raise ValueError('Every format requires a parser profile')
    if any(not isinstance(v, str) or not v or any(c.isspace() for c in v) for v in config.document_ids.values()):
        raise ValueError('Invalid explicit Document ID')
    if len(set(config.document_ids.values())) != len(config.document_ids):
        raise ValueError('Document IDs must be unique within a KB')
    include, exclude = _patterns(config.include), _patterns(config.exclude)
    if not include or type(config.recursive) is not bool:
        raise ValueError('include must be nonempty and recursive must be boolean')
    result = []
    for path in _files(root, config.recursive):
        if not path.is_file() or path.suffix.lower().lstrip('.') not in formats:
            continue
        locator = path.relative_to(root).as_posix()
        if not any(_matches(locator, p) for p in include) or any(_matches(locator, p) for p in exclude):
            continue
        doc_id = config.document_ids.get(locator)
        if not doc_id:
            result.append({'source_locator': locator, 'status': 'identity_required'})
            continue
        try:
            before = path.stat()
            data = path.read_bytes()
            after = path.stat()
            if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
                raise ValueError('Source changed while reading')
            ext = path.suffix.lower().lstrip('.')
            profile = config.parser_profiles[ext]
            parser = DoclingParser() if profile == 'docling' else LocalTextParser(profile)
            parsed = parser.parse(SourceSnapshot(data, hashlib.sha256(data).hexdigest(), ext))
            result.append({'source_locator': locator, 'document_id': doc_id, 'status': 'parsed', 'result': parsed})
        except (OSError, ValueError) as exc:
            result.append({'source_locator': locator, 'document_id': doc_id, 'status': 'failed', 'error': str(exc)})
    return result


def main():
    if len(sys.argv) > 1 and sys.argv[1] in ('insert', 'update', 'parse', 'delete'):
        return admin_main()
    parser = argparse.ArgumentParser(description='Read-only C-document intake preview')
    parser.epilog = 'Admin interface: c_intake insert|update|parse|delete --kb KB [--file FILE ...] [--dry-run]'
    parser.add_argument('config', type=Path, nargs='?', help='JSON config (default: project intake.json)')
    parser.add_argument('--config', type=Path, dest='config_option', help='JSON config path')
    parser.add_argument('--apply', action='store_true', help='Register in explicit isolated target')
    parser.add_argument('--resume', action='store_true', help='Allow a previously created isolated target')
    args = parser.parse_args()
    if args.config and args.config_option:
        parser.error('provide either positional config or --config, not both')
    if args.resume and not args.apply:
        parser.error('--resume requires --apply')
    path = args.config_option or args.config or PROJECT_ROOT / 'intake.json'
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
        required = {'kb_id', 'source_root', 'formats', 'parser_profiles', 'document_ids'}
        if not isinstance(data, dict) or not required <= set(data) or set(data) - required - {'include', 'exclude', 'recursive', 'apply_target'}:
            raise ValueError('Unexpected or missing configuration fields')
        if not isinstance(data['formats'], list) or not isinstance(data['parser_profiles'], dict) or not isinstance(data['document_ids'], dict):
            raise ValueError('Invalid formats, parser_profiles or document_ids type')
        config = IntakeConfig(kb_id=data['kb_id'], source_root=Path(data['source_root']),
                              formats=tuple(data['formats']), parser_profiles=data['parser_profiles'],
                              document_ids=data['document_ids'], include=_patterns(data.get('include', ['*'])),
                              exclude=_patterns(data.get('exclude', [])), recursive=data.get('recursive', False))
        rows = preview(config)
        if args.apply:
            target = data.get('apply_target')
            if not isinstance(target, dict) or set(target) != {'registry_path', 'asset_root'}:
                raise ValueError('--apply requires explicit registry_path and asset_root in apply_target')
            from .c_batch import apply_batch
            rows = apply_batch(config, rows, registry_path=target['registry_path'],
                               asset_root=target['asset_root'], resume=args.resume)
    except (OSError, ValueError, TypeError) as exc:
        parser.error(str(exc))
    safe = []
    for row in rows:
        row = dict(row)
        parsed = row.pop('result', None)
        if parsed is not None:
            row.update(source_sha256=parsed.source_sha256, output_sha256=parsed.output_sha256,
                       processor=parsed.processor, processor_version=parsed.processor_version,
                       config_fingerprint=parsed.config_fingerprint, quality=parsed.quality,
                       effective_options=dict(parsed.effective_options), limitations=parsed.limitations)
        safe.append(row)
    print(json.dumps({'kb_id': config.kb_id, 'mode': 'apply' if args.apply else 'preview',
                      'summary': dict(sorted(Counter(row['status'] for row in safe).items())),
                      'documents': safe}, ensure_ascii=False, indent=2))
    success = ('created', 'extended', 'recovered', 'updated') if args.apply else ('parsed',)
    return 1 if not safe or any(row['status'] not in success for row in safe) else 0


def admin_main():
    parser = argparse.ArgumentParser(description='C intake and separate Source parsing; no publication')
    parser.add_argument('action', choices=('insert', 'update', 'parse', 'delete'))
    parser.add_argument('--kb', required=True)
    parser.add_argument('--file', nargs='+', help='External paths for insert/update; KB names or globs for parse')
    parser.add_argument('--profile', choices=('markdown', 'docx-fallback', 'docling'))
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', args.kb):
        parser.error('KB ID must contain only ASCII letters, digits, underscore or hyphen')
    if args.action != 'parse' and not args.file:
        parser.error('--file is required for insert, update and delete')
    if args.profile and args.action != 'parse':
        parser.error('--profile is only available for parse')
    if args.action == 'delete':
        print(json.dumps({'mode': 'dry-run' if args.dry_run else 'delete',
                          'status': 'not_implemented',
                          'reason': 'Delete requires verified M2 Publication activation',
                          'files': args.file}, ensure_ascii=False))
        return 1
    try:
        from .c_admin import find_inputs
        paths = find_inputs(args.file) if args.action != 'parse' else []
        if args.dry_run and args.action != 'parse':
            print(json.dumps({'mode': 'dry-run', 'kb_id': args.kb,
                              'files': [str(path) for path in paths],
                              'note': 'Source selection only; identity conflicts were not checked'}, ensure_ascii=False))
            return 0
        from agentic_rag.assets import AssetStore
        from agentic_rag.ingestion import DocumentPersistence
        from agentic_rag.registry import Registry
        from .c_admin import ingest_one, parse_one, select_documents
        registry = Registry()
        if not registry.path.exists() and args.action != 'parse':
            registry.initialize()
        else:
            with registry.connection():
                pass  # verify schema; never automatically migrate an existing Registry
        service = DocumentPersistence(registry, AssetStore())
        if args.action == 'parse':
            documents = select_documents(service, args.kb, args.file)
            if args.dry_run:
                print(json.dumps({'mode': 'dry-run', 'kb_id': args.kb,
                                  'documents': [d.source_locator for d in documents]}, ensure_ascii=False))
                return 0
        rows = []
        for item in documents if args.action == 'parse' else paths:
            try:
                if args.action == 'parse':
                    rows.append(parse_one(service, document=item, profile=args.profile))
                else:
                    rows.append(ingest_one(service, kb_id=args.kb, path=item, action=args.action))
            except Exception as exc:
                rows.append({'name': item.source_locator if args.action == 'parse' else item.name,
                             'status': 'failed', 'error': f'{type(exc).__name__}: {exc}',
                             'source_may_be_registered': True})
        print(json.dumps({'mode': args.action, 'kb_id': args.kb,
                          'summary': dict(sorted(Counter(r['status'] for r in rows).items())),
                          'documents': rows}, ensure_ascii=False, indent=2))
        return 1 if any(row['status'] == 'failed' for row in rows) else 0
    except Exception as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    print('This module is not a supported CLI entrypoint; use agentic_rag.kb_admin for knowledge base administration.',
          file=sys.stderr)
    raise SystemExit(2)
