"""Unified administrator CLI for KB lifecycle and document pipeline stages."""
import argparse
import json
from pathlib import Path
import sys

from . import _legacy_settings
from .kb_storage import _bootstrap_targets, _check_isolated_path_length, _isolated_targets
from .kb_workflow import STAGES, execute_workflow, execute_production_resume, execute_production_first, plan_workflow


def _workflow_summary(action, plan, result):
    """Summarize only information already returned by the workflow."""
    rows = result.get('documents')
    failed = result.get('status') == 'failed' or any(
        row.get('status') == 'failed' for row in rows or [] if isinstance(row, dict))
    dry_run = result.get('dry_run') is True
    summary = {'operation': action, 'requested_stages': list(plan.stages),
               'outcome': 'dry_run' if dry_run else ('failed' if failed else 'success'),
               'achieved_stage': None if dry_run or failed else result.get('stage')}
    if not dry_run and isinstance(rows, list) and all(
            isinstance(row, dict) and row.get('status') in ('ok', 'failed') for row in rows):
        summary['documents'] = {'total': len(rows),
                                'succeeded': sum(row['status'] == 'ok' for row in rows),
                                'failed': sum(row['status'] == 'failed' for row in rows)}
    return summary


def _pending_summary(action, result):
    """Summarize the returned outcome without treating preparation as publication."""
    status = result.get('status')
    stage = result.get('stage')
    items = result.get('items')
    if status in ('failed', 'conflict', 'blocked', 'partial'):
        outcome = status
    elif result.get('dry_run') is True or status == 'preview':
        outcome = 'dry_run'
    elif action == 'drop' and status == 'deleted':
        outcome = 'success'
    elif (action in ('insert', 'update', 'delete', 'compact') and status == 'activated' and stage == 'published'
          and not (isinstance(items, list) and any(
              isinstance(item, dict) and item.get('status') == 'failed' for item in items))):
        outcome = 'success'
    else:
        outcome = 'unknown'
    if (action == 'compact' and outcome == 'success'
            and isinstance(result.get('compact'), dict)
            and result['compact'].get('summary_verification_error')):
        # The HEAD is already activated; distinguish that from an unverified
        # reporting result without pretending the publication was rolled back.
        outcome = 'partial'

    summary = {'operation': action, 'outcome': outcome,
               'achieved_stage': 'published' if outcome == 'success' and status == 'activated' else None}
    if outcome in ('failed', 'conflict') and isinstance(stage, str):
        summary['failed_stage'] = stage
    receipt = result.get('result')
    head = receipt.get('head') if isinstance(receipt, dict) else None
    revision = head.get('revision') if isinstance(head, dict) else None
    if type(revision) is int and revision >= 0:
        summary['head_revision'] = revision

    if (outcome == 'success' and status == 'activated' and isinstance(items, list) and items
            and all(isinstance(item, dict) and item.get('status') == 'ready' for item in items)):
        summary['documents'] = {'total': len(items), 'succeeded': len(items), 'failed': 0}
    if action == 'compact':
        plan = result.get('compact') or {}
        count = (len(plan['documents']) if isinstance(plan.get('documents'), list) else
                 plan['document_count'] if type(plan.get('document_count')) is int and plan['document_count'] >= 0 else '?')
        summary['message'] = (f"Compact {outcome}: {plan.get('source_kb', '?')} ({plan.get('source_name', '?')}) "
                              f"to {plan.get('target_kb', '?')} ({plan.get('target_name', '?')}), {count} documents")
    elif action == 'drop':
        summary['message'] = f"Drop {outcome}: {result.get('kb_id', '?')} ({result.get('kb_name') or 'unavailable'})"
        if isinstance(result.get('generations'), list):
            summary['message'] += f", {len(result['generations'])} index generations"
        if type(result.get('asset_count')) is int:
            summary['message'] += f", {result['asset_count']} registered assets"
        if outcome == 'partial': summary['message'] += '; cleanup remains, retry required'
    return summary


def _service(create, storage_root=None):
    from agentic_rag.assets import AssetStore
    from agentic_rag.ingestion import DocumentPersistence
    from agentic_rag.registry import Registry
    registry, store = _isolated_targets(storage_root) if storage_root is not None else (Registry(), AssetStore())
    if not registry.path.exists() and create:
        if storage_root is not None:
            raise ValueError('Explicit storage root must be initialized with init first')
        registry.initialize()
    else:
        with registry.connection():
            pass
    return DocumentPersistence(registry, store)


def _admin_targets(args, pending_workflow_factory=None):
    """Resolve the same authorized Registry and AssetStore as the command."""
    if pending_workflow_factory is not None:
        workflow = pending_workflow_factory(args.storage_root)
        workflow.prep.pending._check_offline_paths()
        return workflow.pub.registry, workflow.pub.store, workflow.pub._mode
    if args.offline_test:
        from .offline_cli import _marker
        registry, store = _isolated_targets(args.storage_root)
        _marker(store.root)
        return registry, store, 'offline-test'
    if args.production_pending or args.production_prepare_only:
        from .production_pending_preparation import open_preparation
        prep = open_preparation(args.storage_root, namespace=args.namespace, cluster_uuid=args.cluster_uuid)
        return prep.pub.registry, prep.store, 'production'
    if args.storage_root is not None:
        registry, store = _isolated_targets(args.storage_root)
        return registry, store, 'production'
    from .production_default import _runtime, _marker
    from .kb_storage import _production_root
    from .production_pending_preparation import open_preparation
    config = _runtime()
    root = _production_root(config['root'])
    marker = _marker(root, config['cluster_uuid'])
    prep = open_preparation(str(root), namespace=marker['namespace'], cluster_uuid=config['cluster_uuid'])
    return prep.pub.registry, prep.store, 'production'


