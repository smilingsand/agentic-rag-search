"""Path guards stay strict while touching each path component only once."""
import os

import pytest

from agentic_rag import config
from agentic_rag.config import ConfigurationError, checked_local_path


def junction(target, link):
    import _winapi
    target.mkdir(parents=True, exist_ok=True)
    _winapi.CreateJunction(str(target), str(link))


@pytest.mark.parametrize('position', ['root', 'middle', 'leaf'])
def test_junction_is_rejected_anywhere_in_the_path(tmp_path_factory, position):
    base = tmp_path_factory.mktemp('p')
    outside = base / 'outside'
    if position == 'root':
        junction(outside, base / 'root')
        path = base / 'root' / 'file.md'
    else:
        (base / 'root').mkdir()
        junction(outside, base / 'root' / 'link')
        path = base / 'root' / 'link' / ('file.md' if position == 'middle' else '')
    with pytest.raises(ConfigurationError, match='links'):
        checked_local_path(base / 'root', path)


def test_directory_replaced_by_a_junction_is_rejected_on_the_next_check(tmp_path_factory):
    base = tmp_path_factory.mktemp('p')
    root = base / 'parent' / 'root'
    (root / 'kb').mkdir(parents=True)
    assert checked_local_path(root, root / 'kb' / 'a.md') == root / 'kb' / 'a.md'
    (root / 'kb').rmdir()
    junction(base / 'outside', root / 'kb')
    with pytest.raises(ConfigurationError, match='links'):
        checked_local_path(root, root / 'kb' / 'a.md')
    # An ancestor above root is not walked, but its redirection must not pass
    # against the location remembered for this root.
    (root / 'kb').rmdir(); root.rmdir(); (base / 'parent').rmdir()
    junction(base / 'elsewhere', base / 'parent')
    root.mkdir()
    with pytest.raises(ConfigurationError, match='inside'):
        checked_local_path(root, root / 'a.md')


@pytest.mark.parametrize('name', ['../x.md', 'kb/../../x.md', 'kb/x:stream'])
def test_lexical_and_stream_escapes_are_rejected(tmp_path_factory, name):
    root = tmp_path_factory.mktemp('p')
    with pytest.raises(ConfigurationError):
        checked_local_path(root, root / name)


def test_within_confines_to_the_data_root(tmp_path_factory):
    root = tmp_path_factory.mktemp('p')
    assert checked_local_path(root, root / 'kb' / 'a', root / 'kb') == root / 'kb' / 'a'
    for candidate, within in ((root / 'other' / 'a', root / 'kb'), (root / 'kb' / 'a', root.parent)):
        with pytest.raises(ConfigurationError, match='data root'):
            checked_local_path(root, candidate, within)


def test_each_component_is_inspected_once(tmp_path_factory, monkeypatch):
    root = tmp_path_factory.mktemp('p')
    path = root.joinpath('a', 'b', 'c')
    path.mkdir(parents=True)
    seen, original = [], os.lstat
    monkeypatch.setattr(config.os, 'lstat', lambda p, **kw: (seen.append(str(p)), original(p, **kw))[1])
    checked_local_path(root, path)
    assert len([p for p in seen if p.startswith(str(root))]) <= 4 + 1  # resolve() may add one
