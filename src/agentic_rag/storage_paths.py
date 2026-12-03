"""Trusted platform storage roots; legacy roots are explicit only."""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ROOT = PROJECT_ROOT / 'kb'
LEGACY_ROOT = PROJECT_ROOT / 'knowledge_bases'
