"""ACTIVE-only C snapshot intake into a new KB; no Prune or catalog switching.

Production stages use the existing Insert token, verifier and CAS paths.
"""
import json
import os
import ipaddress
import re
from urllib.parse import urlsplit
from pathlib import Path
from uuid import uuid4

from agentic_rag.kb_lifecycle import _id, _binding, create_kb
from agentic_rag.kb_storage import _manifest_path_budgets
from agentic_rag.kb_workflow import execute_production_first, execute_production_resume, plan_workflow, WorkflowPlan
from agentic_rag.publication import PublicationService
from agentic_rag.publication.index_validation import ProductionIndexEvidence
from agentic_rag.publication.manifest import canonical, digest
from agentic_rag.registry.repositories import CoreRepositories, _source_locator_key


from agentic_rag.compact_validation import _filename, _new_target, _require_c_manifest


def _snapshot(persistence, source, target):
    _id(source)
    _id(target)
    if source.casefold() == target.casefold():
        raise ValueError('Compact source and target must be different KB IDs')
    registry, store = persistence.registry, persistence.store
    if registry.path.parent != store.root:
        raise ValueError('Compact requires the bound Registry and AssetStore in the same root')
    if _manifest_path_budgets(store, target)[0] >= 260:
        raise ValueError('Compact target Manifest path exceeds the Windows path budget')
    service = PublicationService(registry, store)
    with registry.connection() as db:
        db.execute('BEGIN')
        binding = dict(_binding(db, store))
        if CoreRepositories(db).get_knowledge_base(source).status != 'active':
            raise ValueError('Compact source KB must be active')
        _new_target(db, store, target)
        if db.execute('SELECT 1 FROM document_relations WHERE kb_id=? LIMIT 1', (source,)).fetchone():
            raise ValueError('Compact does not migrate linked/B document relations')
    head = service.get_head(source)
    if head.active_publication_id is None:
        raise ValueError('Compact source has no ACTIVE Publication')
    manifest = service.get_manifest(source, head.active_publication_id)
    _require_c_manifest(manifest)
    with registry.connection() as db:
        row = db.execute('SELECT evidence_json FROM publication_validations WHERE kb_id=? AND publication_id=?',
                         (source, manifest.publication_id)).fetchone()
    if row is None:
        raise ValueError('Compact source ACTIVE has no formal validation evidence')
    proof = ProductionIndexEvidence.model_validate_json(row[0])
    if (proof.kb_id, proof.publication_id, proof.generation_id, proof.manifest_sha256, proof.namespace) != (
            source, manifest.publication_id, manifest.generation.generation_id, manifest.sha256, binding['namespace']):
        raise ValueError('Compact source validation identity differs from ACTIVE Manifest')
    generation_hash = digest(canonical(dict(definition=manifest.definition.model_dump(),
                                            generation=manifest.generation.model_dump())))
    if (proof.physical_index_name != manifest.generation.physical_index_name
            or proof.generation_sha256 != generation_hash or proof.unit_set_sha256 != manifest.unit_set_sha256
            or proof.document_count != len(manifest.units_view().units)):
        raise ValueError('Compact source validation graph differs from ACTIVE Manifest')
    if not 1 <= len(manifest.entries) <= 9999:
        raise ValueError('Compact requires 1..9999 selected documents')
    documents, names, ids = [], set(), set()
    for e in manifest.entries:
        name = _filename(e.document)
        key = _source_locator_key(name)
        if key in names or e.document.document_id in ids:
            raise ValueError('Compact ACTIVE filenames or document identities are ambiguous')
        if len(e.units) != 1 or e.units[0].kind != 'whole_document' or e.units[0].locator != 'whole':
            raise ValueError('Compact supports whole-document C selections only')
        names.add(key)
        ids.add(e.document.document_id)
        export = store.root / store._kb(target) / 'work' / 'c000000' / name
        if len(str(export).encode('utf-16-le')) // 2 >= 260 or len(name.encode('utf-16-le')) // 2 > 255:
            raise ValueError('Compact exported filename exceeds the Windows path budget')
        documents.append(dict(name=name, source_document_id=e.document.document_id,
            source_version_id=e.version.ref.version_id, source_sha256=e.version.source_sha256))
    if service.get_head(source) != head:
        raise ValueError('Compact source HEAD changed during snapshot verification; start again')
    plan = dict(source_kb=source, target_kb=target, source_publication_id=manifest.publication_id,
        source_head_revision=head.revision, source_manifest_sha256=manifest.sha256,
        namespace=binding['namespace'], input_document_count=len(documents), selection=documents,
        snapshot_policy='Freeze this verified ACTIVE selection; never follow later source changes',
        resume_action='compact', catalog_changed=False, source_modified=False)
    return service, manifest, head, plan


