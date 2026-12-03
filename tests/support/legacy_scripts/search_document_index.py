"""Read-only configurable fields, with optional B0–B4 experiment presets."""

import argparse
import json
import sys

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.indexing.document_index import IndexingError
from agentic_rag.retrieval.bm25 import search
from agentic_rag.retrieval.multifield import load_context, search_strategy


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--query', required=True)
    parser.add_argument('--top-k', type=int)
    parser.add_argument('--index')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--strategy', choices=['B0', 'B1', 'B2', 'B3', 'B4'])
    parser.add_argument('--retrieval-config')
    parser.add_argument('--show-matched-tags', action='store_true')
    parser.add_argument('--explain', action='store_true')
    parser.add_argument('--tag', action='append', default=[], metavar='DIMENSION:TAG_ID',
                        help='Explicit soft tag condition (B3/B4); repeatable, never a hard filter')
    args = parser.parse_args(argv)
    if not args.query.strip() or (args.top_k is not None and not 1 <= args.top_k <= 100):
        parser.error('query must be nonblank; top-k must be in 1..100')
    explicit = {}
    for value in args.tag:
        if ':' not in value:
            parser.error('--tag requires DIMENSION:TAG_ID')
        dimension, tag_id = value.split(':', 1)
        explicit.setdefault(dimension, []).append(tag_id)
    try:
        settings = load_settings()
        enhanced = bool(args.strategy or args.retrieval_config or args.show_matched_tags or args.explain or args.tag)
        context = None
        if enhanced or (settings.project_root / 'src/agentic_rag/_legacy_data/retrieval.yaml').is_file():
            context = load_context(settings, args.retrieval_config or 'src/agentic_rag/_legacy_data/retrieval.yaml')
            enhanced = enhanced or not context.config.resolve_fields().is_body_baseline
        top_k = args.top_k if args.top_k is not None else context.config.top_k if context else 5
        if enhanced:
            result = search_strategy(settings, args.query, top_k, strategy=args.strategy, context=context,
                                     index=args.index, explicit_tags=explicit, explain=args.explain)
            if args.json:
                print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
            else:
                print(f"{result['total']} matches | {result['index']} | {result['strategy']} | {result['latency_ms']:.3f}ms")
                for hit in result['hits']:
                    print(f"{hit['rank']}. {hit['score']:.6f} | {hit['document_id']} | {hit['title']}")
                    print(f"   {hit['source_type']} | {hit['source_path']}\n   {hit['markdown_path']}")
                    if args.show_matched_tags:
                        print('   tag contributions: ' + json.dumps(hit['matched_tags'], ensure_ascii=False))
                    if args.explain:
                        print('   explain: ' + json.dumps(hit.get('explanation'), ensure_ascii=False))
                if args.show_matched_tags:
                    print('Query tag candidates: ' + json.dumps(result['matched_tags'], ensure_ascii=False))
            return 0
        result = search(settings, args.query, top_k, index=args.index)
        if args.json:
            print(json.dumps(result.model_dump(), ensure_ascii=False, indent=2, allow_nan=False))
        else:
            print(f'{result.total} matches | {result.index} | body BM25')
            for rank, hit in enumerate(result.hits, 1):
                print(f'{rank}. {hit.score:.6f} | {hit.document_id} | {hit.title}')
                print(f'   {hit.source_type} | {hit.source_path}\n   {hit.markdown_path}')
        return 0
    except IndexingError as exc:
        print(f'A3: {exc}', file=sys.stderr)
        return 1
    except Exception:
        print('A3: CONFIGURATION_OR_RESPONSE_ERROR', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
