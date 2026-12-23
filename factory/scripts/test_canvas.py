"""Offline board refresh regressions. Run with python3 factory/scripts/test_canvas.py."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import canvas


REPO = "example/project"
TRACKING = "refs/remotes/origin/factory_board"


def git(path, *args):
    return subprocess.check_output(["git", "-C", path, *args], text=True).strip()


class RefreshTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.runs, self.data = root / "runs", root / "data"
        self.local = self.runs / REPO / "build/clone"
        self.clone = self.data / "boards" / REPO
        env = patch.dict(os.environ, MORPH_PLUGIN_DATA=str(self.data), FACTORY_ROOT=str(self.runs),
                         GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")
        env.start()
        self.addCleanup(env.stop)
        self.local.mkdir(parents=True)
        git(self.local, "init", "-q")
        git(self.local, "remote", "add", "origin", str(root / "remote"))
        (self.local / ".factory").mkdir()
        (self.local / ".factory/factory.toml").write_text('prefix = "AB"\n')
        git(self.local, "add", ".factory")
        self.old = self.commit("older run")
        git(self.local, "update-ref", TRACKING, self.old)
        self.new = self.commit("newer board")
        git(self.local, "branch", "factory_board", self.new)
        git(self.local, "clone", "-q", "--bare", ".", str(root / "remote"))

    def commit(self, message):
        git(self.local, "-c", "user.name=Test", "-c", "user.email=test@example.org",
            "commit", "--allow-empty", "-qm", message)
        return git(self.local, "rev-parse", "HEAD")

    def refresh(self):
        with contextlib.redirect_stdout(io.StringIO()):
            canvas.refresh()
        return json.loads((self.data / "state.json").read_text())["repos"][0]

    def test_offline_never_rewinds_origin_or_advances_sync_time(self):
        fresh = self.refresh()
        self.assertTrue(fresh["synced"])
        remote = self.data.parent / "remote"
        remote.rename(remote.with_suffix(".offline"))
        with patch.object(canvas.time, "time", return_value=fresh["synced"] + 300):
            stale = self.refresh()
        self.assertIn("last synced", stale["note"])
        self.assertEqual(stale["synced"], fresh["synced"])
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), self.new)
        self.assertEqual(git(self.clone, "rev-parse", TRACKING), self.new)
        self.assertEqual(git(self.local, "rev-parse", TRACKING), self.old)
        remote.with_suffix(".offline").rename(remote)
        self.assertNotIn("note", self.refresh())

    def test_first_offline_read_is_not_a_sync(self):
        git(self.local, "remote", "set-url", "origin", str(self.data / "unavailable"))
        stale = self.refresh()
        self.assertIn("local run", stale["note"])
        self.assertFalse(stale["synced"])
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), self.old)
        self.assertFalse(git(self.clone, "for-each-ref", TRACKING))

    def test_retry_only_transient_failures(self):
        original = canvas.run
        for error, attempts in [("Connection reset", 2), ("Authentication failed", 1),
                                ("couldn't find remote ref", 1)]:
            calls = []

            def fail_once(args, **kwargs):
                if "fetch" in args and "origin" in args:
                    calls.append(args)
                    if len(calls) == 1:
                        return False, error + " https://private-value@example.org"
                return original(args, **kwargs)

            with patch.object(canvas, "run", fail_once), patch.object(canvas.time, "sleep"):
                entry = self.refresh()
            self.assertEqual(len(calls), attempts)
            self.assertNotIn("private-value", str(entry))
            self.assertEqual("problem" in entry, attempts == 1)
            self.assertNotIn("note", entry)

    def test_github_rule_is_local_and_does_not_change_the_run(self):
        self.data.mkdir()
        (self.data / "proxy-repos").write_text("github.com/*\n")
        ssh = "git@github.com:example/project.git"
        git(self.local, "remote", "set-url", "origin", ssh)
        with patch.dict(os.environ, FACTORY_BOARD_PROXY=""):
            self.assertIn("proxy is not configured", self.refresh()["note"])
        self.assertEqual(git(self.local, "remote", "get-url", "origin"), ssh)
        self.assertEqual(git(self.clone, "remote", "get-url", "origin"), "https://github.com/example/project.git")
        with patch.dict(os.environ, FACTORY_BOARD_PROXY="http://proxy.invalid"), \
                patch.object(canvas, "run", wraps=canvas.run) as run:
            self.refresh()  # GIT_ALLOW_PROTOCOL=file blocks any actual network access.
        remote_calls = [c for c in run.call_args_list if "fetch" in c.args[0] and "origin" in c.args[0]]
        self.assertEqual(len(remote_calls), 1)
        self.assertTrue(remote_calls[0].kwargs["proxied"])
        self.assertIn("--config-env=remote.origin.proxy=FACTORY_BOARD_PROXY", remote_calls[0].args[0])
        self.assertNotIn("proxy.invalid", (self.clone / ".git/config").read_text())
        git(self.local, "remote", "set-url", "origin", "git@github.com:other/project.git")
        self.assertIn("does not match", self.refresh()["problem"])
        git(self.local, "remote", "set-url", "origin", str(self.data.parent / "remote"))
        self.assertTrue(self.refresh()["synced"])


if __name__ == "__main__":
    unittest.main()
