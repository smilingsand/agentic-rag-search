"""No-flag administrator entrypoint for the explicitly configured default store."""
import ipaddress
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from agentic_rag.config import load_settings, checked_local_path
from agentic_rag.storage_paths import DEFAULT_ROOT
from agentic_rag.kb_storage import _production_root, _production_targets


def _runtime():
    settings = load_settings()
    uuid = settings.opensearch_expected_cluster_uuid
    if not uuid or uuid in ('_na_', '*'):
        raise ValueError('Configure OPENSEARCH_EXPECTED_CLUSTER_UUID before using the default administrator')
    url = settings.opensearch_url
    try:
        parsed = urlsplit(url)
        local = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
        parsed.port
    except (ValueError,TypeError):
        raise ValueError('The default administrator requires a loopback OpenSearch URL') from None
    if (not local or parsed.scheme != 'http' or parsed.username is not None or parsed.path not in ('','/')
            or parsed.query or parsed.fragment):
        raise ValueError('The default administrator requires a loopback OpenSearch URL')
    return {'root': DEFAULT_ROOT, 'cluster_uuid': uuid, 'url': url}


def _marker(root, cluster_uuid):
    marker_path = checked_local_path(root, root / '.r2a8-isolated')
    if not marker_path.is_file() or marker_path.stat().st_nlink != 1 or marker_path.stat().st_size > 4096:
        raise ValueError('Existing Registry is not a recognized default ChangeSet store')
    try:
        marker = json.loads(marker_path.read_text(encoding='utf-8'))
    except (OSError,ValueError) as exc:
        raise ValueError('Invalid default ChangeSet store marker') from exc
    if (type(marker) is not dict or set(marker) != {'revision','root','namespace','cluster_uuid'}
            or marker['revision'] != 1 or marker['root'] != str(root)
            or marker['cluster_uuid'] != cluster_uuid or not isinstance(marker['namespace'],str)
            or not re.fullmatch(r'[0-9a-f]{32}', marker['namespace'])):
        raise ValueError('Default store binding differs from trusted configuration')
    return marker


