"""Test-only adapter for historical isolated CLI contracts."""
from agentic_rag.kb_admin import _legacy_main as main

if __name__ == '__main__':
    raise SystemExit(main())
