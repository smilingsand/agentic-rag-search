"""Small stage orchestrator. Unsupported publication never causes partial writes."""
from dataclasses import dataclass
import re

STAGES = ('intake', 'parse', 'index', 'publish')


def prepare_index_candidate(service, *, definition, generation, publication_id, expected_head):
    """Prepare a full-KB M2 candidate; not a backend, READY or publication.

    This dependency-injected internal seam does not enable the CLI index stage.
    """
    from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
    return prepare_full_kb_candidate(service, definition=definition, generation=generation,
                                     publication_id=publication_id, expected_head=expected_head)


def build_and_validate_offline(service, backend, *, definition, generation, publication_id, expected_head):
    """Build and validate only with M2's explicit codex-restricted offline mode."""
    from agentic_rag.publication import PublicationService
    from agentic_rag.indexing.full_kb_candidate import assert_candidate_current
    if type(service) is not PublicationService or service._mode != 'offline-test' or service._backend is not backend:
        raise ValueError('An explicitly bound offline-test PublicationService and backend are required')
    manifest = prepare_index_candidate(service, definition=definition, generation=generation,
                                       publication_id=publication_id, expected_head=expected_head)
    backend.build(manifest)
    assert_candidate_current(service, manifest)
    publication = service.validate(manifest.kb_id, manifest.publication_id)
    return manifest, publication


def publish_offline(service, *, kb_id, publication_id, operation_id, expected_head):
    """Activate an explicit offline candidate with full-KB check in the CAS transaction."""
    from agentic_rag.publication import PublicationService
    from agentic_rag.domain.contracts import ActivationRequest
    if type(service) is not PublicationService or service._mode != 'offline-test':
        raise ValueError('An explicitly bound offline-test PublicationService is required')
    if expected_head.kb_id != kb_id:
        raise ValueError('Expected Head crosses KB')
    request = ActivationRequest(kb_id=kb_id, candidate_publication_id=publication_id,
                                operation_id=operation_id, expected_revision=expected_head.revision,
                                expected_publication_id=expected_head.active_publication_id)
    return service.activate(request, require_full_kb=True)


def resolve_ready_offline_candidate(service, *, kb_id, publication_id):
    """Resolve an explicit offline READY candidate, never select latest implicitly.

    M2's activation operation is the durable receipt only after activation;
    this function does not invent a pre-activation workflow receipt.
    """
    from agentic_rag.publication import PublicationService
    from agentic_rag.indexing.full_kb_candidate import assert_candidate_current
    if type(service) is not PublicationService or service._mode != 'offline-test':
        raise ValueError('An explicitly bound offline-test PublicationService is required')
    if not publication_id:
        raise ValueError('An explicit Publication ID is required')
    manifest, _, _ = service.verify_query_publication(kb_id, publication_id)
    assert_candidate_current(service, manifest)
    head = service.get_head(kb_id)
    if (head.active_publication_id, head.revision) != (manifest.base_publication_id, manifest.base_revision):
        raise ValueError('Candidate Head is stale or already active; use the original operation receipt')
    return manifest, head


def resolve_persisted_offline_candidate(service, *, kb_id, workflow_id,
                                        expected_generation_id=None, expected_manifest_sha256=None):
    """Resolve exactly one persisted M2 candidate by its explicit Publication token.

    The token is the existing M2 publication_id, not a new workflow receipt.
    This preserves only what M2 already persists and grants no READY capability.
    """
    from agentic_rag.publication import PublicationService
    from agentic_rag.indexing.full_kb_candidate import assert_candidate_current
    if type(service) is not PublicationService or service._mode != 'offline-test':
        raise ValueError('An explicitly bound offline-test PublicationService is required')
    if not isinstance(workflow_id, str) or not workflow_id or not kb_id:
        raise ValueError('Explicit KB and candidate token are required')
    manifest = service.get_manifest(kb_id, workflow_id)
    if expected_generation_id is not None and manifest.generation.generation_id != expected_generation_id:
        raise ValueError('Pinned Generation differs from the candidate')
    if expected_manifest_sha256 is not None and manifest.sha256 != expected_manifest_sha256:
        raise ValueError('Pinned Manifest SHA differs from the candidate')
    publication = service.get_publication(kb_id, workflow_id)
    if publication.status == 'ready':
        service.verify_query_publication(kb_id, workflow_id)
    assert_candidate_current(service, manifest)
    head = service.get_head(kb_id)
    if (head.active_publication_id, head.revision) != (manifest.base_publication_id, manifest.base_revision):
        raise ValueError('Candidate Head is stale or already active')
    return {'workflow_id': workflow_id, 'kb_id': kb_id,
            'publication_id': manifest.publication_id, 'generation_id': manifest.generation.generation_id,
            'physical_index_name': manifest.generation.physical_index_name,
            'manifest_sha256': manifest.sha256, 'expected_head': head.model_dump(),
            'status': publication.status, 'environment': 'offline-test'}


