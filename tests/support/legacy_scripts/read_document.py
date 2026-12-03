"""Offline bounded Markdown Read through the A4.1 Repository."""
import argparse
import json
import sys

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.repository import LocalFileDocumentRepository,RepositoryError
from agentic_rag.tools.read import ReadDocumentTool
from agentic_rag.tools.document_errors import DocumentToolError


def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--document-id',required=True)
    parser.add_argument('--mode',choices=['overview','lines','full','section'],default='lines')
    for name in ('start-line','stop-line','max-lines','heading-offset','max-headings'):
        parser.add_argument('--'+name,type=int)
    parser.add_argument('--section-id')
    parser.add_argument('--expected-sha256')
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args(argv)
    payload={k:v for k,v in vars(args).items() if k!='json' and v is not None}
    try:
        result=ReadDocumentTool(LocalFileDocumentRepository(load_settings())).execute(payload)
        if args.json:print(result.model_dump_json(indent=2))
        else:
            print(f'{result.document_reference.document_id} | {result.mode} | {result.total_lines} lines | {result.artifact_sha256}')
            if result.mode=='overview':
                for h in result.headings:print(f'{h.start_line}–{h.end_line} H{h.level}: {h.title}\n  {h.section_id}')
            else:print(result.text,end='')
            if result.continuation:print('\nContinue: '+result.continuation.model_dump_json(exclude_none=True))
        return 0
    except DocumentToolError as exc:
        print(json.dumps(dict(status='error',error=exc.to_dict()),ensure_ascii=False))
        return 1
    except (RepositoryError,ValueError):
        print(json.dumps(dict(status='error',error=DocumentToolError('DOCUMENT_READ_FAILED').to_dict())))
        return 1


if __name__=='__main__':raise SystemExit(main())
