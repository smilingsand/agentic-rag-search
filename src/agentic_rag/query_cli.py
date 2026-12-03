"""JSON-lines query transport over the shared QueryApplication."""
import json
import sys
from pathlib import Path

from agentic_rag.assets import AssetStore
from agentic_rag.registry import Registry
from agentic_rag.registry.db import PROJECT_ROOT
from agentic_rag.sessions.service import SessionService
from .query import QueryApplication


def read_query_config(config_path, *, expected_kb_id=None):
    # Administrator-owned pins, never accepted in a tool/JSON-line request.
    if isinstance(config_path,dict):
        config=config_path
    else:
        config_path=Path(config_path)
        if not config_path.is_absolute():config_path=PROJECT_ROOT/config_path
        if expected_kb_id is not None:
            from .kb_catalog import trusted_config_path
            config_path=trusted_config_path(config_path)
        config = json.loads(config_path.read_text(encoding='utf-8-sig'))
    if not isinstance(config,dict) or set(config) != {'registry_path','asset_root','publication'}:
        raise ValueError('Invalid query configuration')
    pins = config['publication']
    expected = {'kb_id','publication_id','generation_id','namespace','url','cluster_uuid','index_uuid','manifest_sha256'}
    stable = {'kb_id','namespace','url','cluster_uuid'}
    if not isinstance(pins,dict) or set(pins) not in (expected, stable):
        raise ValueError('Explicit verified pins or stable publication identity required')
    if expected_kb_id is not None and pins['kb_id'] != expected_kb_id:
        raise ValueError('Configured KB differs from selected trusted KB')
    return config



def resolve_active_pins(registry, store, stable):
    """Derive pins only from the ACTIVE head and its sealed production evidence."""
    from agentic_rag.publication.service import PublicationService
    from agentic_rag.publication.index_validation import ProductionIndexEvidence, IndexNotVerified
    from agentic_rag.registry.publications import PublicationRepositories
    service = PublicationService(registry, store)
    with registry.connection() as db:
        db.execute('BEGIN')
        repo = PublicationRepositories(db)
        env = service._environment(repo)
        if env['namespace'] != stable['namespace'] or repo.get_knowledge_base(stable['kb_id']).status != 'active':
            raise IndexNotVerified('Registry identity or KB status mismatch')
        head = repo.get_head(stable['kb_id'])
        if not head.active_publication_id:
            raise IndexNotVerified('KB has no ACTIVE Publication')
        manifest = service._load(repo, stable['kb_id'], head.active_publication_id)
        sealed = repo.evidence(stable['kb_id'], head.active_publication_id)
        if sealed is None or sealed['environment'] != 'production' or sealed['namespace'] != stable['namespace']:
            raise IndexNotVerified('ACTIVE publication has no matching evidence')
        proof = ProductionIndexEvidence.model_validate_json(sealed['evidence_json'])
        if proof.cluster_uuid != stable['cluster_uuid']:
            raise IndexNotVerified('Cluster identity mismatch')
        return dict(stable, publication_id=head.active_publication_id,
                    generation_id=manifest.generation.generation_id,
                    manifest_sha256=manifest.sha256, index_uuid=proof.index_uuid)

def open_application(config_path, *, ttl_seconds, expected_kb_id=None):
    config=read_query_config(config_path,expected_kb_id=expected_kb_id)
    pins=config['publication']
    registry, store = Registry(Path(config['registry_path'])), AssetStore(Path(config['asset_root']))
    if 'publication_id' not in pins:
        pins = resolve_active_pins(registry,store,pins)
        sessions = SessionService.for_verified_publication(registry,store,**pins)
        sessions._publication.verify_query_publication(pins['kb_id'],pins['publication_id'])
    else:
        sessions = SessionService.for_verified_publication(registry,store,**pins)
    return QueryApplication.open(sessions,kb_id=pins['kb_id'],ttl_seconds=ttl_seconds)


def run(config_path=None, *, kb_id=None, kb_name=None, ttl_seconds=3600, input_stream=None, output_stream=None):
    input_stream = sys.stdin if input_stream is None else input_stream
    output_stream = sys.stdout if output_stream is None else output_stream
    def emit(value):
        print(json.dumps(value,ensure_ascii=False),file=output_stream,flush=True)
    app = None
    failed = False
    try:
        if sum(v is not None for v in (config_path, kb_id, kb_name)) != 1:
            raise ValueError('Select one query target')
        if kb_name is not None:
            from .kb_catalog import load_catalog, resolve_kb_name, resolve_kb_config
            catalog = load_catalog()
            kb_id = resolve_kb_name(kb_name, catalog=catalog)
            config_path = resolve_kb_config(kb_id, catalog=catalog)
        elif kb_id is not None:
            from .kb_catalog import resolve_kb_config
            config_path=resolve_kb_config(kb_id)
        app = open_application(config_path,ttl_seconds=ttl_seconds,
                               **({'expected_kb_id':kb_id} if kb_id is not None else {}))
        emit({'ok':True,'session':app.status().model_dump(mode='json')})
        for line in iter(lambda:input_stream.readline(65538),''):
            try:
                # Bounded input; do not echo malformed/private content.
                if len(line) > 65536:
                    raise ValueError('Query input too large')
                payload = json.loads(line)
                result = app.execute(payload)
                emit({'ok':True,'data':result.model_dump(mode='json')})
                if payload.get('action') == 'close':
                    break
            except Exception as exc:
                if app is not None:app.debug.fault('input',exc)
                failed = True
                code = getattr(exc,'code','QUERY_FAILED')
                emit({'ok':False,'error':code})
                if len(line) > 65536:
                    break
    except Exception as exc:
        failed = True
        from .kb_catalog import CatalogError
        emit({'ok':False,'error':exc.code if isinstance(exc,CatalogError) else 'QUERY_SESSION_UNAVAILABLE'})
    finally:
        if app is not None:
            try:
                app.close()
            except Exception:
                failed = True
                emit({'ok':False,'error':'QUERY_SESSION_CLOSE_FAILED'})
    return 1 if failed else 0
