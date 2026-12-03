"""`xo update`: daily check and fast-forward pull, against throwaway repos.

No network: "origin" is a bare repository in a temp dir, and the clone under
test stands in for the xo clone (update_cmd.REPO is pointed at it). The
skills reinstall and doctor run are stubbed; they are separate commands with
their own tests.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from xo import update_cmd


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@e", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


class UpdateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.origin = root / "origin.git"
        git(root, "init", "--bare", "-b", "main", str(self.origin))
        self.upstream = root / "upstream"      # where "GitHub" gets new commits
        git(root, "clone", "-q", str(self.origin), str(self.upstream))
        (self.upstream / "a.txt").write_text("one\n", encoding="utf-8")
        git(self.upstream, "add", "a.txt")
        git(self.upstream, "commit", "-qm", "first")
        git(self.upstream, "push", "-q", "origin", "HEAD:main")
        self.clone = root / "xo"                 # the operator's xo clone
        git(root, "clone", "-q", str(self.origin), str(self.clone))
        self.home = root / "home"
        patches = [
            mock.patch.object(update_cmd, "REPO", self.clone),
            mock.patch.dict(os.environ, {"XO_HOME": str(self.home)}),
        ]
        os.environ.pop("XO_DISPATCHED_TURN", None)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.ran: list[tuple[str, ...]] = []
        stub = mock.patch.object(update_cmd, "_run_xo", lambda *a: self.ran.append(a) or 0)
        stub.start()
        self.addCleanup(stub.stop)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def publish(self, message: str = "upstream change") -> None:
        with (self.upstream / "a.txt").open("a", encoding="utf-8") as f:
            f.write(message + "\n")
        git(self.upstream, "commit", "-qam", message)
        git(self.upstream, "push", "-q", "origin", "HEAD:main")

    def run_cmd(self, **kw) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = update_cmd.run(SimpleNamespace(check=kw.get("check", False), daily=kw.get("daily", False)))
        return code, out.getvalue()

    def status(self, text: str) -> str:
        return text.strip().splitlines()[-1]

    def test_up_to_date(self) -> None:
        code, out = self.run_cmd(check=True)
        self.assertEqual((code, self.status(out)), (0, "status: current"))

    def test_new_commits_are_listed_and_ready(self) -> None:
        self.publish("add the thing")
        code, out = self.run_cmd(check=True)
        self.assertEqual(self.status(out), "status: available")
        self.assertIn("add the thing", out)
        self.assertEqual(git(self.clone, "rev-list", "--count", "HEAD"), "1")  # nothing pulled

    def test_uncommitted_change_blocks(self) -> None:
        self.publish()
        (self.clone / "a.txt").write_text("local edit\n", encoding="utf-8")
        code, out = self.run_cmd(check=True)
        self.assertEqual(self.status(out), "status: blocked")
        self.assertIn("would need stashing", out)
        code, out = self.run_cmd()
        self.assertEqual((code, self.status(out)), (1, "status: blocked"))
        self.assertEqual((self.clone / "a.txt").read_text(encoding="utf-8"), "local edit\n")  # untouched
        self.assertEqual(self.ran, [])

    def test_untracked_files_do_not_block(self) -> None:
        self.publish()
        (self.clone / "scratch.txt").write_text("mine\n", encoding="utf-8")
        _, out = self.run_cmd(check=True)
        self.assertEqual(self.status(out), "status: available")

    def test_local_commit_blocks(self) -> None:
        self.publish()
        (self.clone / "b.txt").write_text("b\n", encoding="utf-8")
        git(self.clone, "add", "b.txt")
        git(self.clone, "commit", "-qm", "local only")
        code, out = self.run_cmd()
        self.assertEqual(code, 1)
        self.assertIn("1 local commit(s) not on origin/main", out)

    def test_other_branch_blocks(self) -> None:
        self.publish()
        git(self.clone, "checkout", "-qb", "feature")
        _, out = self.run_cmd(check=True)
        self.assertEqual(self.status(out), "status: blocked")
        self.assertIn("on branch feature, not main", out)

    def test_apply_fast_forwards_then_reinstalls_and_runs_doctor(self) -> None:
        self.publish("one")
        self.publish("two")
        code, out = self.run_cmd()
        self.assertEqual((code, self.status(out)), (0, "status: updated"))
        self.assertEqual(git(self.clone, "rev-parse", "HEAD"), git(self.upstream, "rev-parse", "HEAD"))
        self.assertEqual(self.ran, [("install-skills", "--target", "all"), ("doctor",)])
        self.assertIn("start a new session", out)

    def test_failing_doctor_is_reported(self) -> None:
        self.publish()
        with mock.patch.object(update_cmd, "_run_xo", lambda *a: 1 if a == ("doctor",) else 0):
            code, out = self.run_cmd()
        self.assertEqual(code, 1)
        self.assertIn("doctor exited 1", out)

    def test_daily_fetches_once_a_day(self) -> None:
        _, out = self.run_cmd(check=True, daily=True)
        self.assertEqual(self.status(out), "status: current")
        self.publish()
        with mock.patch.object(update_cmd, "inspect", side_effect=AssertionError("fetched twice")):
            _, out = self.run_cmd(check=True, daily=True)
        self.assertEqual(self.status(out), "status: checked-today")
        stamp = json.loads((self.home / "update-check.json").read_text(encoding="utf-8"))
        stamp["date"] = "2000-01-01"
        (self.home / "update-check.json").write_text(json.dumps(stamp), encoding="utf-8")
        _, out = self.run_cmd(check=True, daily=True)
        self.assertEqual(self.status(out), "status: available")

    def test_unreachable_origin_is_offline_not_an_error(self) -> None:
        git(self.clone, "remote", "set-url", "origin", str(self.clone.parent / "missing.git"))
        code, out = self.run_cmd(check=True, daily=True)
        self.assertEqual((code, self.status(out)), (0, "status: offline"))

    def test_dispatched_turn_never_updates(self) -> None:
        self.publish()
        with mock.patch.dict(os.environ, {"XO_DISPATCHED_TURN": "7"}):
            code, out = self.run_cmd()
        self.assertEqual((code, self.status(out)), (2, "status: skipped"))
        self.assertEqual(git(self.clone, "rev-list", "--count", "HEAD"), "1")


if __name__ == "__main__":
    unittest.main()