def start_offline_workflow(service, *, kb_id, definition):
    """Prepare a full-KB M2 candidate and return its persistent opaque token.

    This uses M2 candidate state, not a separate receipt schema. A crash while
    preparing can leave an unused Generation and must not trigger auto-reuse.
    """
    from uuid import uuid4
    from agentic_rag.domain.contracts import IndexGeneration
    from agentic_rag.publication import PublicationService, physical_index_name
    if type(service) is not PublicationService or service._mode != 'offline-test':
        raise ValueError('An explicitly bound offline-test PublicationService is required')
    if definition.kb_id != kb_id:
        raise ValueError('IndexDefinition crosses KB')
    with service.registry.connection() as db:
        row = db.execute('SELECT COALESCE(MAX(generation_number), 0) AS n FROM index_generations '
                         'WHERE kb_id=? AND index_definition_id=?', (kb_id, definition.index_definition_id)).fetchone()
        number = row['n'] + 1
    token = 'w-' + uuid4().hex
    generation = IndexGeneration(kb_id=kb_id, generation_id='g-' + uuid4().hex,
        index_definition_id=definition.index_definition_id, schema_version=definition.schema_version,
        generation_number=number, physical_index_name=physical_index_name(definition, number))
    head = service.get_head(kb_id)
    manifest = prepare_index_candidate(service, definition=definition, generation=generation,
                                       publication_id=token, expected_head=head)
    return {'workflow_id': token, 'kb_id': kb_id, 'manifest_sha256': manifest.sha256,
            'stage': 'candidate_prepared', 'environment': 'offline-test'}


def resume_offline_index(service, backend, *, kb_id, workflow_id):
    """Build a pinned offline candidate using an injected create-only test backend."""
    from agentic_rag.publication import PublicationService
    from agentic_rag.indexing.full_kb_candidate import assert_candidate_current
    if type(service) is not PublicationService or service._mode != 'offline-test' or service._backend is not backend:
        raise ValueError('An explicitly bound offline-test PublicationService and backend are required')
    pin = resolve_persisted_offline_candidate(service, kb_id=kb_id, workflow_id=workflow_id)
    if pin['status'] == 'ready':
        return {'workflow_id': workflow_id, 'stage': 'ready', 'environment': 'offline-test'}
    manifest = service.get_manifest(kb_id, workflow_id)
    backend.build(manifest)
    assert_candidate_current(service, manifest)
    service.validate(kb_id, workflow_id)
    return {'workflow_id': workflow_id, 'stage': 'ready', 'environment': 'offline-test'}


def resume_offline_publish(service, *, kb_id, workflow_id):
    """Resume an explicit ready candidate or replay its guarded M2 operation."""
    from agentic_rag.publication.manifest import canonical, digest
    from agentic_rag.publication import PublicationService
    if type(service) is not PublicationService or service._mode != 'offline-test':
        raise ValueError('An explicitly bound offline-test PublicationService is required')
    if not isinstance(workflow_id, str) or not workflow_id or not kb_id:
        raise ValueError('Explicit KB and candidate token are required')
    operation_id = 'wf-' + digest(canonical({'kb_id': kb_id, 'workflow_id': workflow_id}))
    if service.get_operation(operation_id) is not None:
        return read_offline_activation_receipt(service, kb_id=kb_id,
                                               publication_id=workflow_id, operation_id=operation_id)
    _manifest, head = resolve_ready_offline_candidate(service, kb_id=kb_id, publication_id=workflow_id)
    return publish_offline(service, kb_id=kb_id, publication_id=workflow_id,
                           operation_id=operation_id, expected_head=head)


