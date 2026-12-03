"""Verify the local A1 repository offline. No search, servers or model calls."""
import argparse
import json
import sys

from agentic_rag._legacy_config import load_legacy_settings as load_settings
from agentic_rag.repository import LocalFileDocumentRepository, RepositoryError


def main(argv=None):
    if hasattr(sys.stdout,'reconfigure'):sys.stdout.reconfigure(encoding='utf-8')
    parser=argparse.ArgumentParser(description=__doc__)
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--all',action='store_true')
    group.add_argument('--document-id')
    parser.add_argument('--level',choices=['metadata','content'],default='content')
    parser.add_argument('--json',action='store_true')
    args=parser.parse_args(argv)
    try:
        repository=LocalFileDocumentRepository(load_settings())
        ids=[r.document_reference.document_id for r in repository.list_documents()] if args.all else [args.document_id]
        reports=[repository.verify_document(doc_id,level=args.level) for doc_id in ids]
        counts={name:sum(r.status==name for r in reports) for name in ('verified','metadata_only','incomplete','failed')}
        missing=sum(any(a.status in ('missing','not_registered') and k in ('source','markdown') for k,a in r.assets.items()) for r in reports)
        corrupted=sum(any(a.status=='mismatch' for a in r.assets.values()) for r in reports)
        value=dict(status='ok' if not counts['failed'] and not counts['incomplete'] else 'issues_found',
            registered_documents=repository.registered_count,checked_documents=len(reports),counts=counts,
            missing_documents=missing,corrupted_documents=corrupted,reports=[r.model_dump(mode='json') for r in reports])
        print(json.dumps(value,ensure_ascii=False,indent=2) if args.json else
              f"Registered={value['registered_documents']} Checked={len(reports)} Verified={counts['verified']} "
              f"MetadataOnly={counts['metadata_only']} Incomplete={counts['incomplete']} Failed={counts['failed']} "
              f"Missing={missing} Corrupted={corrupted}")
        return 0 if value['status']=='ok' else 1
    except RepositoryError as exc:
        print(json.dumps(dict(status='error',error=exc.to_dict()),ensure_ascii=False))
        return 1
    except Exception:
        print(json.dumps(dict(status='error',error={'code':'REPOSITORY_CONFIGURATION_ERROR','message':'Repository configuration is invalid.'})))
        return 1


if __name__=='__main__':
    raise SystemExit(main())
