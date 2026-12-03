"""Internal storage resolution and path budgets shared by administration services."""

def _isolated_targets(storage_root):
    """Resolve an explicit project-codex root, never an existing protected tree."""
    from pathlib import Path
    from agentic_rag.config import checked_local_path
    from agentic_rag.registry.db import PROJECT_ROOT
    from agentic_rag.registry import Registry
    from agentic_rag.assets import AssetStore
    root = Path(storage_root)
    if '..' in root.parts:
        raise ValueError('Storage root cannot contain parent traversal')
    if not root.is_absolute():
        root = PROJECT_ROOT / root
    codex = PROJECT_ROOT / 'codex'
    checked_local_path(PROJECT_ROOT, root)
    checked_local_path(codex, root)
    if root == codex or any(root.is_relative_to(codex / name) for name in ('m3k', 'm3_a')):
        raise ValueError('Protected storage root')
    return Registry(root / 'registry.sqlite3'), AssetStore(root)


def _production_root(value):
    """Allow only the configured project default or an existing codex test scope."""
    from pathlib import Path
    from agentic_rag.config import checked_local_path
    from agentic_rag.storage_paths import PROJECT_ROOT, DEFAULT_ROOT
    root = Path(value)
    if not root.is_absolute():
        root = PROJECT_ROOT / root
    if root == DEFAULT_ROOT:
        return checked_local_path(PROJECT_ROOT, root)
    from agentic_rag.offline_cli import root_path
    return root_path(str(root))


def _production_targets(value):
    from agentic_rag.registry import Registry
    from agentic_rag.assets import AssetStore
    root = _production_root(value)
    return Registry(root / 'registry.sqlite3'), AssetStore(root)


def _manifest_path_budgets(store, kb_id):
    """Return separate production asset/claim and test backup path lengths."""
    if not isinstance(kb_id, str) or not kb_id or len(kb_id) > 96:
        raise ValueError('Invalid KB ID')
    # _kb validates the identifier; the longest generated current asset ID is
    # manifest- followed by SHA-256, hex encoded by the existing AssetStore.
    kb_directory = store._kb(kb_id)
    asset_id = 'manifest-' + '0' * 64
    claim = store.root / kb_directory / 'derived' / '_claims' / (asset_id.encode('ascii').hex() + '.json')
    derived = store._derived_ref(kb_id, asset_id, 'publication_manifest', '0' * 64)
    payload_length = len(str(store.root / derived.storage_ref))
    return max(len(str(claim)), payload_length), payload_length + len('.original')


def _check_isolated_path_length(store, kb_id):
    """Keep the existing conservative init/adoption limit, including test backup."""
    production, backup = _manifest_path_budgets(store, kb_id)
    longest = max(production, backup)
    if longest >= 260:
        raise ValueError(f'Storage root produces Windows asset path length {longest} >= 260')


def _bootstrap_targets(storage_root=None):
    from agentic_rag.assets import AssetStore
    from agentic_rag.registry import Registry
    return _isolated_targets(storage_root) if storage_root is not None else (Registry(), AssetStore())