def start_receipted_offline_workflow(service, receipts, *, kb_id, definition, action):
    """Persist an offline M2 candidate and a separately scoped test receipt."""
    from agentic_rag.publication.offline_workflow_receipts import OfflineWorkflowReceipts
    if type(receipts) is not OfflineWorkflowReceipts:
        raise ValueError('Explicit offline receipt store required')
    if action not in ('insert', 'update'):
        raise ValueError('Unsupported action')
    candidate = start_offline_workflow(service, kb_id=kb_id, definition=definition)
    token = receipts.create(service, kb_id=kb_id, publication_id=candidate['workflow_id'], action=action)
    return {'workflow_id': token, 'stage': 'prepared', 'environment': 'offline-test'}


def resume_receipted_offline_index(service, backend, receipts, *, kb_id, workflow_id):
    """Resume only the exact receipt's offline candidate; never infer latest."""
    from agentic_rag.publication.offline_workflow_receipts import OfflineWorkflowReceipts
    if type(receipts) is not OfflineWorkflowReceipts:
        raise ValueError('Explicit offline receipt store required')
    from agentic_rag.publication import PublicationService
    if type(service) is not PublicationService or service._mode != 'offline-test' or service._backend is not backend:
        raise ValueError('An explicitly bound offline-test PublicationService and backend are required')
    row = receipts.get(kb_id=kb_id, workflow_id=workflow_id)
    receipts._candidate(service, row)
    if row['stage'] == 'ready':
        resolve_ready_offline_candidate(service, kb_id=kb_id, publication_id=row['publication_id'])
        return row
    if row['stage'] != 'prepared':
        raise ValueError('Workflow is not awaiting index validation')
    resume_offline_index(service, backend, kb_id=kb_id, workflow_id=row['publication_id'])
    return receipts.mark_ready(service, kb_id=kb_id, workflow_id=workflow_id, expected_revision=row['revision'])


def resume_receipted_offline_publish(service, receipts, *, kb_id, workflow_id):
    from agentic_rag.publication.offline_workflow_receipts import OfflineWorkflowReceipts
    if type(receipts) is not OfflineWorkflowReceipts:
        raise ValueError('Explicit offline receipt store required')
    return receipts.publish(service, kb_id=kb_id, workflow_id=workflow_id)


def read_offline_activation_receipt(service, *, kb_id, publication_id, operation_id):
    """Read an explicit, scoped M2 guarded-operation receipt; not a fresh permit."""
    import json
    from agentic_rag.publication import PublicationService
    from agentic_rag.publication.manifest import canonical, digest
    from agentic_rag.registry.publications import PublicationRepositories
    if type(service) is not PublicationService or service._mode != 'offline-test':
        raise ValueError('An explicitly bound offline-test PublicationService is required')
    if not all((kb_id, publication_id, operation_id)):
        raise ValueError('Explicit KB, Publication and operation ID are required')
    with service.registry.connection() as db:
        repo = PublicationRepositories(db)
        service._environment(repo)
        row = repo.operation(operation_id)
        if row is None or row['kb_id'] != kb_id or row['candidate_publication_id'] != publication_id:
            raise ValueError('No matching scoped operation receipt')
        try:
            payload = json.loads(row['request_json'])
        except (TypeError, ValueError) as exc:
            raise ValueError('Invalid operation receipt') from exc
        expected = {'kb_id': kb_id, 'candidate_publication_id': publication_id,
                    'operation_id': operation_id, 'expected_revision': row['expected_revision'],
                    'expected_publication_id': row['expected_publication_id'], 'full_kb_guard': True}
        if payload != expected or canonical(payload).decode() != row['request_json'] or digest(row['request_json'].encode()) != row['request_sha256']:
            raise ValueError('Receipt identity or full-KB guard mismatch')
        return repo.result(row)


@dataclass(frozen=True)
class WorkflowPlan:
    action: str
    stages: tuple[str, ...]
    dry_run: bool


def plan_workflow(action, from_stage='intake', until='publish', dry_run=False):
    if action not in ('insert', 'update', 'delete'):
        raise ValueError('Unknown action')
    if from_stage not in STAGES or until not in STAGES:
        raise ValueError('Unknown workflow stage')
    if action == 'delete':
        if from_stage == 'intake':
            from_stage = 'parse'
        if until == 'intake':
            raise ValueError('Delete starts at parse/prepare, not intake')
    start, end = STAGES.index(from_stage), STAGES.index(until)
    if start > end:
        raise ValueError('--from must not be later than --until')
    return WorkflowPlan(action, STAGES[start:end + 1], bool(dry_run))