def _list_documents(root, marker, args):
    from agentic_rag.kb_lifecycle import list_documents
    from agentic_rag.publication.service import PublicationService
    from agentic_rag.registry import instance_lock, migrations
    from agentic_rag.registry.pending_production_schema import check_scope

    registry, store = _production_targets(root)
    instance_lock.require(root)
    # The default Registry uses rollback journaling. Refuse sidecars and WAL
    # before SQLite can open shared memory or attempt journal recovery.
    if any(Path(str(registry.path) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
        raise ValueError('Registry has SQLite sidecars; read-only listing is unavailable')
    with registry.path.open('rb') as header:
        header.seek(18)
        if header.read(2) != b'\x01\x01':
            raise ValueError('Read-only listing requires a rollback-journal Registry')
    try:
        with closing(sqlite3.connect(registry.path.as_uri() + '?mode=ro', uri=True,
                                     isolation_level=None, timeout=registry.busy_timeout_ms / 1000)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            migrations.check_current(db)
            check_scope(PublicationService(registry, store), marker['namespace'], marker['cluster_uuid'], db=db)
            return list_documents(db, kb_id=args.kb, name=args.kb_name)
    except sqlite3.Error as exc:
        raise ValueError(f'Cannot read default Registry: {exc}') from exc


def execute(args):
    """Execute only new/current ChangeSet operations; never adopt unknown stores."""
    config = _runtime()
    root = _production_root(config['root'])
    cluster, url = config['cluster_uuid'], config['url']
    empty_root = root.is_dir() and not any(root.iterdir()) if root.exists() else False
    if args.action == 'new' and (not root.exists() or empty_root):
        from agentic_rag.indexing.index_scope import initialize_scope
        from agentic_rag.registry.pending_production_schema import install
        marker = initialize_scope(str(root),cluster_uuid=cluster,_allow_default=True,_allow_empty_existing=True)
        install(str(root),namespace=marker['namespace'],cluster_uuid=cluster,enabled=True,_allow_default=True)
    else:
        if not root.exists():
            if args.action == 'list':
                return {'knowledge_bases': [], 'registry_path': str(root / 'registry.sqlite3'), 'asset_root': str(root)}
            raise ValueError('Default ChangeSet store does not exist; create a KB first')
        marker = _marker(root,cluster)
    if args.action == 'list-docs':
        return _list_documents(root, marker, args)
    ns = marker['namespace']
    from agentic_rag.production_pending_preparation import open_preparation, query_published
    prep = open_preparation(str(root),namespace=ns,cluster_uuid=cluster)
    prep.pending._default_inputs = True
    if args.action == 'new':
        from agentic_rag.kb_lifecycle import create_kb
        result = create_kb(prep.pub.registry,prep.store,kb_id=args.kb,namespace=ns,require_new=True,name=args.kb_name)
    elif args.action in ('list','status'):
        from agentic_rag.kb_lifecycle import list_kbs
        result = list_kbs(prep.pub.registry,prep.store,kb_id=args.kb if args.action=='status' else None)
        with prep.pub.registry.connection() as db:
            for row in result['knowledge_bases']:
                row['documents'] = db.execute('SELECT count(*) FROM current_documents WHERE kb_id=?',(row['kb_id'],)).fetchone()[0]
    elif args.action == 'cancel':
        from agentic_rag.pending_cli_workflow import cancel_unfinished
        cancelled = cancel_unfinished(prep.pending, args.kb)
        result = {'status': 'cancelled' if cancelled else 'nothing_to_cancel', 'kb_id': args.kb, 'cancelled': cancelled}
    elif args.action == 'query':
        result = query_published(prep,kb_id=args.kb,text=args.text,namespace=ns,cluster_uuid=cluster,url=url)
    elif args.action == 'drop':
        from agentic_rag.production_drop import preview, execute as execute_drop
        if args.dry_run:
            result = preview(prep,args.kb,args.confirm,namespace=ns,cluster_uuid=cluster,url=url)
            result.update(status='preview',dry_run=True)
        else:
            result = execute_drop(prep,args.kb,args.confirm,namespace=ns,cluster_uuid=cluster,url=url)
    elif args.action == 'compact':
        from agentic_rag.compact_pending import compact_workflow
        from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
        from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
        from agentic_rag.production_pending_preparation import verify_source_publication
        backend = ProductionPendingBackend(prep,url=url,namespace=ns,cluster_uuid=cluster,enabled=True)
        try:
            workflow = PendingPublicationWorkflow(prep)
            def verify_source(kb_id, publication_id):
                return verify_source_publication(prep,kb_id=kb_id,publication_id=publication_id,
                    namespace=ns,cluster_uuid=cluster,url=url)
            result = compact_workflow(workflow,args.source_kb,args.kb,dry_run=args.dry_run,source_verifier=verify_source,target_name=args.kb_name)
        finally:
            backend.close()
    else:
        from agentic_rag.pending_cli_workflow import plan_inputs,execute_batch,plan_delete,delete_preview
        from agentic_rag.indexing.production_pending_backend import ProductionPendingBackend
        from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
        snapshot = None
        if args.action == 'delete':
            snapshot, selection = plan_delete(prep.pub, args.kb, args.doc_name)
            if args.dry_run:
                return {**delete_preview(snapshot, selection), 'mode': 'default-production-pending'}
        else:
            directory = getattr(args, 'directory_selection', None)
            patterns = [str(Path(value).absolute()) for value in args.file or []]
            selection = directory if directory is not None else plan_inputs(args.action,patterns,allow_external=True)
        backend = ProductionPendingBackend(prep,url=url,namespace=ns,cluster_uuid=cluster,enabled=True)
        try:
            from agentic_rag.publication.rooted_publication_guard import choose_production_relations
            source_root = args.source_root if getattr(args, 'directory_selection', None) is not None else None
            relation_mode = choose_production_relations(prep.pub, args.kb, source_root)
            workflow = PendingPublicationWorkflow(prep, production_relations=relation_mode)
            result = execute_batch(workflow,kb_id=args.kb,action=args.action,selection=selection,snapshot=snapshot,
                                   source_root=source_root)
            if args.action == 'delete':result.update(documents=selection, count=len(selection))
        finally:
            backend.close()
    result['mode'] = 'default-production-pending'
    return result
