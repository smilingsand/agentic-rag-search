"""Shared administrator-owned KB allowlist for Web and ordinary CLI selection.

Administrator catalogs and published KBs from the verified default Registry
are combined for normal CLI/Web selection, with exact binding checks.
"""
import json
from pathlib import Path

from .config import checked_local_path, runtime_value
from .registry.db import PROJECT_ROOT

DEFAULT_CATALOG=PROJECT_ROOT/'configs/web-query.json'


def _unique_object(pairs):
    result={}
    for key,value in pairs:
        if key in result:raise ValueError('Duplicate catalog field')
        result[key]=value
    return result


class CatalogError(ValueError):
    def __init__(self,code='CATALOG_UNAVAILABLE'):
        self.code=code
        super().__init__(code)  # never include a caller value or disk path


def trusted_config_path(path):
    try:
        if not isinstance(path,(str,Path)) or not str(path).strip():raise ValueError
        return checked_local_path(PROJECT_ROOT,Path(path))
    except (OSError,ValueError):raise CatalogError() from None


def _default_published_catalog():
    """Discover only active HEADs in the marked default store, without writing."""
    from contextlib import closing
    import sqlite3
    from .production_default import _runtime, _marker
    from .kb_storage import _production_root
    from .kb_lifecycle import _id
    try:
        config = _runtime()
        root = _production_root(config['root'])
        if not root.exists():
            return {}
        marker = _marker(root, config['cluster_uuid'])
        registry = trusted_config_path(root / 'registry.sqlite3')
        if not registry.is_file():
            raise ValueError('Missing default Registry')
        with closing(sqlite3.connect(registry.as_uri() + '?mode=ro', uri=True)) as db:
            binding = db.execute('SELECT mode,namespace,store_root FROM publication_environment WHERE singleton=1').fetchone()
            if binding != ('production', marker['namespace'], str(root)):
                raise ValueError('Default Registry binding differs')
            rows = db.execute('''SELECT k.kb_id,k.name FROM knowledge_bases k JOIN kb_heads h ON h.kb_id=k.kb_id
                WHERE k.status='active' AND h.active_publication_id IS NOT NULL ORDER BY k.kb_id''').fetchall()
        result = {}
        for kb, name in rows:
            _id(kb)
            if not isinstance(name, str) or not name.strip():
                raise ValueError('Invalid KB name')
            result[kb] = {'name': name, 'query_config': {'registry_path': str(registry), 'asset_root': str(root),
                'publication': {'kb_id': kb, 'namespace': marker['namespace'], 'url': config['url'],
                                'cluster_uuid': config['cluster_uuid']}}}
        return result
    except sqlite3.OperationalError as exc:
        # Only a writer's short lock is temporary; every other fault is unverified.
        busy = getattr(exc, 'sqlite_errorcode', 0) & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        raise CatalogError('CATALOG_BUSY' if busy else 'CATALOG_UNAVAILABLE') from None
    except (OSError, ValueError, sqlite3.Error):
        raise CatalogError() from None


def _same_default_binding(kb_id, manual, discovered):
    """Require the same store and endpoint; fixed pins must equal current HEAD."""
    from .query_cli import read_query_config, resolve_active_pins
    from .registry import Registry
    from .assets import AssetStore
    import os
    try:
        a = read_query_config(manual['query_config'], expected_kb_id=kb_id)
        b = read_query_config(discovered['query_config'], expected_kb_id=kb_id)
        def canonical_path(value):
            return os.path.normcase(str(trusted_config_path(value).resolve()))
        if any(canonical_path(a[k]) != canonical_path(b[k]) for k in ('registry_path','asset_root')):
            return False
        stable = b['publication']
        if any(a['publication'][k] != stable[k] for k in ('kb_id','namespace','url','cluster_uuid')):
            return False
        if 'publication_id' in a['publication']:
            pins = resolve_active_pins(Registry(Path(b['registry_path'])), AssetStore(Path(b['asset_root'])), stable)
            return a['publication'] == pins
        return True
    except Exception:
        # Unknown or stale pins cannot establish identity with the default KB.
        return False


