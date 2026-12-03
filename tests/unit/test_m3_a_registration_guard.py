import importlib.util
from pathlib import Path
import sys
import pytest


def load_registration(monkeypatch):
    folder = Path(__file__).resolve().parents[2] / 'codex' / 'm3_a'
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location('m3a_register_test', folder / 'register_staged.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_isolated_root_refuses_unknown_and_different_manifest(tmp_path, monkeypatch):
    module = load_registration(monkeypatch)
    manifest = tmp_path / 'manifest.json'
    manifest.write_bytes(b'first manifest')
    root = tmp_path / 'isolated'
    module.claim_isolated_root(root, manifest)
    module.claim_isolated_root(root, manifest)
    marker = (root / module.OWNER_FILE).read_bytes()
    manifest.write_bytes(b'other manifest')
    with pytest.raises(ValueError, match='another manifest'):
        module.claim_isolated_root(root, manifest)
    assert (root / module.OWNER_FILE).read_bytes() == marker
    unknown = tmp_path / 'unknown'
    unknown.mkdir()
    (unknown / 'existing.txt').write_text('preserve', encoding='utf-8')
    with pytest.raises(ValueError, match='unowned'):
        module.claim_isolated_root(unknown, manifest)
    assert (unknown / 'existing.txt').read_text(encoding='utf-8') == 'preserve'
