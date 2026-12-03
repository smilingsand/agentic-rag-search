"""Validate all inputs by default; --execute enables isolated OpenSearch writes."""

import argparse
import json
import sys

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.indexing.document_index import IndexingError, build_index


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true')
    action.add_argument('--execute', action='store_true')
    parser.add_argument('--index')
    args = parser.parse_args(argv)
    try:
        report = build_index(load_settings(), execute=args.execute, index=args.index)
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if report['failed'] or report.get('consistent') is False else 0
    except IndexingError as exc:
        print(f'A3: {exc}', file=sys.stderr)
        return 1
    except Exception:
        print('A3: CONFIGURATION_OR_LOCAL_IO_ERROR', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