def load_catalog(path=None):
    """One reader and one default/env choice; malformed catalogs fail as a whole."""
    try:
        explicit_path = path is not None
        override = path or runtime_value('RAG_KB_CATALOG')
        path=trusted_config_path(override or DEFAULT_CATALOG)
        if not override and not path.exists():
            return _default_published_catalog()
        data=json.loads(path.read_text(encoding='utf-8-sig'),object_pairs_hook=_unique_object)
        if not isinstance(data,dict) or set(data)!={'knowledge_bases'} or not isinstance(data['knowledge_bases'],list):
            raise ValueError
        catalog={}
        for row in data['knowledge_bases']:
            if (not isinstance(row,dict) or set(row)!={'kb_id','name','query_config'}
                    or any(not isinstance(row[k],str) or not row[k].strip() for k in ('kb_id','name'))
                    or not isinstance(row['query_config'],(str,dict))
                    or len(row['kb_id'])>256 or any(c.isspace() for c in row['kb_id'])
                    or row['kb_id'] in catalog):raise ValueError
            config=row['query_config']
            if isinstance(config,str): config=str(trusted_config_path(config))
            catalog[row['kb_id']]=dict(name=row['name'],query_config=config)
        if not explicit_path:
            try:
                discovered = _default_published_catalog()
            except CatalogError as exc:
                if override or exc.code == 'CATALOG_BUSY':
                    # An environment-selected catalog must not silently hide an
                    # unverifiable overlap with the configured default store.
                    raise
                # An existing legacy catalog remains usable when default-store
                # configuration is unavailable; do not infer default pins.
                discovered = {}
            folded = {key.casefold(): key for key in catalog}
            if len(folded) != len(catalog):
                raise CatalogError('CATALOG_CONFLICT')
            for kb_id, row in discovered.items():
                prior = folded.get(kb_id.casefold())
                if prior is not None and prior != kb_id:
                    raise CatalogError('CATALOG_CONFLICT')
                if kb_id in catalog:
                    if not _same_default_binding(kb_id, catalog[kb_id], row):
                        raise CatalogError('CATALOG_CONFLICT')
                else:
                    catalog[kb_id] = row
                    folded[kb_id.casefold()] = kb_id
        return catalog
    except CatalogError:raise
    except (OSError,ValueError):raise CatalogError() from None


def resolve_kb_config(kb_id,*,catalog=None):
    """Resolve only a catalog key and preflight the existing query config parser."""
    from .query_cli import read_query_config
    catalog=load_catalog() if catalog is None else catalog
    if not isinstance(kb_id,str) or kb_id not in catalog:raise CatalogError('KB_NOT_AVAILABLE')
    try:
        path=catalog[kb_id]['query_config']
        if isinstance(path,str): path=trusted_config_path(path)
        read_query_config(path,expected_kb_id=kb_id)
        return path
    except (OSError,ValueError,KeyError,TypeError):
        raise CatalogError('KB_CONFIGURATION_UNAVAILABLE') from None


def resolve_kb_name(name, *, catalog=None):
    """Exact display-name lookup in one trusted catalog; never query Registry.

    Preserve case, whitespace and Unicode exactly as configured. Duplicate
    display labels remain legal for Web, but cannot select a CLI target.
    """
    catalog = load_catalog() if catalog is None else catalog
    if not isinstance(name, str) or not name.strip():
        raise CatalogError('KB_NAME_NOT_AVAILABLE')
    matches = [kb for kb, row in catalog.items() if row['name'] == name]
    if not matches:
        raise CatalogError('KB_NAME_NOT_AVAILABLE')
    if len(matches) != 1:
        raise CatalogError('KB_NAME_AMBIGUOUS')
    return matches[0]