def compact(persistence, *, source_kb, target_kb, dry_run=False, announce, before_create=None):
    """Prepare a fresh C KB from exact ACTIVE Source refs, with fresh identities.

    Failure may leave a new partial target/work directory; it never cleans or
    overwrites either KB. A returned insert token resumes without external input.
    Source indices are not contacted: stored formal evidence and all Manifest
    assets are verified locally, not a fresh search-cluster availability audit.
    """
    service, manifest, head, plan = _snapshot(persistence, source_kb, target_kb)
    if dry_run:
        return dict(dry_run=True, compact=plan, plan=['parse'])
    if before_create is not None:
        before_create(plan)
    if service.get_head(source_kb) != head:
        raise ValueError('Compact source HEAD changed before target creation; start again')
    registry, store = persistence.registry, persistence.store
    created = create_kb(registry, store, kb_id=target_kb, kb_type='C',
                        namespace=plan['namespace'], require_new=True)
    if created['publication_path_error']:
        raise ValueError(created['publication_path_error'])
    work = store.root / store._kb(target_kb) / 'work' / ('c' + uuid4().hex[:6])
    store._directory(work)
    files = []
    for e, selected in zip(manifest.entries, plan['selection']):
        data = store.read_asset(source_kb, e.version.source_asset)
        path = store._safe(work / selected['name'])
        with path.open('xb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        files.append(str(path))
    with store._safe(work / 'snapshot.json').open('x', encoding='utf-8') as stream:
        json.dump(plan, stream, ensure_ascii=False, indent=2)
    prepared = []
    result = execute_production_first(plan_workflow('insert', until='parse'), kb_id=target_kb,
        files=files, service_factory=lambda _: persistence, enabled=False, allowed_kb=None,
        url=None, cluster_uuid=None, namespace=plan['namespace'], announce=prepared.append)
    result['compact'] = plan
    if result.get('status') == 'failed':
        return result
    # Do not announce a usable token unless the prepared target is exactly the
    # frozen source selection, with new identities and independent version roots.
    from agentic_rag.publication.production_workflow import ProductionWorkflow
    try:
        row = ProductionWorkflow(service).get_parsed(kb_id=target_kb, workflow_id=result['workflow_id'])
        target = service.get_manifest(target_kb, row['publication_id'])
        expected = {d['name']: d['source_sha256'] for d in plan['selection']}
        actual = {e.document.source_locator: e.version.source_sha256 for e in target.entries}
        if (actual != expected or len(target.entries) != len(expected)
                or any(e.document.document_id in {d['source_document_id'] for d in plan['selection']}
                       or e.version.previous_version_id is not None for e in target.entries)):
            raise ValueError('Compact target differs from frozen ACTIVE selection; do not publish it')
        from .compact_receipts import register
        register(service, result['workflow_id'], target, plan)
    except Exception as exc:
        raise CompactStageError(target_kb, 'parse', prepared[-1] if prepared else None, exc) from exc
    announce(result['workflow_id'])
    return result


class CompactStageError(ValueError):
    def __init__(self, kb_id, stage, token, error):
        self.kb_id, self.stage, self.workflow_id = kb_id, stage, token
        recovery = (f' Inspect receipt first (building/uncertain must not retry); continuation: compact --kb {kb_id} --from {stage} --workflow {token}'
                    if token and stage in ('index', 'publish') else ' Inspect the target; do not rerun initial compact over it')
        super().__init__(f'Compact target={kb_id} stage={stage} workflow_id={token or "unavailable"}: {error}.{recovery}')


def compact_plan(from_stage=None, until='publish', dry_run=False):
    if from_stage not in (None, 'index', 'publish'):
        raise ValueError('Compact has no intake-only recovery; omit --from for fresh prepare, or use --from index/publish with a token')
    start = from_stage or 'parse'
    stages = ('parse', 'index', 'publish')
    if until not in stages or stages.index(start) > stages.index(until):
        raise ValueError('Invalid Compact stage range; until must be parse/index/publish and not precede from')
    return WorkflowPlan('compact', stages[stages.index(start):stages.index(until)+1], dry_run)


def _access(kb_id, *, enabled, allowed_kb, namespace, url, cluster_uuid):
    """Pure authorization checks before target creation or backend requests."""
    if enabled is not True or allowed_kb != kb_id:
        raise ValueError('Compact Index/Publish requires --enable-production-indexing and ARP_INDEX_ALLOWED_KB equal to target')
    if not isinstance(namespace, str) or not re.fullmatch(r'[0-9a-f]{32}', namespace):
        raise ValueError('Compact Index/Publish requires the trusted ARP_INDEX_NAMESPACE')
    if not isinstance(cluster_uuid, str) or not cluster_uuid or cluster_uuid in ('_na_', '*'):
        raise ValueError('Explicit trusted cluster UUID required')
    try:
        p = urlsplit(url)
        local = p.hostname == 'localhost' or ipaddress.ip_address(p.hostname).is_loopback
        valid = local and p.scheme == 'http' and p.port and p.path in ('', '/') and not p.query and not p.fragment and p.username is None
    except (TypeError, ValueError):
        valid = False
    if not valid:
        raise ValueError('Explicit loopback OpenSearch URL and port required')


def execute_compact(persistence, *, plan, source_kb, target_kb, workflow_id=None,
                    enabled=False, allowed_kb=None, namespace=None, url=None, cluster_uuid=None, announce):
    """Thin initial/continued Compact orchestration; never infer authorization."""
    if not plan.dry_run and any(s in plan.stages for s in ('index', 'publish')):
        _access(target_kb, enabled=enabled, allowed_kb=allowed_kb, namespace=namespace, url=url, cluster_uuid=cluster_uuid)
    if plan.stages[0] == 'parse':
        if workflow_id or not source_kb:
            raise ValueError('Initial Compact requires --source-kb and no --workflow')
        def preflight(snapshot):
            if namespace != snapshot['namespace']:
                raise ValueError('Compact namespace differs from the bound Registry')
            import httpx
            with httpx.Client(base_url=url, timeout=10, trust_env=False, follow_redirects=False) as client:
                response = client.get('/')
                response.raise_for_status()
                data = response.json()
            if not isinstance(data, dict) or data.get('cluster_uuid') != cluster_uuid or data.get('version', {}).get('distribution') != 'opensearch':
                raise ValueError('OpenSearch preflight cluster identity mismatch')
        try:
            result = compact(persistence, source_kb=source_kb, target_kb=target_kb,
                dry_run=plan.dry_run, announce=announce,
                before_create=preflight if 'index' in plan.stages and not plan.dry_run else None)
        except CompactStageError:
            raise
        except Exception as exc:
            raise CompactStageError(target_kb, 'parse', None, exc) from exc
        result['plan'] = list(plan.stages)
        if plan.dry_run or result.get('status') == 'failed' or plan.stages[-1] == 'parse':
            return result
        workflow_id = result['workflow_id']
    else:
        if not isinstance(workflow_id, str) or not re.fullmatch(r'wr-[0-9a-f]{32}', workflow_id):
            raise ValueError('Compact resume requires an exact --workflow token')
        result = {}
    from .compact_receipts import resolve
    try:
        row, snapshot = resolve(persistence, kb_id=target_kb, token=workflow_id, source_kb=source_kb)
    except Exception as exc:
        raise CompactStageError(target_kb, 'index' if 'index' in plan.stages else 'publish', workflow_id, exc) from exc
    if plan.dry_run:
        from .publication.production_workflow import ProductionWorkflow, WorkflowError
        workflow = ProductionWorkflow(PublicationService(persistence.registry, persistence.store))
        try:
            stage = workflow.get(kb_id=target_kb, workflow_id=workflow_id)['stage']
        except WorkflowError:
            stage = 'parsed'
        return dict(workflow_id=workflow_id, stage=stage, dry_run=True, compact=snapshot, plan=list(plan.stages))
    if namespace != row['namespace']:
        raise CompactStageError(target_kb, 'index' if 'index' in plan.stages else 'publish', workflow_id,
                                ValueError('Compact namespace differs from its frozen receipt'))
    for stage in ('index', 'publish'):
        if stage not in plan.stages:
            continue
        try:
            update = execute_production_resume(plan_workflow('insert', stage, stage), kb_id=target_kb,
                workflow_id=workflow_id, files=None, service_factory=lambda _: persistence,
                enabled=enabled, allowed_kb=allowed_kb, url=url, cluster_uuid=cluster_uuid,
                expected_namespace=namespace, require_namespace=True)
        except Exception as exc:
            raise CompactStageError(target_kb, stage, workflow_id, exc) from exc
        result.update(update)
    result.update(compact=snapshot, plan=list(plan.stages))
    return result