def preflight(plan):
    if plan.action == 'delete':
        raise ValueError('Delete requires the candidate preparation workflow')
    if 'index' in plan.stages or 'publish' in plan.stages:
        raise ValueError('index/publish are not supported; use --until intake or --until parse')


def execute_workflow(plan, *, kb_id, files, service_factory):
    """service_factory(create) is injectable; preflight runs before calling it."""
    preflight(plan)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', kb_id):
        raise ValueError('Invalid KB ID')
    if not files:
        raise ValueError('At least one --file is required')
    from agentic_rag.ingestion.c_admin import find_inputs, ingest_one, select_documents, parse_one
    starts_intake = plan.stages[0] == 'intake'
    if starts_intake:
        inputs = find_inputs(files)
        if plan.dry_run:
            return {'plan': list(plan.stages), 'dry_run': True,
                    'files': [str(p) for p in inputs],
                    'note': 'selection only; KB name conflicts and parsing are not checked'}
        service = service_factory(True)
        rows = []
        for path in inputs:
            try:
                intake = ingest_one(service, kb_id=kb_id, path=path, action=plan.action, include_identity=True)
                expected_document_id = intake.pop('_document_id')
                row = {'name': path.name, 'intake': intake, 'status': 'ok'}
                if 'parse' in plan.stages:
                    try:
                        document = select_documents(service, kb_id, [path.name])[0]
                        if document.document_id != expected_document_id:
                            raise ValueError('Document identity changed since intake')
                        row['parse'] = parse_one(service, document=document, expected_version_id=intake['version_id'])
                    except Exception as exc:
                        row.update(status='failed', stage='parse', error=f'{type(exc).__name__}: {exc}',
                                   recovery='Source may be registered; resume from parse')
            except Exception as exc:
                row = {'name': path.name, 'status': 'failed', 'stage': 'intake',
                       'error': f'{type(exc).__name__}: {exc}',
                       'recovery': 'Source may be registered; inspect before retry'}
            rows.append(row)
    else:
        service = service_factory(False)
        documents = select_documents(service, kb_id, files)
        if plan.dry_run:
            return {'plan': list(plan.stages), 'dry_run': True,
                    'documents': [d.source_locator for d in documents],
                    'note': 'recovery selection only; parsing is not run'}
        rows = []
        for document in documents:
            try:
                result = parse_one(service, document=document)
                rows.append({'name': document.source_locator, 'status': 'ok', 'parse': result})
            except Exception as exc:
                rows.append({'name': document.source_locator, 'status': 'failed', 'stage': 'parse',
                             'error': f'{type(exc).__name__}: {exc}'})
    return {'plan': list(plan.stages), 'dry_run': False, 'documents': rows,
            'note': 'M1 registration only; index and publication are not performed'}


