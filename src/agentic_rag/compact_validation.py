"""Validation shared by current and historical Compact implementations."""
import unicodedata
from pathlib import Path, PurePosixPath


def _require_c_manifest(manifest):
    """Refuse relation-bearing manifests until Compact can rebuild them."""
    if manifest.format != 'arp-publication-v1':
        raise ValueError('Compact does not support Manifest v2 relationships or root provenance')


def _filename(document):
    name = document.source_locator
    if (document.source_base is not None or PurePosixPath(name).name != name
            or not name or name[-1] in '. '
            or any(ord(c) < 32 or c in '/\\:<>"|*?[]%' for c in name)
            or Path(name).suffix.lower() not in ('.md', '.docx', '.pdf')):
        raise ValueError('Compact supports safe flat C filenames: .md, .docx, .pdf only')
    reserved = {'CON', 'PRN', 'AUX', 'NUL'} | {f'{p}{n}' for p in ('COM', 'LPT') for n in range(1, 10)}
    if unicodedata.normalize('NFKC', name.split('.')[0].rstrip(' ')).upper() in reserved:
        raise ValueError('Compact cannot export a Windows reserved filename')
    return name


def _new_target(db, store, target):
    if any(row[0].casefold() == target.casefold() for row in db.execute('SELECT kb_id FROM knowledge_bases')):
        raise ValueError('Compact target must be a new KB; case-insensitive ID collisions are rejected')
    if store._safe(store.root / store._kb(target)).exists():
        raise ValueError('Compact target asset directory already exists')


