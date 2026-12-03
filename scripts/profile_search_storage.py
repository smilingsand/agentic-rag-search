"""Bounded local asset IO probe: no network, Registry, Session or file writes.

This measures primitives used by publication validation, NOT authorization or a
full Publication/Index verification. Only numeric/type metadata reaches stdout.
"""
import argparse
from collections import deque
import hashlib
import json
import os
from pathlib import Path
from time import perf_counter

from agentic_rag.assets import AssetStore
from agentic_rag.query_timing import collect,stage,count


def probe(config_path,max_files=8,max_bytes=16*1024*1024):
    probe_started=perf_counter()
    config_path=Path(config_path).absolute()
    root=Path(json.loads(config_path.read_text(encoding='utf-8-sig'))['asset_root'])
    root=root if root.is_absolute() else config_path.parent.parent/root
    store=AssetStore(root)
    scan_started=perf_counter()
    queue=deque([store.root]);selected=[];visited=0;skipped=0;entries_seen=0;remaining=max_bytes
    # Bound both traversal and reads; never follow links or alter permissions.
    while queue and len(selected)<max_files and visited<128 and entries_seen<512:
        directory=queue.popleft();visited+=1
        with os.scandir(directory) as entries:
            for entry in entries:
                entries_seen+=1
                if entries_seen>512:break
                info=entry.stat(follow_symlinks=False)
                if entry.is_symlink() or getattr(info,'st_file_attributes',0)&0x400:
                    skipped+=1;continue
                if entry.is_dir(follow_symlinks=False):queue.append(Path(entry.path))
                elif entry.is_file(follow_symlinks=False) and info.st_size<=remaining:
                    selected.append(Path(entry.path));remaining-=info.st_size
                    if len(selected)>=max_files:break
    scan_ms=int((perf_counter()-scan_started)*1000)
    started=perf_counter();errors=[];read=0
    with collect(True) as timing:
        remaining_read=max_bytes
        for path in selected:
            try:
                data=store._read_file(path,limit=remaining_read)
                remaining_read-=len(data)
                count('asset_read_bytes',len(data))
                with stage('asset_hash_ms'):hashlib.sha256(data).digest()
                read+=1
            except Exception as error:errors.append(type(error).__name__)
    return dict(mode='local_asset_primitives_not_publication_authorization',
        files_read=read,selected=len(selected),directories_visited=visited,
        traversal_bounded=bool(queue),links_skipped=skipped,error_types=errors,
        scan_ms=scan_ms,total_elapsed_ms=int((perf_counter()-probe_started)*1000),
        elapsed_ms=int((perf_counter()-started)*1000),metrics=timing.metrics())


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True,type=Path)
    parser.add_argument('--max-files',type=int,default=8)
    parser.add_argument('--max-bytes',type=int,default=16*1024*1024)
    args=parser.parse_args(argv)
    if not 1<=args.max_files<=32 or not 1<=args.max_bytes<=32*1024*1024:
        parser.error('Probe is limited to 1..32 files and at most 32 MiB')
    try:
        # Defense in depth: this command must never connect to any service.
        from unittest.mock import patch
        def deny(*a,**k):raise RuntimeError('NETWORK_FORBIDDEN')
        with patch('socket.create_connection',deny),patch('socket.socket.connect',deny),patch('socket.socket.connect_ex',deny):
            report=probe(args.config,args.max_files,args.max_bytes)
    except Exception as error:
        print(json.dumps(dict(error_type=type(error).__name__)))
        return 1
    print(json.dumps(report,ensure_ascii=True,indent=2))
    return 0 if not report['error_types'] else 1


if __name__=='__main__':raise SystemExit(main())