def execute_production_resume(plan, *, kb_id, workflow_id, files, service_factory,
                              enabled, allowed_kb, url, cluster_uuid,
                              expected_namespace=None, require_namespace=False):
    """Resume an exact M2 receipt; never discover candidates or read source files."""
    import ipaddress
    from urllib.parse import urlsplit
    from agentic_rag.publication.service import PublicationService
    from agentic_rag.publication.production_workflow import ProductionWorkflow, WorkflowError
    if plan.stages[0] not in ('index', 'publish'):
        raise ValueError('Production resume supports index/publish only')
    if enabled is not True or not allowed_kb or allowed_kb != kb_id:
        raise ValueError('Production opt-in and matching allowed KB are required')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', kb_id):
        raise ValueError('Invalid KB ID')
    if not isinstance(workflow_id, str) or not re.fullmatch(r'wr-[0-9a-f]{32}', workflow_id):
        raise ValueError('An exact workflow token is required')
    if files:
        raise ValueError('Index/publish resume accepts no external files')
    if not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid in ('_na_', '*'):
        raise ValueError('Explicit trusted cluster UUID required')
    try:
        parsed = urlsplit(url)
        local = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
        port = parsed.port
    except (TypeError, ValueError):
        local, port = False, None
    if (not local or parsed.scheme != 'http' or not port or parsed.path not in ('', '/')
            or parsed.query or parsed.fragment or parsed.username is not None):
        raise ValueError('Explicit loopback OpenSearch URL and port required')
    persistence = service_factory(False)
    service = PublicationService(persistence.registry, persistence.store)
    workflow = ProductionWorkflow(service)
    try:
        row = workflow.get(kb_id=kb_id, workflow_id=workflow_id)
    except WorkflowError:
        parsed_row = workflow.get_parsed(kb_id=kb_id, workflow_id=workflow_id)
        if parsed_row['action'] != plan.action:
            raise ValueError('Workflow action mismatch')
        if require_namespace and (not expected_namespace or parsed_row['namespace'] != expected_namespace):
            raise ValueError('Workflow namespace mismatch')
        if plan.dry_run:
            return {'workflow_id': workflow_id, 'stage': 'parsed', 'dry_run': True, 'plan': list(plan.stages)}
        if plan.stages[0] != 'index':
            raise ValueError('Parsed workflow must start with index')
        row = workflow.bind_parsed(kb_id=kb_id, workflow_id=workflow_id, action=plan.action, cluster_uuid=cluster_uuid)
    if row['action'] != plan.action or row['cluster_uuid'] != cluster_uuid:
        raise ValueError('Workflow action or cluster identity mismatch')
    if require_namespace and (not expected_namespace or row['namespace'] != expected_namespace):
        raise ValueError('Workflow namespace mismatch')
    workflow._candidate(row)
    if plan.dry_run:
        return {'workflow_id': workflow_id, 'stage': row['stage'], 'dry_run': True,
                'plan': list(plan.stages), 'note': 'No backend verification or writes performed'}
    if 'index' in plan.stages:
        row = workflow.build_index(kb_id=kb_id, workflow_id=workflow_id, url=url, write_authorized=True)
    if 'publish' in plan.stages:
        result = workflow.publish(kb_id=kb_id, workflow_id=workflow_id, url=url)
        return {'workflow_id': workflow_id, 'stage': 'published', 'result': result.model_dump(mode='json')}
    return {'workflow_id': workflow_id, 'stage': row['stage']}


