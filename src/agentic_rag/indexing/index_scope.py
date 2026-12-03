"""Initialize and verify the local Registry binding for OpenSearch."""
import json
from uuid import uuid4


class IsolatedIndexError(ValueError):
    pass


def initialize_scope(root, *, cluster_uuid, _allow_default=False, _allow_empty_existing=False):
    """Create an empty isolated Registry scope, without contacting a service."""
    from agentic_rag.kb_storage import _isolated_targets
    if not isinstance(cluster_uuid, str) or not cluster_uuid.strip() or cluster_uuid in ('_na_', '*'):
        raise IsolatedIndexError('An explicit cluster UUID is required')
    if _allow_default:
        from agentic_rag.kb_storage import _production_root, _production_targets
        root = _production_root(root)
    else:
        from agentic_rag.offline_cli import root_path
        root = root_path(root)
    if not root.parent.is_dir():
        raise IsolatedIndexError('A new root with an existing parent is required')
    if root.exists():
        if not _allow_empty_existing or not root.is_dir() or any(root.iterdir()):
            raise IsolatedIndexError('A new root with an existing parent is required')
    else:
        root.mkdir()
    registry, store = (_production_targets(str(root)) if _allow_default else _isolated_targets(str(root)))
    with registry.path.open('xb'):
        pass
    registry.initialize()
    namespace = uuid4().hex
    with registry.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO publication_environment VALUES(1,?,?,?)',
                   ('production', namespace, str(store.root)))
        db.commit()
    marker = {'revision': 1, 'namespace': namespace, 'cluster_uuid': cluster_uuid, 'root': str(root)}
    with (root / '.r2a8-isolated').open('x', encoding='utf-8') as stream:
        json.dump(marker, stream, sort_keys=True)
    return marker


def _scope(root, namespace, cluster_uuid, *, _allow_default=False):
    from agentic_rag.kb_storage import _isolated_targets
    from agentic_rag.config import checked_local_path
    if _allow_default:
        from agentic_rag.kb_storage import _production_root, _production_targets
        root = _production_root(root)
    else:
        from agentic_rag.offline_cli import root_path
        root = root_path(root)
    marker_path = checked_local_path(root, root / '.r2a8-isolated')
    if not marker_path.is_file() or marker_path.stat().st_nlink != 1 or marker_path.stat().st_size > 4096:
        raise IsolatedIndexError('Initialized isolated marker required')
    try:
        marker = json.loads(marker_path.read_text(encoding='utf-8'))
    except (ValueError, OSError) as exc:
        raise IsolatedIndexError('Invalid isolated marker') from exc
    if marker != {'revision': 1, 'namespace': namespace, 'cluster_uuid': cluster_uuid, 'root': str(root)}:
        raise IsolatedIndexError('Isolated scope identity differs')
    registry, store = (_production_targets(str(root)) if _allow_default else _isolated_targets(str(root)))
    if not registry.path.is_file():
        raise IsolatedIndexError('Initialized isolated Registry required')
    with registry.connection() as db:
        binding = db.execute('SELECT mode,namespace,store_root FROM publication_environment WHERE singleton=1').fetchone()
        if (binding is None or tuple(binding) != ('production', namespace, str(store.root))
                or db.execute('SELECT 1 FROM knowledge_bases LIMIT 1').fetchone()
                or db.execute('SELECT 1 FROM index_generations LIMIT 1').fetchone()):
            raise IsolatedIndexError('Scope must be an empty, exclusively bound Registry')
    return root