def _parser():
    parser = argparse.ArgumentParser(description='KB administration: default and offline Compact use ChangeSet; explicit legacy stages remain separate.',
        epilog='Compact: initial --until parse|index|publish (default publish); resume --from index --until index|publish, or --from publish --until publish, with --workflow. No --from intake/parse or --until intake. Dry-run never writes or needs indexing authorization.')
    parser.add_argument('action', choices=('init', 'insert', 'update', 'delete', 'batch', 'query', 'inspect', 'cancel', 'compact', 'new', 'drop', 'list', 'list-docs', 'status', 'rename', 'b3-status', 'b3-plan', 'b3-maintenance-begin', 'b3-maintenance-status', 'b3-maintenance-end', 'b3-maintenance-rehearse', 'b3-maintenance-recover'),
                        help='compact copies source ACTIVE into a fresh KB, then indexes/publishes by default')
    parser.add_argument('--kb', help='Required for every action except list')
    parser.add_argument('--kb_name', '--kb-name', help='Display name for new/rename/compact target, or exact name to select an existing KB')
    parser.add_argument('--source-kb', help='Source KB for compact; --kb is the new target KB')
    parser.add_argument('--source_kb_name', '--source-kb-name', help='Exact source KB display name for compact')
    parser.add_argument('--force', action='store_true', help='Skip interactive Drop confirmation only')
    parser.add_argument('--name', help='Deprecated; delete requires --doc_name')
    parser.add_argument('--doc_name', '--doc-name', nargs='+', help='Delete registered document names or case-sensitive glob patterns')
    parser.add_argument('--file', nargs='+', help='Input paths/globs; with --source-root use exact absolute files within the root')
    parser.add_argument('--source-root', help='Directory for root-bound insert/update inputs; --file selects exact files inside it')
    parser.add_argument('--file_type', '--file-type', nargs='+', help='Directory extension patterns, e.g. *.md')
    recursion = parser.add_mutually_exclusive_group()
    recursion.add_argument('--recursive', dest='recursive', action='store_true', default=None)
    recursion.add_argument('--no-recursive', dest='recursive', action='store_false')
    parser.add_argument('--from', dest='from_stage', choices=STAGES, help='First stage (default: intake; compact: fresh Prepare/Parse, not a resume stage)')
    parser.add_argument('--until', choices=STAGES, help='Last stage inclusive (default: publish)')
    parser.add_argument('--storage-root', help='Explicit isolated storage root under project codex/')
    parser.add_argument('--namespace', help='Registry namespace for init or new (32 lowercase hexadecimal characters)')
    parser.add_argument('--enable-production-bootstrap', action='store_true', help='Explicitly authorize creation of a new local Registry')
    parser.add_argument('--workflow', help='Exact Compact workflow token for index/publish resume')
    parser.add_argument('--enable-production-indexing', action='store_true', help='Explicitly authorize isolated production Pending or Compact indexing')
    parser.add_argument('--dry-run', action='store_true', help='Select only; do not write')
    parser.add_argument('--type', choices=('B', 'C'), help='KB scenario for new (not persisted)')
    parser.add_argument('--confirm', help='Exact KB ID for legacy offline diagnostic operations only')
    parser.add_argument('--offline-test', action='store_true', help='Explicit codex-only synthetic development environment')
    parser.add_argument('--bound-instance', action='store_true', help='Use the experimental fresh synthetic instance process lock')
    parser.add_argument('--experimental-b', action='store_true', help='Sandbox-only B or mixed B/C Compact or Full Drop')
    parser.add_argument('--production-prepare-only', action='store_true', help='Explicit isolated production preparation; never indexes or publishes')
    parser.add_argument('--production-pending', action='store_true', help='Explicit isolated production ChangeSet publication')
    parser.add_argument('--opensearch-url', help='Explicit loopback OpenSearch HTTP endpoint')
    parser.add_argument('--cluster-uuid', help='Exact cluster UUID for isolated production operations')
    parser.add_argument('--text', help='Query text (offline literal match or production BM25)')
    parser.add_argument('--change-set', help='Exact ChangeSet ID for offline inspection or cancellation')
    parser.add_argument('--batch-file', help='Absolute path to a synthetic mixed-action JSON batch')
    parser.add_argument('--prepare-drop', action='store_true', help='Close admission for an offline KB; no deletion')
    parser.add_argument('--inventory-drop', action='store_true', help='Save a provisional offline drop inventory; no deletion')
    parser.add_argument('--rehearse-drop', action='store_true', help='Roll back a scoped offline Registry disposal rehearsal')
    parser.add_argument('--drop-task', help='Exact existing offline drop task ID')
    return parser


def _absolute_root_input(value, cwd, option):
    path = Path(value)
    if not value or '..' in path.parts:
        raise ValueError(f'{option} requires a nonempty path without parent traversal')
    if path.is_absolute():
        return str(path)
    if path.anchor:
        raise ValueError(f'{option} requires a fully qualified absolute path or a path relative to the working directory')
    # Keep links visible to scan_source_root and use the same cwd for all inputs.
    return str(cwd / path)


