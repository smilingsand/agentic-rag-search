"""Offline single-hop navigation over existing A1 Document Links."""
import argparse
import json
import sys
from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.repository import LocalFileDocumentRepository,RepositoryError
from agentic_rag.repository.link_registry import LocalJsonDocumentLinkRepository
from agentic_rag.tools.follow_links import FollowDocumentLinksTool
from agentic_rag.tools.link_errors import FollowLinksError


def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--document-id',required=True)
    parser.add_argument('--scope',choices=['resolved','unresolved','all'],default='resolved')
    parser.add_argument('--max-links',type=int)
    parser.add_argument('--cursor',help='JSON next_cursor, never a file path')
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args(argv)
    try:
        payload=dict(document_id=args.document_id,link_scope=args.scope)
        if args.max_links is not None:payload['max_links']=args.max_links
        if args.cursor is not None:
            try:payload['cursor']=json.loads(args.cursor)
            except (ValueError,TypeError):raise FollowLinksError('INVALID_FOLLOW_LINKS_REQUEST') from None
        settings=load_settings()
        tool=FollowDocumentLinksTool(LocalFileDocumentRepository(settings),LocalJsonDocumentLinkRepository(settings))
        result=tool.execute(payload)
        if args.json:print(result.model_dump_json(indent=2))
        else:
            print(f'{args.document_id} | {len(result.links)}/{result.total_navigation_targets} targets | has_more={result.has_more}')
            for link in result.links:
                print(f'{link.target_document_id or "unresolved"} | {link.resolution_status} | {link.occurrence_count} occurrences | {link.raw_url}')
            if result.next_cursor:print('Next cursor: '+result.next_cursor.model_dump_json())
        return 0
    except FollowLinksError as exc:
        print(json.dumps(dict(status='error',error=exc.to_dict()),ensure_ascii=False))
        return 1
    except (RepositoryError,ValueError):
        print(json.dumps(dict(status='error',error=FollowLinksError('DOCUMENT_LOOKUP_FAILED').to_dict())))
        return 1


if __name__=='__main__':raise SystemExit(main())
