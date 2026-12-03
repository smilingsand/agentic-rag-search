"""Narrow asset roots, pinned physical boundaries and portable Windows checks."""
from pathlib import Path, PurePosixPath, PureWindowsPath
import re

from .errors import RepositoryError


def relative_asset(raw):
    if (not isinstance(raw,str) or not raw or '\\' in raw or PureWindowsPath(raw).drive
            or PurePosixPath(raw).is_absolute() or any(ord(c)<32 for c in raw)
            or any(c in raw for c in ':<>"|?*') or raw!=PurePosixPath(raw).as_posix()):
        raise ValueError('Noncanonical relative asset')
    parts=PurePosixPath(raw).parts
    if any(p in ('.','..') or p.endswith((' ','.')) or re.fullmatch(r'(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?',p,re.I) for p in parts):
        raise ValueError('Unsafe Windows component')
    return PurePosixPath(raw)


class AssetPaths:
    def __init__(self, settings):
        self.project_root=settings.project_root
        self.roots={
            'source':settings.source_web_dir/'Tangerine',
            'markdown':settings.output_dir/'docling/tangerine',
            'docling_json':settings.output_dir/'docling/tangerine',
            'classification':settings.output_dir/'classification/tangerine'}
        # Trust only configured data-root junctions, not an arbitrary nested
        # junction discovered under Tangerine or Docling during startup.
        source_base=settings.source_web_dir.resolve()
        output_base=settings.output_dir.resolve()
        self.physical={'source':source_base/'Tangerine',
            'markdown':output_base/'docling/tangerine','docling_json':output_base/'docling/tangerine',
            'classification':output_base/'classification/tangerine'}
        self.prefixes={}
        for kind,path in self.roots.items():
            try:
                self.prefixes[kind]=PurePosixPath(path.relative_to(self.project_root).as_posix())
            except ValueError:
                # Explicit external configured roots are allowed only through
                # the registered project entry whose target matches that root.
                self.prefixes[kind]=PurePosixPath('source-web/Tangerine' if kind=='source' else
                    'output/classification/tangerine' if kind=='classification' else 'output/docling/tangerine')

    def resolve(self, raw, kind, document_id):
        try:
            registered=relative_asset(raw)
            tail=registered.relative_to(self.prefixes[kind])
            suffix={'source':{'.html','.pdf'},'markdown':{'.md'},'docling_json':{'.json'},'classification':{'.json'}}[kind]
            if registered.suffix.lower() not in suffix:
                raise ValueError
            if kind=='classification':
                if tail.as_posix()!=document_id+'.json':raise ValueError
            elif len(tail.parts)!=2 or tail.parts[0] not in {'pages','documents'}:
                raise ValueError
            path=(self.project_root/registered.as_posix()).resolve()
            if not path.is_relative_to(self.physical[kind]) or path.suffix.lower() not in suffix:
                raise ValueError
            return path
        except (OSError,ValueError,RuntimeError):
            raise RepositoryError('DOCUMENT_PATH_INVALID',document_id=document_id,asset=kind) from None