def _main(argv=None, *, pending_workflow_factory=None, bound_instance=False, _public_args=None):
    parser = _parser()
    args = parser.parse_args(argv) if _public_args is None else _public_args
    directory_selection = None
    intake_report = None
    try:
        if args.action == 'list-docs':
            if (bound_instance or pending_workflow_factory is not None
                    or (args.kb is None) == (args.kb_name is None)
                    or args.recursive is not None
                    or any(value != parser.get_default(name) for name, value in vars(args).items()
                           if name not in ('action', 'kb', 'kb_name', 'recursive'))):
                raise ValueError('list-docs requires --kb or --kb_name in the default store')
            from .production_default import execute
            print(json.dumps(execute(args), ensure_ascii=False, indent=2))
            return 0
        if args.action == 'b3-maintenance-rehearse':
            if not bound_instance or not args.offline_test or not args.storage_root or not args.kb:
                raise ValueError('Rehearsal requires a bound offline instance and --kb')
            for name, value in vars(args).items():
                if name == 'recursive' and value is None:
                    continue
                if name not in ('action', 'kb', 'storage_root', 'offline_test') and value != parser.get_default(name):
                    raise ValueError('Unexpected rehearsal option: ' + name)
            from .offline_cli import workflow
            from .registry.maintenance_admission import rehearse_bound
            result = rehearse_bound(workflow(args.storage_root).pub, args.kb)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.action in ('b3-maintenance-begin', 'b3-maintenance-end', 'b3-maintenance-recover'):
            raise ValueError('B3 maintenance begin/end are unavailable: unregistered processes and in-flight work cannot yet be excluded')
        if args.action in ('b3-status', 'b3-plan', 'b3-maintenance-status'):
            if not args.kb or not args.storage_root or pending_workflow_factory is not None:
                raise ValueError('B3 inspection requires --kb and an explicit isolated --storage-root')
            for name, value in vars(args).items():
                if name == 'recursive' and value is None:
                    continue
                if name == 'recursive' or (name not in ('action', 'kb', 'storage_root') and value != parser.get_default(name)):
                    raise ValueError('B3 inspection accepts only --kb and --storage-root; unexpected ' + name)
            from .storage_status import inspect
            print(json.dumps(inspect(args.storage_root, args.kb, plan=args.action == 'b3-plan'), ensure_ascii=False, indent=2))
            return 0
        if args.source_root is None:
            if args.file_type is not None or args.recursive is not None:
                raise ValueError('--file_type and recursion options require --source-root')
        else:
            if args.action not in ('insert', 'update'):
                raise ValueError('--source-root is only valid for insert/update')
            if args.file is not None and args.file_type is not None:
                raise ValueError('--source-root --file cannot be combined with --file_type')
            if args.file is not None and args.recursive is False:
                raise ValueError('--source-root --file cannot be combined with --no-recursive')
            if _public_args is not None:
                cwd = Path.cwd()
                args.source_root = _absolute_root_input(args.source_root, cwd, '--source-root')
                if args.file is not None:
                    args.file = [_absolute_root_input(value, cwd, '--file') for value in args.file]
            if args.offline_test or args.production_pending or args.production_prepare_only or pending_workflow_factory is not None:
                from .config import checked_local_path
                from .storage_paths import PROJECT_ROOT
                checked_local_path(PROJECT_ROOT / 'codex', Path(args.source_root))
            from .pending_cli_workflow import plan_source_root, scan_source_root, DirectoryInput
            intake_report = {}
            scanned = scan_source_root(args.source_root, args.file_type,
                                       recursive=True if args.file is not None else bool(args.recursive),
                                       report=intake_report, exact_files=args.file)
            if args.production_prepare_only:
                raise ValueError('Directory intake is not supported by preparation-only mode')
            directory_selection = tuple(DirectoryInput(path, locator) for path, locator in scanned)
            args.file = [str(item.path) for item in directory_selection]
            args.directory_selection = directory_selection
        if args.experimental_b and (not args.offline_test or args.action not in ('compact', 'drop')):
            raise ValueError('--experimental-b is only available for offline-test compact/drop')
        if args.experimental_b and (args.prepare_drop or args.inventory_drop or args.rehearse_drop):
            raise ValueError('--experimental-b does not support diagnostic Drop stages')
        if args.experimental_b and args.drop_task and args.dry_run:
            raise ValueError('Drop receipt replay cannot be a dry-run')
        if args.force and args.action != 'drop':
            raise ValueError('--force is only valid for drop')
        if args.action == 'drop' and args.force and args.dry_run:
            raise ValueError('drop cannot combine --force and --dry-run')
        if args.action == 'drop' and not (args.prepare_drop or args.inventory_drop or args.rehearse_drop):
            if args.confirm is not None:
                raise ValueError('drop no longer accepts --confirm; use interactive confirmation or --force')
            if not args.dry_run and not args.force and not sys.stdin.isatty():
                raise ValueError('drop requires an interactive terminal or --force')
            if args.dry_run and args.offline_test:
                from .offline_cli import require_quiescent
                require_quiescent(args.storage_root)
        if args.source_kb_name is not None and args.action != 'compact':
            raise ValueError('--source_kb_name is only valid for compact')
        if args.action == 'delete':
            if args.name is not None or args.file is not None:
                if _public_args is not None:
                    raise ValueError('delete requires --doc_name; --file is not supported')
                raise ValueError('delete requires --doc_name; --name and --file are not supported')
            if not args.doc_name:
                raise ValueError('delete requires --doc_name')
        elif args.doc_name is not None:
            raise ValueError('--doc_name is only valid for delete')
        if args.action in ('list', 'init') and args.kb_name is not None:
            if _public_args is not None:
                raise ValueError('list does not accept --kb_name')
            raise ValueError('list/init do not accept --kb_name')
        if args.action in ('new', 'compact') and args.kb is None:
            raise ValueError(f'{args.action} requires a new --kb ID')
        if args.action == 'new' and args.kb_name is not None:
            from .kb_lifecycle import _display_name
            _display_name(args.kb_name)
        if args.action not in ('new', 'rename', 'compact', 'list', 'init') and args.kb is None and args.kb_name is not None:
            from .kb_lifecycle import resolve_kb_name
            registry, store, mode = _admin_targets(args, pending_workflow_factory)
            args.kb = resolve_kb_name(registry, store, args.kb_name, mode=mode)
        if args.action == 'compact':
            if args.kb_name is not None:
                from .kb_lifecycle import _display_name
                _display_name(args.kb_name)
            if args.source_kb is None and args.source_kb_name is not None:
                from .kb_lifecycle import resolve_kb_name
                registry, store, mode = _admin_targets(args, pending_workflow_factory)
                args.source_kb = resolve_kb_name(registry, store, args.source_kb_name, mode=mode)
        if args.action == 'drop' and not (args.prepare_drop or args.inventory_drop or args.rehearse_drop):
            if not args.kb:
                raise ValueError('drop requires --kb or --kb_name')
            registry, store, mode = _admin_targets(args, pending_workflow_factory)
            from .kb_lifecycle import _binding
            with registry.connection() as db:
                _binding(db, store, mode=mode)
                row = db.execute('SELECT name FROM knowledge_bases WHERE kb_id=?', (args.kb,)).fetchone()
            args.drop_display = row['name'] if row else None
            if not args.dry_run and not args.force:
                if args.drop_display is None:
                    raise ValueError('KB display name unavailable; use --force only to resume verified cleanup')
                print(f"Irreversibly destroy KB {args.kb} ({args.drop_display}), including Registry history, assets and indexes?\nType Y to continue: ", file=sys.stderr, end='', flush=True)
                if sys.stdin.readline().strip().lower() != 'y':
                    raise ValueError('Drop cancelled; no cleanup started')
            args.confirm = args.kb
        if args.action == 'rename':
            if args.name is not None:
                raise ValueError('rename does not accept --name; use --kb_name for the new display name')
            if (not args.kb or args.kb_name is None or args.file or args.text or args.source_kb or args.confirm
                    or args.dry_run or args.from_stage or args.until or args.workflow or args.type
                    or args.enable_production_bootstrap or args.enable_production_indexing or args.batch_file
                    or args.change_set or args.prepare_drop or args.inventory_drop or args.rehearse_drop or args.drop_task
                    or args.opensearch_url or ((args.namespace or args.cluster_uuid)
                                               and not (args.production_pending or args.production_prepare_only))):
                raise ValueError('rename requires --kb ID and --kb_name NEW_DISPLAY_NAME')
            from .kb_lifecycle import _display_name
            _display_name(args.kb_name)
            registry, store, mode = _admin_targets(args, pending_workflow_factory)
            from .kb_lifecycle import rename_kb
            result = rename_kb(registry, store, kb_id=args.kb, name=args.kb_name, mode=mode,
                               **({'require_unique': True} if bound_instance else {}))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if (not args.offline_test and not args.production_pending and not args.production_prepare_only
                and pending_workflow_factory is None and args.storage_root is None
                and (args.action in ('new','insert','update','delete','query','list','status','compact','drop')
                     or (args.action == 'cancel' and _public_args is not None))):
            if (any((args.namespace,args.cluster_uuid,args.opensearch_url,args.enable_production_bootstrap,
                     args.enable_production_indexing,args.workflow,args.from_stage,args.until,
                     args.type,args.batch_file,args.change_set,args.prepare_drop,
                     args.inventory_drop,args.rehearse_drop,args.drop_task))
                    or (args.action != 'list' and not args.kb) or (args.action == 'list' and args.kb)
                    or (args.action == 'compact' and (not args.source_kb or args.file or args.name or args.text))
                    or (args.action != 'compact' and args.source_kb)
                    or (args.action not in ('compact','drop','delete') and args.dry_run)
                    or (args.action == 'drop' and (args.confirm != args.kb or args.file or args.name or args.text))
                    or (args.action != 'drop' and args.confirm)
                    or (args.action in ('new','list','status','cancel') and (args.file or args.name or args.text))
                    or (args.action in ('insert','update') and (not args.file or args.name or args.text))
                    or (args.action == 'delete' and (not args.doc_name or args.text))
                    or (args.action == 'query' and (not args.text or args.file or args.name))):
                raise ValueError('Invalid default administrator action options')
            from .production_default import execute
            result = execute(args)
            if _public_args is not None:
                result = {key: value for key, value in result.items() if key != 'mode'}
                if args.action == 'compact' and isinstance(result.get('compact'), dict):
                    result['compact'] = {key: value for key, value in result['compact'].items() if key != 'mode'}
            if intake_report is not None:
                result['intake'] = intake_report
            if args.action == 'drop': result['kb_name'] = args.drop_display
            if args.action in ('insert', 'update', 'delete', 'compact', 'drop'):
                result['summary'] = _pending_summary(args.action, result)
                if intake_report is not None:
                    result['summary']['message'] = f"{args.action.capitalize()} {result['summary']['outcome']}: {intake_report['selected']} files selected"
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return 1 if result.get('status') in ('failed','conflict','blocked','partial') else 0
        if _public_args is not None:
            raise ValueError('Invalid default administrator action options')
        if args.production_pending:
            if (args.production_prepare_only or args.offline_test or pending_workflow_factory is not None
                    or args.action not in ('insert','update','delete','query') or not args.kb or not args.storage_root or not args.namespace
                    or not args.cluster_uuid or not args.opensearch_url
                    or (args.action in ('insert','update','delete') and not args.enable_production_indexing and not (args.action == 'delete' and args.dry_run))
                    or (args.action == 'query' and (args.enable_production_indexing or args.file or not args.text))
                    or args.enable_production_bootstrap or args.workflow or args.from_stage or args.until
                    or (args.dry_run and args.action != 'delete') or args.type or args.confirm or args.source_kb
                    or args.name
                    or args.batch_file or (args.text and args.action != 'query') or args.change_set or args.prepare_drop
                    or args.inventory_drop or args.rehearse_drop or args.drop_task):
                raise ValueError('Production Pending requires valid action options, isolated root, namespace, cluster UUID, loopback URL and write authorization')
            from .production_pending_preparation import open_preparation
            from .indexing.production_pending_backend import ProductionPendingBackend
            from .publication.pending_workflow import PendingPublicationWorkflow
            from .pending_cli_workflow import execute_batch, plan_inputs
            prep = open_preparation(args.storage_root, namespace=args.namespace, cluster_uuid=args.cluster_uuid)
            if args.action == 'query':
                from .production_pending_preparation import query_published
                result = query_published(prep, kb_id=args.kb, text=args.text, namespace=args.namespace,
                                         cluster_uuid=args.cluster_uuid, url=args.opensearch_url)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            snapshot = None
            if args.action == 'delete':
                from .pending_cli_workflow import plan_delete, delete_preview
                snapshot, selection = plan_delete(prep.pub, args.kb, args.doc_name)
                if args.dry_run:
                    print(json.dumps(delete_preview(snapshot, selection), ensure_ascii=False, indent=2))
                    return 0
            else:
                selection = directory_selection if directory_selection is not None else plan_inputs(args.action, args.file)
            backend = ProductionPendingBackend(prep, url=args.opensearch_url, namespace=args.namespace,
                                               cluster_uuid=args.cluster_uuid, enabled=True)
            try:
                from .publication.rooted_publication_guard import choose_production_relations
                source_root = args.source_root if directory_selection is not None else None
                relation_mode = choose_production_relations(prep.pub, args.kb, source_root)
                workflow = PendingPublicationWorkflow(prep, production_relations=relation_mode)
                result = execute_batch(workflow, kb_id=args.kb,
                                       action=args.action, selection=selection, snapshot=snapshot,
                                       source_root=source_root)
                if args.action == 'delete': result.update(documents=selection, count=len(selection))
            finally:
                backend.close()
            result['mode'] = 'isolated-production-pending'
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result['status'] == 'activated' else 1
        if args.opensearch_url is not None:
            raise ValueError('--opensearch-url requires --production-pending')
        if args.production_prepare_only:
            if (args.offline_test or pending_workflow_factory is not None or not args.storage_root or not args.cluster_uuid
                    or not args.kb or args.action not in ('init','new','insert') or args.enable_production_indexing
                    or args.workflow or args.from_stage or args.until or args.dry_run or args.name or args.type
                    or args.confirm or args.source_kb or args.batch_file or args.text or args.change_set
                    or args.prepare_drop or args.inventory_drop or args.rehearse_drop or args.drop_task):
                raise ValueError('Invalid isolated production preparation options')
            from .production_pending_preparation import open_preparation, prepare_insert
            if args.action == 'init':
                if not args.enable_production_bootstrap or args.namespace or args.file:
                    raise ValueError('Production preparation init requires bootstrap authorization and a fresh root')
                from .indexing.index_scope import initialize_scope
                from .registry.pending_production_schema import install
                marker = initialize_scope(args.storage_root, cluster_uuid=args.cluster_uuid)
                install(args.storage_root, namespace=marker['namespace'], cluster_uuid=args.cluster_uuid, enabled=True)
                result = {'status':'initialized', 'mode':'production-preparation-only', 'namespace':marker['namespace'], 'published':False}
            else:
                if not args.namespace or args.enable_production_bootstrap:
                    raise ValueError('Production preparation requires the exact namespace')
                prep = open_preparation(args.storage_root, namespace=args.namespace, cluster_uuid=args.cluster_uuid)
                if args.action == 'new':
                    if args.file:
                        raise ValueError('new does not accept files')
                    from .kb_lifecycle import create_kb
                    result = create_kb(prep.pub.registry, prep.store, kb_id=args.kb, namespace=args.namespace, name=args.kb_name)
                    result['mode'] = 'production-preparation-only'
                else:
                    from .pending_cli_workflow import plan_inputs
                    result = prepare_insert(prep, kb_id=args.kb, paths=plan_inputs('insert', args.file))
                    result['mode'] = 'production-preparation-only'
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result['status'] in ('initialized','created','exists','prepared') else 1
        if args.cluster_uuid is not None:
            raise ValueError('--cluster-uuid requires an isolated production mode')
        if (args.inventory_drop or args.rehearse_drop or args.drop_task) and not (args.offline_test and args.action == 'drop' and args.experimental_b and args.drop_task and not args.inventory_drop and not args.rehearse_drop) and (not args.offline_test or args.action != 'drop' or not args.drop_task or args.inventory_drop == args.rehearse_drop):
            raise ValueError('Exactly one offline drop inventory or rehearsal requires --drop-task')
        if args.prepare_drop and (not args.offline_test or args.action != 'drop'):
            raise ValueError('--prepare-drop requires offline drop')
        if args.text is not None and args.action != 'query':
            raise ValueError('--text is only valid for offline query')
        if args.change_set is not None and args.action not in ('inspect', 'cancel') and not (args.offline_test and args.experimental_b and args.action == 'compact'):
            raise ValueError('--change-set is only valid for offline inspect/cancel')
        if args.batch_file is not None and args.action != 'batch':
            raise ValueError('--batch-file is only valid for batch')
        if args.offline_test:
            if pending_workflow_factory is not None or args.action not in ('init', 'new', 'insert', 'update', 'delete', 'batch', 'query', 'inspect', 'cancel', 'list', 'status', 'drop', 'compact'):
                raise ValueError('Unsupported offline action')
            if not args.storage_root:
                raise ValueError('Offline mode requires --storage-root')
            if args.from_stage or args.until:
                raise ValueError('Offline mode does not support legacy stage flags')
            if args.enable_production_indexing or args.enable_production_bootstrap:
                raise ValueError('Production flags cannot be used in offline mode')
            from .offline_cli import batch_status, initialize, query, workflow
            if args.action == 'drop' and args.rehearse_drop:
                if (not args.kb or args.confirm != args.kb or args.file or args.name or args.workflow
                        or args.namespace or args.type or args.source_kb or args.dry_run or args.prepare_drop):
                    raise ValueError('Offline rehearsal requires --kb, matching --confirm and --drop-task')
                from .registry.offline_disposal_rehearsal import rehearse
                print(json.dumps(rehearse(workflow(args.storage_root), args.kb, args.drop_task), ensure_ascii=False, indent=2))
                return 0
            if args.action == 'drop' and args.inventory_drop:
                if (not args.kb or args.confirm != args.kb or args.file or args.name or args.workflow
                        or args.namespace or args.type or args.source_kb or args.dry_run or args.prepare_drop):
                    raise ValueError('Offline inventory requires --kb, matching --confirm and --drop-task')
                from .offline_cli import inventory_drop
                print(json.dumps(inventory_drop(args.storage_root, args.kb, args.confirm, args.drop_task), ensure_ascii=False, indent=2))
                return 0
            if args.action == 'drop' and args.prepare_drop:
                if (not args.kb or args.confirm != args.kb or args.file or args.name or args.workflow
                        or args.namespace or args.type or args.source_kb or args.dry_run):
                    raise ValueError('Offline drop preparation requires --kb and matching --confirm')
                from .offline_cli import prepare_drop
                print(json.dumps(prepare_drop(args.storage_root, args.kb, args.confirm), ensure_ascii=False, indent=2))
                return 0
            if args.action == 'drop' and not (args.dry_run or args.prepare_drop or args.inventory_drop or args.rehearse_drop):
                if (not args.kb or args.confirm != args.kb or args.file or args.name or args.workflow
                        or args.namespace or args.type or args.source_kb):
                    raise ValueError('Offline drop requires --kb and matching --confirm')
                from .offline_cli import execute_drop
                result = execute_drop(args.storage_root, args.kb, args.confirm, _b_aware=args.experimental_b,
                                      _receipt_id=args.drop_task,
                                      **({'_owner_credential': _legacy_settings.read(_legacy_settings.SYNTHETIC_OWNER_TOKEN)} if bound_instance else {}))
                if args.experimental_b: result['mode'] = 'offline-test-experimental-b'
                result['kb_name'] = args.drop_display
                result['summary'] = _pending_summary('drop', result)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if result['status'] == 'deleted' else 1
            if args.action == 'drop' and args.dry_run:
                if (not args.kb or args.confirm != args.kb or args.file or args.name or args.workflow
                        or args.namespace or args.type or args.source_kb):
                    raise ValueError('Offline drop preview requires --kb and matching --confirm')
                from .offline_cli import drop_preview
                result = drop_preview(args.storage_root, args.kb, args.confirm)
                result.update(kb_name=args.drop_display, dry_run=True)
                result['summary'] = _pending_summary('drop', result)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0
            if args.action == 'compact':
                if (not args.kb or (not args.source_kb and not (args.experimental_b and args.change_set)) or args.file or args.name or args.workflow
                        or args.namespace or args.type or args.confirm):
                    raise ValueError('Offline compact requires --kb and --source-kb, or an experimental ChangeSet resume')
                if bound_instance:
                    if not args.experimental_b:
                        raise ValueError('Bound Compact requires --experimental-b')
                    if not args.change_set:
                        registry, store = _isolated_targets(args.storage_root)
                        with registry.connection() as db:
                            if db.execute('SELECT 1 FROM knowledge_bases WHERE name=? COLLATE BINARY LIMIT 1', (args.kb_name or args.kb,)).fetchone():
                                raise ValueError('Compact target name already belongs to a KB')
                from .offline_cli import compact
                result = compact(args.storage_root, args.source_kb, args.kb, dry_run=args.dry_run, target_name=args.kb_name,
                                 experimental_b=args.experimental_b, change_set=args.change_set)
                result['summary'] = _pending_summary('compact', result)
                print(json.dumps(result, ensure_ascii=False, indent=2))
                return 0 if args.dry_run or result['status'] == 'activated' else 1
            if args.action == 'init':
                if args.file or args.name or args.workflow or args.namespace or args.type or args.dry_run:
                    raise ValueError('Offline init accepts only --kb and --storage-root')
                print(json.dumps(initialize(args.storage_root, bound_instance=bound_instance), ensure_ascii=False, indent=2))
                return 0
            if args.action == 'query':
                if not args.kb or args.text is None or args.file or args.name or args.workflow or args.dry_run:
                    raise ValueError('Offline query requires --kb and --text')
                print(json.dumps(query(args.storage_root, args.kb, args.text), ensure_ascii=False, indent=2))
                return 0
            if args.action in ('inspect', 'cancel'):
                if not args.kb or not args.change_set or args.file or args.name or args.workflow or args.dry_run:
                    raise ValueError('Offline inspect/cancel requires --kb and --change-set')
                print(json.dumps(batch_status(args.storage_root, args.kb, args.change_set,
                                              cancel=args.action == 'cancel'), ensure_ascii=False, indent=2))
                return 0
            if bound_instance:
                from .publication.pending_workflow import PendingPublicationWorkflow
                pending_workflow_factory = lambda root: PendingPublicationWorkflow(
                    workflow(root).prep, experimental_relations=True)
            else:
                pending_workflow_factory = workflow
        elif args.action in ('query', 'inspect', 'cancel'):
            raise ValueError('Synthetic query and batch operations require --offline-test')
        if args.name is not None:
            raise ValueError('--name is not supported; delete requires --file')
        if args.action != 'list' and not args.kb:
            raise ValueError(f'{args.action} requires --kb')
        if args.action == 'compact':
            from .kb_compact import compact_plan, execute_compact, CompactStageError
            if args.file or args.namespace or args.type or args.confirm or args.enable_production_bootstrap:
                raise ValueError('compact does not accept --file/--namespace/--type/--confirm/bootstrap options')
            plan = compact_plan(args.from_stage, args.until or 'publish', args.dry_run)
            if plan.stages[0] == 'parse' and (not args.source_kb or args.workflow):
                raise ValueError('Initial Compact requires --source-kb and a fresh --kb, without --workflow')
            if plan.stages[0] != 'parse' and not args.workflow:
                raise ValueError('Compact resume requires --workflow; --source-kb is optional and must match if provided')
            persistence = _service(False, args.storage_root) if args.storage_root is not None else _service(False)
            def announce_compact(token):
                print(json.dumps({'workflow_id': token, 'stage': 'parsed', 'resume_action': 'compact'}),
                      file=sys.stderr, flush=True)
            try:
                result = execute_compact(persistence, plan=plan, source_kb=args.source_kb, target_kb=args.kb,
                    workflow_id=args.workflow, enabled=args.enable_production_indexing,
                    allowed_kb=_legacy_settings.read(_legacy_settings.ALLOWED_KB), namespace=_legacy_settings.read(_legacy_settings.NAMESPACE),
                    url=_legacy_settings.read(_legacy_settings.OPENSEARCH_URL), cluster_uuid=_legacy_settings.read(_legacy_settings.CLUSTER_UUID),
                    announce=announce_compact)
            except CompactStageError:
                raise
            except Exception as exc:
                raise CompactStageError(args.kb, plan.stages[0], args.workflow, exc) from exc
            result['summary'] = _workflow_summary('compact', plan, result)
            result['summary']['message'] = (f"Compact {result['summary']['outcome']}: "
                                            f"{args.source_kb or 'unknown source'} to {args.kb}; "
                                            f"stage {result.get('stage', 'unknown')}")
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1 if result.get('status') == 'failed' else 0
        if args.source_kb is not None:
            raise ValueError('--source-kb is only valid for compact')
        if args.action in ('new', 'drop', 'list', 'status'):
            if (args.file or args.from_stage or args.until or args.workflow or args.enable_production_indexing
                    or args.enable_production_bootstrap or args.dry_run):
                raise ValueError('KB lifecycle actions do not accept document workflow or bootstrap options')
            if args.action in ('list', 'status'):
                if args.type is not None or args.confirm is not None or args.namespace is not None:
                    raise ValueError('list/status do not accept --type, --confirm or --namespace')
                if args.action == 'list' and args.kb is not None:
                    raise ValueError('list does not accept --kb; use status --kb ID')
            if args.action == 'new' and args.confirm is not None:
                raise ValueError('new does not accept --confirm')
            if args.action == 'drop' and (args.confirm != args.kb or args.type is not None or args.namespace is not None):
                raise ValueError('drop requires matching --confirm and does not accept --type or --namespace')
            from agentic_rag.kb_lifecycle import create_kb, delete_empty_kb, list_kbs
            if args.offline_test or (args.action == 'new' and pending_workflow_factory is not None):
                from agentic_rag.publication.pending_workflow import PendingPublicationWorkflow
                workflow = pending_workflow_factory(args.storage_root)
                if type(workflow) is not PendingPublicationWorkflow:
                    raise ValueError('Exact isolated Pending workflow required')
                workflow.prep.pending._check_offline_paths()
                registry, store = workflow.pub.registry, workflow.pub.store
                if args.storage_root is not None:
                    expected_registry, expected_store = _isolated_targets(args.storage_root)
                    if registry.path != expected_registry.path or store.root != expected_store.root:
                        raise ValueError('Pending workflow does not match the requested storage root')
            else:
                registry, store = _bootstrap_targets(args.storage_root) if args.storage_root is not None else _bootstrap_targets()
            if args.action == 'new':
                result = create_kb(registry, store, kb_id=args.kb, kb_type=args.type, namespace=args.namespace,
                                   name=args.kb_name,
                                   **({'mode': 'offline-test'} if pending_workflow_factory is not None else {}))
            elif args.action == 'drop':
                result = delete_empty_kb(registry, store, kb_id=args.kb, confirm=args.confirm,
                                         **({'mode': 'offline-test'} if args.offline_test else {}))
                result['kb_name'] = args.drop_display
                result['summary'] = _pending_summary('drop', result)
            else:
                result = list_kbs(registry, store, args.kb if args.action == 'status' else None,
                                  **({'mode': 'offline-test'} if args.offline_test else {}))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.type is not None or args.confirm is not None:
            raise ValueError('--type and --confirm are only valid for new/drop')
        if args.action == 'init':
            if args.file or args.workflow or args.enable_production_indexing:
                raise ValueError('init cannot ingest files or enable indexing')
            from agentic_rag.publication.bootstrap import bootstrap_new_registry
            registry, store = _bootstrap_targets(args.storage_root) if args.storage_root is not None else _bootstrap_targets()
            if args.storage_root is not None:
                _check_isolated_path_length(store, args.kb)
            result = bootstrap_new_registry(kb_id=args.kb, namespace=args.namespace, registry=registry,
                store=store, enabled=args.enable_production_bootstrap, dry_run=args.dry_run)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.namespace or args.enable_production_bootstrap:
            raise ValueError('Bootstrap options are only valid for init')
        if args.action in ('insert', 'update', 'delete', 'batch'):
            from .pending_cli_workflow import plan_batch_file, plan_inputs, execute_batch
            if args.workflow or args.from_stage or args.until:
                raise ValueError('Legacy workflow tokens and staged write flags are not supported')
            if args.enable_production_indexing:
                raise ValueError('Production indexing is not available for the Pending workflow')
            if args.action == 'batch':
                if not args.batch_file or args.file or args.name:
                    raise ValueError('Batch requires --batch-file without --file or --name')
                selection = plan_batch_file(args.batch_file)
            elif args.action == 'delete':
                if pending_workflow_factory is None:
                    raise ValueError('An isolated offline Pending workflow adapter is required')
                if args.dry_run and args.offline_test:
                    # workflow() verifies/installs the offline gate; a preview
                    # must never install missing schema as a side effect.
                    registry, store, _ = _admin_targets(args)
                    from .registry.offline_drop_gate import verify
                    from .kb_lifecycle import _binding
                    with registry.connection() as db:
                        _binding(db, store, mode='offline-test')
                        verify(db)
                workflow = pending_workflow_factory(args.storage_root)
                from .pending_cli_workflow import plan_delete, delete_preview
                snapshot, selection = plan_delete(workflow.pub, args.kb, args.doc_name)
                if args.dry_run:
                    preview = delete_preview(snapshot, selection)
                    preview['summary'] = {'operation': 'delete', 'outcome': 'dry_run', 'achieved_stage': None,
                                          'message': f"Delete preview: {len(selection)} documents selected"}
                    print(json.dumps(preview, ensure_ascii=False, indent=2))
                    return 0
            else:
                selection = directory_selection if directory_selection is not None else plan_inputs(args.action, args.file)
            if args.dry_run:
                preview = {'dry_run': True, 'action': args.action,
                           'items': ([{'action': a, 'input': str(v)} for a, v in selection]
                                     if args.action == 'batch' else [str(item) for item in selection])}
                if intake_report is not None:
                    preview['intake'] = intake_report
                    preview['summary'] = {'operation': args.action, 'outcome': 'dry_run',
                                          'message': f"{args.action.capitalize()} preview: {intake_report['selected']} files selected"}
                print(json.dumps(preview, ensure_ascii=False, indent=2))
                return 0
            if pending_workflow_factory is None:
                raise ValueError('An isolated offline Pending workflow adapter is required; no production writer is configured')
            if args.action != 'delete': workflow = pending_workflow_factory(args.storage_root)
            if args.storage_root is not None:
                registry, store = _isolated_targets(args.storage_root)
                if workflow.pub.registry.path != registry.path or workflow.pub.store.root != store.root:
                    raise ValueError('Pending workflow does not match the requested storage root')
            result = execute_batch(workflow, kb_id=args.kb, action=args.action, selection=selection,
                                   snapshot=snapshot if args.action == 'delete' else None,
                                   source_root=args.source_root if directory_selection is not None else None)
            if args.action == 'delete':
                result.update(documents=selection, count=len(selection))
                result['summary'] = _pending_summary(args.action, result)
                result['summary']['message'] = f"Delete {result['summary']['outcome']}: {len(selection)} documents selected"
            if intake_report is not None:
                result['intake'] = intake_report
                result['summary'] = _pending_summary(args.action, result)
                result['summary']['message'] = f"{args.action.capitalize()} {result['summary']['outcome']}: {intake_report['selected']} files selected"
            elif args.action in ('insert', 'update'):
                result['summary'] = _pending_summary(args.action, result)
                result['summary']['message'] = f"{args.action.capitalize()} {result['summary']['outcome']}"
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result['status'] == 'activated' else 1
        plan = plan_workflow(args.action, args.from_stage or 'intake', args.until or 'publish', args.dry_run)
        factory = (lambda create: _service(create, args.storage_root)) if args.storage_root is not None else _service
        if plan.stages[0] in ('index', 'publish'):
            result = execute_production_resume(plan, kb_id=args.kb, workflow_id=args.workflow, files=args.file,
                service_factory=factory, enabled=args.enable_production_indexing,
                allowed_kb=_legacy_settings.read(_legacy_settings.ALLOWED_KB), url=_legacy_settings.read(_legacy_settings.OPENSEARCH_URL),
                cluster_uuid=_legacy_settings.read(_legacy_settings.CLUSTER_UUID),
                expected_namespace=_legacy_settings.read(_legacy_settings.NAMESPACE) if args.storage_root is not None else None,
                require_namespace=args.storage_root is not None)
        else:
            if args.workflow:
                raise ValueError('--workflow is only valid for index/publish resume')
            if 'index' in plan.stages or 'publish' in plan.stages or plan.stages[-1] == 'parse':
                def announce(token):
                    print(json.dumps({'workflow_id': token, 'stage': 'parsed' if plan.stages[-1] == 'parse' else 'prepared'}), file=sys.stderr, flush=True)
                result = execute_production_first(plan, kb_id=args.kb, files=args.file, service_factory=factory,
                    enabled=args.enable_production_indexing, allowed_kb=_legacy_settings.read(_legacy_settings.ALLOWED_KB),
                    url=_legacy_settings.read(_legacy_settings.OPENSEARCH_URL), cluster_uuid=_legacy_settings.read(_legacy_settings.CLUSTER_UUID),
                    namespace=_legacy_settings.read(_legacy_settings.NAMESPACE), announce=announce)
            else:
                result = execute_workflow(plan, kb_id=args.kb, files=args.file, service_factory=factory)
    except Exception as exc:
        error_parser = _public_parser() if _public_args is not None else parser
        error_parser.exit(2, f'kb_admin: {type(exc).__name__}: {exc}\n')
    result['summary'] = _workflow_summary(args.action, plan, result)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if result.get('status') == 'failed' or any(row.get('status') == 'failed' for row in result.get('documents', []) if isinstance(row, dict)) else 0