def execute_production_first(plan, *, kb_id, files, service_factory, enabled, allowed_kb,
                             url, cluster_uuid, namespace, announce):
    """Prepare a full-KB candidate and announce its durable token before writes."""
    import ipaddress
    from urllib.parse import urlsplit
    from uuid import uuid4
    from agentic_rag.domain.contracts import IndexDefinition, IndexGeneration
    from agentic_rag.publication.service import PublicationService, physical_index_name
    from agentic_rag.publication.production_workflow import ProductionWorkflow
    from agentic_rag.indexing.full_kb_candidate import prepare_full_kb_candidate
    if plan.action not in ('insert', 'update', 'delete') or plan.stages[0] not in ('intake', 'parse'):
        raise ValueError('Unsupported first-run action or stage')
    prepare_only = plan.stages[-1] == 'parse'
    if not prepare_only and (not namespace or enabled is not True or allowed_kb != kb_id):
        raise ValueError('Production namespace and, for index/publish, opt-in and allowed KB required')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', kb_id) or not files:
        raise ValueError('Valid KB and input files are required')
    if not prepare_only and (not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid in ('_na_', '*')):
        raise ValueError('Explicit trusted cluster UUID required')
    try:
        parsed = urlsplit(url)
        local = parsed.hostname == 'localhost' or ipaddress.ip_address(parsed.hostname).is_loopback
        valid = local and parsed.scheme == 'http' and parsed.port and parsed.path in ('', '/') and not parsed.query and not parsed.fragment and parsed.username is None
    except (TypeError, ValueError):
        valid = False
    if not valid and not prepare_only:
        raise ValueError('Explicit loopback OpenSearch URL and port required')
    deleting = plan.action == 'delete'
    if prepare_only and plan.dry_run and not deleting:
        return execute_workflow(plan, kb_id=kb_id, files=files, service_factory=service_factory)
    persistence = service_factory(prepare_only and plan.stages[0] == 'intake')
    service = PublicationService(persistence.registry, persistence.store)
    with service.registry.connection() as db:
        env = db.execute('SELECT mode,namespace,store_root FROM publication_environment WHERE singleton=1').fetchone()
        if env is not None and (env['mode'] != 'production' or (namespace and env['namespace'] != namespace) or env['store_root'] != str(service.store.root)):
            raise ValueError('Existing production Registry and matching namespace/AssetStore required')
        if env is None and not prepare_only:
            raise ValueError('Existing production Registry required')
        kb = db.execute('SELECT status FROM knowledge_bases WHERE kb_id=?', (kb_id,)).fetchone()
        if (kb is None and (not prepare_only or plan.stages[0] != 'intake')) or (kb is not None and kb['status'] != 'active'):
            raise ValueError('Target KB must already exist and be active')
    if not plan.dry_run and not prepare_only:
        import httpx
        try:
            with httpx.Client(base_url=url, timeout=10.0, trust_env=False, follow_redirects=False) as client:
                response = client.get('/')
                response.raise_for_status()
                identity = response.json()
            if (not isinstance(identity, dict) or identity.get('cluster_uuid') != cluster_uuid
                    or identity.get('version', {}).get('distribution') != 'opensearch'):
                raise ValueError('OpenSearch cluster identity mismatch')
        except (httpx.HTTPError, ValueError) as exc:
            raise ValueError('OpenSearch preflight failed or cluster identity mismatch') from exc
    delete_document_id = None
    delete_head = None
    if deleting:
        from agentic_rag.ingestion.c_admin import select_delete_document
        if len(files) != 1:
            raise ValueError('Delete requires one exact filename')
        document, delete_head = select_delete_document(persistence, kb_id, files[0])
        delete_document_id = document.document_id
        m1 = {'documents': [{'name': document.source_locator, 'status': 'ok'}]}
    else:
        m1_plan = plan_workflow(plan.action, plan.stages[0], 'parse', plan.dry_run)
        m1 = execute_workflow(m1_plan, kb_id=kb_id, files=files, service_factory=lambda _: persistence)
    if plan.dry_run:
        return {'plan': list(plan.stages), 'dry_run': True, 'intake': m1}
    if any(row.get('status') != 'ok' for row in m1.get('documents', [])):
        return {'plan': list(plan.stages), 'status': 'failed', 'stage': 'intake/parse', 'documents': m1.get('documents', [])}
    if prepare_only:
        with service._transaction() as repo:
            service._bind_environment(repo)
    definition = IndexDefinition(kb_id=kb_id, index_definition_id='bm25-m3a-v1',
        backend='opensearch', strategy='bm25', schema_version='1')
    with service.registry.connection() as db:
        number = db.execute('SELECT COALESCE(MAX(generation_number),0)+1 FROM index_generations WHERE kb_id=? AND index_definition_id=?',
                            (kb_id, definition.index_definition_id)).fetchone()[0]
    generation = IndexGeneration(kb_id=kb_id, generation_id='g-' + uuid4().hex,
        index_definition_id=definition.index_definition_id, schema_version=definition.schema_version,
        generation_number=number, physical_index_name=physical_index_name(definition, number))
    manifest = prepare_full_kb_candidate(service, definition=definition, generation=generation,
        publication_id='p-' + uuid4().hex, expected_head=delete_head or service.get_head(kb_id),
        delete_document_id=delete_document_id)
    workflow = ProductionWorkflow(service)
    token = (workflow.create_parsed(kb_id=kb_id, publication_id=manifest.publication_id, action=plan.action)
             if prepare_only else workflow.create(kb_id=kb_id, publication_id=manifest.publication_id,
                                                  action=plan.action, cluster_uuid=cluster_uuid))
    announce(token)
    if prepare_only:
        return {'workflow_id': token, 'stage': 'parsed', 'documents': m1['documents']}
    try:
        row = workflow.build_index(kb_id=kb_id, workflow_id=token, url=url, write_authorized=True)
        if 'publish' in plan.stages:
            result = workflow.publish(kb_id=kb_id, workflow_id=token, url=url)
            return {'workflow_id': token, 'stage': 'published', 'documents': m1['documents'],
                    'result': result.model_dump(mode='json')}
        return {'workflow_id': token, 'stage': row['stage'], 'documents': m1['documents']}
    except Exception as exc:
        raise RuntimeError(f'Workflow {token} stopped; inspect receipt before retry: {type(exc).__name__}: {exc}') from exc
