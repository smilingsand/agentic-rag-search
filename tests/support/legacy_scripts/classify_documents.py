"""Offline by default. Explicit --execute is required to contact a model."""

import argparse
import json
from pathlib import Path
import sys

from agentic_rag.classification.pipeline import PipelineError, run_pipeline
from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.llm.config import load_llm_config
from agentic_rag.llm.errors import LLMError


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument('--document-id')
    selection.add_argument('--all', action='store_true')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--dry-run', action='store_true')
    action.add_argument('--validate-only', action='store_true')
    action.add_argument('--execute', action='store_true')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--confirm-batch', action='store_true')
    parser.add_argument('--overwrite', action='store_true')
    parser.add_argument('--output-dir', type=Path)
    args = parser.parse_args(argv)
    if args.execute and args.all and not args.confirm_batch:
        parser.error('--all --execute requires --confirm-batch')
    if args.limit is not None and (not args.all or args.limit < 1):
        parser.error('--limit requires --all and a positive integer')
    if args.validate_only and args.overwrite:
        parser.error('--overwrite cannot be used with --validate-only')
    try:
        settings = load_settings()
        # A no-config validation command must not initialize a client or require a key.
        config = None
        if args.config is not None or args.execute or (not args.validate_only and (settings.project_root / 'configs/llm.config.toml').is_file()):
            config = load_llm_config(args.config, settings=settings)
        report = run_pipeline(settings, document_id=args.document_id, all_documents=args.all, limit=args.limit,
                              mode='execute' if args.execute else 'validate_only' if args.validate_only else 'dry_run',
                              config=config, output_dir=args.output_dir, overwrite=args.overwrite,
                              confirm_batch=args.confirm_batch)
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if report['failed'] else 0
    except (LLMError, PipelineError) as exc:
        print(f'A2: {exc.code}', file=sys.stderr)
        return 1
    except Exception:
        print('A2: CONFIGURATION_OR_LOCAL_IO_ERROR', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
