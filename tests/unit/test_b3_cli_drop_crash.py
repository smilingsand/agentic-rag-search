"""Crash the real bound kb_admin drop subprocess at the committed receipt boundary."""
import json
import os
import sqlite3
import subprocess
import sys
import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows bound lock required")


def test_cli_drop_commit_crash_recovery(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("x")
    root = tmp / "i"
    site, other = tmp / "s", tmp / "b.md"
    site.mkdir()
    source = site / "index.html"
    source.write_text('<a href="page.md">synthetic source retained</a>', encoding="utf-8")
    (site / "page.md").write_text("# linked page", encoding="utf-8")
    other.write_text("# other KB retained", encoding="utf-8")
    credential = "a1" * 32
    env = dict(os.environ, B3_SYNTHETIC_OWNER_TOKEN=credential)
    def cli(action, *args, environment=None):
        return subprocess.run([sys.executable, "-B", str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'support' / 'legacy_kb_admin.py'), action,
            "--offline-test", "--bound-instance", "--storage-root", str(root), *args],
            capture_output=True, text=True, env=environment or env, timeout=180)
    def ok(action, *args):
        r = cli(action, *args)
        assert r.returncode == 0, (action, r.stdout, r.stderr)
        return json.loads(r.stdout)
    ok("init")
    ok("new", "--kb", "old")
    ok("new", "--kb", "other")
    ok("insert", "--kb", "old", "--source-root", str(site), "--file_type", "*.html", "*.md", "--recursive")
    ok("insert", "--kb", "other", "--file", str(other))
    owner = ok("b3-maintenance-begin", "--kb", "old", "--confirm", "old")
    assert owner["destructive_ready"] is False and owner["drop_authorization"] == "not_evaluated"
    # Test-only sitecustomize intercepts the existing fault callback; production
    # code receives no new environment switch or unsafe public control.
    hook = tmp / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(
        "import os, sys\n"
        "import agentic_rag.offline_cli as m\n"
        "original = m.execute_drop\n"
        "def crash(*args, **kwargs):\n"
        "    def fault(stage):\n"
        "        if stage == 'after_registry_commit': os._exit(17)\n"
        "    kwargs['_fault'] = fault\n"
        "    return original(*args, **kwargs)\n"
        "m.execute_drop = crash\n", encoding="utf-8")
    crash_env = dict(env, PYTHONPATH=str(hook))
    crashed = cli("drop", "--kb", "old", "--force", "--experimental-b", environment=crash_env)
    assert crashed.returncode == 17, (crashed.stdout, crashed.stderr)
    recover_args = ("--kb", "old", "--confirm", "old", "--instance-id", owner["instance_id"],
                    "--epoch", str(owner["epoch"]), "--acknowledge-dirty")
    wrong = cli("b3-maintenance-recover", *recover_args, environment=dict(env, B3_SYNTHETIC_OWNER_TOKEN="b2" * 32))
    assert wrong.returncode != 0
    bad_epoch = list(recover_args)
    bad_epoch[bad_epoch.index("--epoch") + 1] = str(owner["epoch"] + 1)
    assert cli("b3-maintenance-recover", *bad_epoch).returncode != 0
    assert (root / "kb_6f6c64").exists()
    with sqlite3.connect(root / "fake-index.sqlite3") as db:
        before = {json.loads(row[0])["kb_id"] for row in db.execute("SELECT target FROM fake_indices")}
        assert {"old", "other"} <= before
    recovered = ok("b3-maintenance-recover", *recover_args)
    assert recovered["status"] == "owner_verified_postcommit"
    done = ok("drop", "--kb", "old", "--force", "--experimental-b")
    assert done["status"] == "deleted" and done["task_id"] == recovered["task_id"]
    replay = ok("drop", "--kb", "old", "--force", "--experimental-b", "--drop-task", done["task_id"])
    assert replay["replayed"] and replay["task_id"] == done["task_id"]
    assert not (root / "kb_6f6c64").exists()
    assert source.read_text(encoding="utf-8") == '<a href="page.md">synthetic source retained</a>'
    assert (site / "page.md").read_text(encoding="utf-8") == "# linked page"
    assert "other KB retained" in cli("query", "--kb", "other", "--text", "other KB retained").stdout
    with sqlite3.connect(root / "fake-index.sqlite3") as db:
        targets = {json.loads(row[0])["kb_id"] for row in db.execute("SELECT target FROM fake_indices")}
        assert "old" not in targets and "other" in targets
