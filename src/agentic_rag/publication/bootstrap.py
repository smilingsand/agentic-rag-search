"""Explicit create-only bootstrap for a new local production Registry."""
import re

from agentic_rag.assets import AssetStore
from agentic_rag.domain.contracts import KnowledgeBase
from agentic_rag.publication.service import PublicationService
from agentic_rag.registry import Registry


def bootstrap_new_registry(*, kb_id, namespace, registry, store, enabled=False, dry_run=False):
    """Create one new root and bind its V4 Registry and initial KB atomically.

    This function never opens OpenSearch. An existing root is never reused.
    If initialization fails, the newly created directory is left for inspection.
    """
    if enabled is not True:
        raise ValueError('Explicit bootstrap authorization required')
    if not isinstance(kb_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,95}', kb_id):
        raise ValueError('Invalid KB ID')
    if not isinstance(namespace, str) or not re.fullmatch(r'[0-9a-f]{32}', namespace):
        raise ValueError('Namespace must be 32 lowercase hexadecimal characters')
    if type(registry) is not Registry or type(store) is not AssetStore:
        raise ValueError('Expected platform Registry and AssetStore')
    if registry.path.parent != store.root or registry.path.name != 'registry.sqlite3':
        raise ValueError('Registry and AssetStore must share the new root')
    registry._check_path()
    store._safe(store.root)
    if store.root.exists():
        raise ValueError('Target root already exists; refusing reuse')
    if dry_run:
        return {'kb_id': kb_id, 'namespace': namespace, 'status': 'dry-run'}
    # Exclusive mkdir is the ownership boundary; never remove an existing root.
    store.root.mkdir(exist_ok=False)
    registry._check_path()
    store._safe(store.root)
    registry.initialize()
    service = PublicationService(registry, store)
    with service._transaction() as repo:
        if repo._find('publication_environment', {'singleton': 1}) is not None:
            raise ValueError('Registry already bound')
        repo._insert('publication_environment', {'singleton': 1}, {'singleton': 1,
            'mode': 'production', 'namespace': namespace, 'store_root': str(store.root)})
        repo.create_knowledge_base(KnowledgeBase(kb_id=kb_id, name=kb_id, status='active', config_revision='1'))
        service._environment(repo)
    return {'kb_id': kb_id, 'namespace': namespace, 'status': 'initialized'}
