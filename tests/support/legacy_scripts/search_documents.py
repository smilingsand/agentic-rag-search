"""Search candidate references through A4.2; never read document bodies."""
import argparse
import json
import sys

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.repository import LocalFileDocumentRepository,RepositoryError
from agentic_rag.retrieval.opensearch_provider import OpenSearchBM25Provider
from agentic_rag.tools.search import SearchDocumentsTool
from agentic_rag.tools.errors import SearchToolError


def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--query',required=True)
    parser.add_argument('--top-k',type=int)
    parser.add_argument('--strategy',help='Optional known historical B0–B4 preset')
    parser.add_argument('--json',action='store_true')
    parser.add_argument('--summary',action='store_true',help='Optional A2 summary preview, never evidence')
    args=parser.parse_args(argv)
    try:
        settings=load_settings()
        tool=SearchDocumentsTool(OpenSearchBM25Provider(settings),LocalFileDocumentRepository(settings),include_summary=args.summary)
        response=tool.search(args.query,args.top_k,strategy=args.strategy)
        if args.json:print(response.model_dump_json(indent=2))
        else:
            print(f'Query: {response.query}\n{response.total} matches | {response.retrieval_method} | {response.effective_mode} | Top-{response.top_k}')
            for h in response.results:
                print(f'{h.rank}. {h.document_id} | {h.document_reference.title} | score={h.score!r}')
                print('   '+h.document_reference.source_path)
                if h.classification_preview:print('   A2 '+h.classification_preview.review_status+': '+h.classification_preview.summary)
        return 0
    except SearchToolError as exc:
        print(json.dumps(dict(status='error',error=exc.to_dict()),ensure_ascii=False))
        return 1
    except RepositoryError:
        print(json.dumps(dict(status='error',error=SearchToolError('DOCUMENT_LOOKUP_FAILED').to_dict())))
        return 1
    except Exception:
        print(json.dumps(dict(status='error',error=SearchToolError('SEARCH_CONFIGURATION_INVALID').to_dict())))
        return 1


if __name__=='__main__':raise SystemExit(main())
