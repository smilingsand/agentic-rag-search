"""Offline literal Find within one registered Markdown document."""
import argparse
import json
import sys

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.repository import LocalFileDocumentRepository,RepositoryError
from agentic_rag.tools.find import FindInDocumentTool
from agentic_rag.tools.document_errors import DocumentToolError


def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--document-id',required=True)
    parser.add_argument('--query',required=True)
    parser.add_argument('--case-sensitive',action='store_true')
    parser.add_argument('--max-matches',type=int)
    parser.add_argument('--context-lines',type=int)
    parser.add_argument('--cursor',help='JSON next_cursor from previous output, not a file path')
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args(argv)
    try:
        payload={k:v for k,v in vars(args).items() if k!='json' and v is not None}
        if args.cursor:
            try:payload['cursor']=json.loads(args.cursor)
            except (ValueError,TypeError):raise DocumentToolError('INVALID_FIND_REQUEST') from None
        result=FindInDocumentTool(LocalFileDocumentRepository(load_settings())).execute(payload)
        if args.json:print(result.model_dump_json(indent=2))
        else:
            print(f'{result.document_reference.document_id} | {len(result.matches)} returned matches | has_more={result.has_more}')
            for match in result.matches:
                print(f'{match.start_line}:{match.start_column}–{match.end_column} {match.matched_text}\n{match.context_text}')
            if result.next_cursor:print('Next cursor: '+result.next_cursor.model_dump_json())
        return 0
    except DocumentToolError as exc:
        print(json.dumps(dict(status='error',error=exc.to_dict()),ensure_ascii=False))
        return 1
    except (RepositoryError,ValueError):
        print(json.dumps(dict(status='error',error=DocumentToolError('DOCUMENT_READ_FAILED').to_dict())))
        return 1


if __name__=='__main__':raise SystemExit(main())