def _legacy_main(argv=None, *, pending_workflow_factory=None):
    """Bound synthetic CLI owns the instance lock for the whole invocation."""
    from pathlib import Path
    from .registry import instance_lock
    from .registry.migrations import RegistrySchemaError
    values = list(sys.argv[1:] if argv is None else argv)
    selected = values.count('--bound-instance')
    if selected > 1:
        print('Duplicate --bound-instance', file=sys.stderr)
        return 2
    if selected:
        values.remove('--bound-instance')
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument('--storage-root')
    parser.add_argument('--offline-test', action='store_true')
    options, _ = parser.parse_known_args(values)
    try:
        root = None
        if options.storage_root:
            from .offline_cli import root_path
            root = root_path(options.storage_root)
        bound = root is not None and ((root / instance_lock.LOCK).exists()
                                      or (root / instance_lock.BINDING).exists())
        if bound and not selected:
            raise ValueError('Bound instance requires --bound-instance')
        if selected and (not options.offline_test or root is None or pending_workflow_factory is not None):
            raise ValueError('--bound-instance requires --offline-test and --storage-root')
        if selected and values and values[0] in ('b3-maintenance-begin', 'b3-maintenance-recover'):
            if not bound:
                raise ValueError('Fresh bound instance required')
            control = argparse.ArgumentParser(prog='kb_admin supervised maintenance')
            control.add_argument('action', choices=('b3-maintenance-begin', 'b3-maintenance-recover'))
            control.add_argument('--offline-test', action='store_true', required=True)
            control.add_argument('--storage-root', required=True)
            control.add_argument('--kb', required=True)
            control.add_argument('--confirm', required=True)
            control.add_argument('--instance-id')
            control.add_argument('--epoch', type=int)
            control.add_argument('--acknowledge-dirty', action='store_true')
            args = control.parse_args(values)
            if args.confirm != args.kb:
                raise ValueError('Confirmation must exactly match KB ID')
            recovering = args.action == 'b3-maintenance-recover'
            if recovering and (not args.acknowledge_dirty or not args.instance_id or args.epoch is None):
                raise ValueError('Recovery requires instance ID, epoch and explicit dirty-state acknowledgment')
            if not recovering and (args.acknowledge_dirty or args.instance_id or args.epoch is not None):
                raise ValueError('Begin does not accept recovery options')
            credential = _legacy_settings.read(_legacy_settings.SYNTHETIC_OWNER_TOKEN)
            from .offline_cli import workflow
            from .registry import maintenance_admission
            if recovering:
                with instance_lock.hold(root, recovery=(args.kb, credential, args.instance_id, args.epoch), acknowledge_dirty=True) as result:
                    pass
            else:
                with instance_lock.hold(root):
                    pub = workflow(str(root)).pub
                    result = maintenance_admission.begin_supervised(pub, args.kb, credential)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if selected and 'list-docs' in values and _parser().parse_args(values).action == 'list-docs':
            raise ValueError('list-docs requires the default store')
        if selected and 'init' in values:
            if bound:
                raise ValueError('Bound instance cannot be reinitialized')
            return _main(values, bound_instance=True)
        if selected:
            if not bound:
                raise ValueError('Existing unbound roots cannot be adopted')
            with instance_lock.hold(root):
                return _main(values, bound_instance=True)
        return _main(values, pending_workflow_factory=pending_workflow_factory)
    except (ValueError, OSError, RegistrySchemaError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


def _public_parser():
    parser = argparse.ArgumentParser(description='KB administration', allow_abbrev=False)
    parser.add_argument('action', choices=('new', 'insert', 'update', 'delete', 'rename', 'list',
                                            'list-docs', 'status', 'query', 'compact', 'drop', 'cancel'),
                        help='cancel releases the file names held by an interrupted, unpublished change')
    parser.add_argument('--kb', help='KB ID; required for every action except list')
    parser.add_argument('--kb_name', '--kb-name', help='Display name for new/rename/compact, or exact name for an existing KB')
    parser.add_argument('--source-kb', help='Source KB for compact; --kb is the new target KB')
    parser.add_argument('--source_kb_name', '--source-kb-name', help='Exact source KB display name for compact')
    parser.add_argument('--force', action='store_true', help='Skip interactive Drop confirmation only')
    parser.add_argument('--doc_name', '--doc-name', nargs='+', help='Delete registered document names or case-sensitive glob patterns')
    parser.add_argument('--file', nargs='+', help='Input paths/globs; with --source-root use exact file paths within the root (absolute or relative to the current working directory)')
    parser.add_argument('--source-root', help='Directory for root-bound insert/update inputs (absolute or relative to the current working directory)')
    parser.add_argument('--file_type', '--file-type', nargs='+', help='Directory extension patterns, e.g. *.md')
    recursion = parser.add_mutually_exclusive_group()
    recursion.add_argument('--recursive', dest='recursive', action='store_true', default=None)
    recursion.add_argument('--no-recursive', dest='recursive', action='store_false')
    parser.add_argument('--dry-run', action='store_true', help='Select only; do not write')
    parser.add_argument('--text', help='Query text')
    return parser


def main(argv=None):
    # Reject unsupported syntax before looking at configuration or storage.
    public = _public_parser().parse_args(argv)
    args = _parser().parse_args(['list'])
    vars(args).update(vars(public))
    return _main(_public_args=args)


if __name__ == '__main__':
    raise SystemExit(main())
