"""Local command-line entry point."""

import argparse

from .config import ConfigurationError, load_settings
from .healthcheck import check_opensearch


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Agentic RAG local commands")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("healthcheck", help="Read-only OpenSearch reachability check")
    query = commands.add_parser('query',help='Pinned single-KB Search/Read/Find JSON lines (writes Session/Lease metadata)')
    query_target=query.add_mutually_exclusive_group()
    query_target.add_argument('--kb',help='Explicit KB from the same trusted catalog as Web')
    query.add_argument('--kb_name','--kb-name',help='Exact unique display name in the trusted catalog')
    query_target.add_argument('--config',help='Explicit administrator/developer query config')
    query.add_argument('--ttl-seconds',type=int,default=3600,help='Lease lifetime in seconds, 1..3600 (default: 3600)')
    ask=commands.add_parser('ask',help='Published-KB Agent answer; remote LLM disabled by default')
    ask_target=ask.add_mutually_exclusive_group()
    ask_target.add_argument('--kb',help='Explicit KB from the same trusted catalog as Web')
    ask.add_argument('--kb_name','--kb-name',help='Exact unique display name in the trusted catalog')
    ask_target.add_argument('--config',help='Explicit administrator/developer query config')
    ask.add_argument('--question',required=True)
    ask.add_argument('--answer-mode',choices=['user','structured'],default='user')
    ask.add_argument('--output',choices=['text','json'],default='text',help='Human text by default; json preserves the machine response envelope')
    args = parser.parse_args(argv)
    if args.command in ('ask', 'query'):
        if args.config is not None and args.kb_name is not None:
            parser.error('--config cannot be combined with --kb_name')
        if args.config is None and args.kb is None and args.kb_name is None:
            parser.error('Select --config, --kb or --kb_name')
        if args.kb is not None:
            args.kb_name = None
    if args.command == 'ask':
        from .research_cli import run
        return run(args.config,args.question,answer_mode=args.answer_mode,output=args.output,
                   **({"kb_id":args.kb} if args.kb is not None else {}),
                   **({"kb_name":args.kb_name} if args.kb_name is not None else {}))
    if args.command == 'query':
        from .query_cli import run
        return run(args.config,ttl_seconds=args.ttl_seconds,
                   **({"kb_id":args.kb} if args.kb is not None else {}),
                   **({"kb_name":args.kb_name} if args.kb_name is not None else {}))
    if args.command == "healthcheck":
        try:
            settings = load_settings()
        except ConfigurationError as exc:
            print(f"Configuration: NOT_CONFIGURED - {exc}")
            return 1
        result = check_opensearch(settings)
        print(f"{result.service}: {result.status} - {result.detail}")
        return 0 if result.status == "OK" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
