"""Kill-path truthfulness (tranche 2, problem 1). Spends nothing.

`_terminate` used to discard `kill_tree`'s result, so a timed-out turn was
recorded as "was killed" whether or not anything died. These tests drive the
real spawn path with python.exe standing in for the agent and pin three
outcomes -- a confirmed tree kill, a failed taskkill rescued by the direct
`Popen.kill()` fallback, and a survivor nothing could kill -- checking in each
case that the recorded message is true, that execution stays bounded, and
that a survivor is visible through `xo show` and `xo status`.

The failed-kill cases simulate the failure by mocking `spawn.kill_tree` (and,
for the survivor, `Popen.kill`); the child really does keep running, and each
test reaps it for real before the Popen is collected, so the suite leaks no
process and raises no ResourceWarning of its own.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, db, init_cmd, meta, paths, show_cmd, spawn, status_cmd  # noqa: E402
from xo.adapters import REGISTRY  # noqa: E402

from .test_phase2 import SLEEP_SCRIPT, FakeAdapter, make_args  # noqa: E402

PY = sys.executable

# Small on purpose: every wait in the kill path is bounded by this, and the
# survivor tests sit through two of them. A regression to an unbounded wait
# would sit here for the sleeper's full 60s instead.
GRACE = 1.0


def reap(proc: subprocess.Popen) -> None:
    """Really kill a deliberately-surviving child and reap its Popen."""
    subprocess.run(
        ["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True
    )
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    time.sleep(0.2)  # let the OS release the inherited file handles


@contextlib.contextmanager
def taskkill_fails():
    """`kill_tree` reports failure without running taskkill at all."""
    with mock.patch.object(spawn, "kill_tree", return_value=False), \
            mock.patch.object(spawn, "KILL_GRACE", GRACE):
        yield


@contextlib.contextmanager
def nothing_kills():
    """Neither taskkill nor the direct fallback ends the process."""
    with taskkill_fails(), mock.patch.object(subprocess.Popen, "kill", lambda self: None):
        yield


class Terminate(unittest.TestCase):
    """The spawn layer's verdict, straight from `wait_and_reap`."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.turn_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def sleeper(self) -> subprocess.Popen:
        return spawn.launch([PY, "-c", SLEEP_SCRIPT], self.turn_dir, self.turn_dir, None)

    def test_confirmed_tree_kill(self) -> None:
        proc = self.sleeper()
        start = time.monotonic()
        exit_code, timed_out, termination = spawn.wait_and_reap(proc, 0.5)
        elapsed = time.monotonic() - start
        self.assertIsNone(exit_code)
        self.assertTrue(timed_out)
        self.assertTrue(termination.tree_killed)
        self.assertTrue(termination.exited)
        self.assertTrue(termination.confirmed)
        self.assertEqual(termination.verdict, "confirmed")
        self.assertIsNotNone(proc.poll(), "a confirmed kill must have reaped the child")
        self.assertLess(elapsed, 0.5 + spawn.KILL_GRACE + 5)

    def test_failed_taskkill_falls_back_to_a_direct_kill(self) -> None:
        proc = self.sleeper()
        with taskkill_fails():
            start = time.monotonic()
            _, timed_out, termination = spawn.wait_and_reap(proc, 0.5)
            elapsed = time.monotonic() - start
        self.assertTrue(timed_out)
        self.assertFalse(termination.tree_killed)
        self.assertTrue(termination.direct_killed)
        self.assertTrue(termination.exited)
        self.assertFalse(termination.confirmed, "a direct kill never vouches for the tree")
        self.assertEqual(termination.verdict, "process-only")
        self.assertIsNotNone(proc.poll())
        self.assertLess(elapsed, 0.5 + 2 * GRACE + 5)

    def test_survivor_is_reported_not_assumed_dead(self) -> None:
        proc = self.sleeper()
        try:
            with nothing_kills():
                start = time.monotonic()
                _, timed_out, termination = spawn.wait_and_reap(proc, 0.5)
                elapsed = time.monotonic() - start
            self.assertTrue(timed_out)
            self.assertFalse(termination.tree_killed)
            self.assertFalse(termination.direct_killed)
            self.assertFalse(termination.exited)
            self.assertFalse(termination.confirmed)
            self.assertEqual(termination.verdict, "survived")
            self.assertEqual(termination.pid, proc.pid)
            self.assertIsNone(proc.poll(), "the test's premise is that the child survived")
            # timeout + two bounded grace periods; nothing waits on the sleeper.
            self.assertLess(elapsed, 0.5 + 2 * GRACE + 5)
        finally:
            reap(proc)


    def test_tree_kill_that_reports_success_but_needs_the_fallback_is_not_confirmed(self) -> None:
        # taskkill says yes, the child disagrees: Popen.kill() ends it.
        # Whatever taskkill's exit code said, the tree kill did not do
        # its job, so this is process-only, never confirmed.
        proc = self.sleeper()
        with mock.patch.object(spawn, "kill_tree", return_value=True), \
                mock.patch.object(spawn, "KILL_GRACE", GRACE):
            _, timed_out, termination = spawn.wait_and_reap(proc, 0.5)
        self.assertTrue(timed_out)
        self.assertTrue(termination.tree_killed)
        self.assertTrue(termination.direct_killed)
        self.assertTrue(termination.exited)
        self.assertFalse(termination.confirmed)
        self.assertEqual(termination.verdict, "process-only")
        from xo import waiter

        text = waiter._timeout_error(1, termination)
        self.assertIn(f"taskkill reported success but pid {proc.pid} did not exit", text)
        self.assertIn("killed directly", text)
        self.assertIn("may still be running", text)

    def test_a_child_that_exits_before_the_fallback_is_not_called_killed(self) -> None:
        # The child died on its own in the instant before Popen.kill();
        # the record must say "exited", not "was killed directly".
        class Exiting:
            pid = 4242
            returncode = None

            def __init__(self):
                self.waits = 0

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits == 1:
                    raise subprocess.TimeoutExpired("fake", timeout)
                self.returncode = 0
                return 0

            def poll(self):
                self.returncode = 0
                return 0

            def kill(self):
                raise AssertionError("kill() was issued to a process that had exited")

        with taskkill_fails():
            termination = spawn._terminate(Exiting())
        self.assertEqual(termination.verdict, "process-only")
        self.assertFalse(termination.direct_killed)
        self.assertTrue(termination.exited)
        from xo import waiter

        text = waiter._timeout_error(1, termination)
        self.assertIn("pid 4242 exited", text)
        self.assertNotIn("killed directly", text)

    def test_a_confirmed_kill_takes_the_grandchild_with_it(self) -> None:
        # The fake agent spawns its own child, the way a .cmd shim spawns
        # node. A confirmed verdict must mean the grandchild is gone too --
        # without `/T` this test fails while everything else still passes.
        from xo import liveness

        script = (
            "import subprocess, sys, time, pathlib; "
            "d = pathlib.Path(sys.argv[1]); "
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
            "(d / 'grandchild.pid').write_text(str(child.pid)); "
            "time.sleep(60)"
        )
        proc = spawn.launch([PY, "-c", script, str(self.turn_dir)], self.turn_dir, self.turn_dir, None)
        marker = self.turn_dir / "grandchild.pid"
        deadline = time.monotonic() + 15
        while not marker.is_file() and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(marker.is_file(), "the fake agent never reported its child")
        grandchild = int(marker.read_text())
        self.assertIsNotNone(liveness.image_of(grandchild), "precondition: grandchild alive")
        try:
            _, timed_out, termination = spawn.wait_and_reap(proc, 0.5)
            self.assertTrue(timed_out)
            self.assertEqual(termination.verdict, "confirmed")
            # taskkill /T is asynchronous per process; give the OS a moment
            # before insisting, but insist.
            deadline = time.monotonic() + 5
            while liveness.image_of(grandchild) is not None and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertIsNone(liveness.image_of(grandchild), "the grandchild survived a confirmed kill")
        finally:
            subprocess.run(
                [spawn.system_exe("taskkill"), "/PID", str(grandchild), "/T", "/F"],
                capture_output=True,
            )
            if proc.poll() is None:
                reap(proc)
        time.sleep(0.2)


class SystemTools(unittest.TestCase):
    """System tools are spawned by absolute path, never by a name
    CreateProcess would look for in the current directory first."""

    def test_taskkill_is_resolved_from_the_system_directory(self) -> None:
        exe = spawn.system_exe("taskkill")
        self.assertTrue(Path(exe).is_absolute())
        self.assertTrue(exe.lower().endswith(os.path.join("system32", "taskkill.exe")), exe)
        self.assertTrue(Path(exe).is_file())

    def test_kill_tree_spawns_that_path_within_kill_grace(self) -> None:
        with mock.patch.object(spawn.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0)
            self.assertTrue(spawn.kill_tree(123))
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], spawn.system_exe("taskkill"))
        self.assertEqual(argv[1:], ["/PID", "123", "/T", "/F"])
        self.assertEqual(run.call_args.kwargs["timeout"], spawn.KILL_GRACE)

    def test_a_hung_taskkill_is_reported_as_failure(self) -> None:
        boom = subprocess.TimeoutExpired("taskkill", spawn.KILL_GRACE)
        with mock.patch.object(spawn.subprocess, "run", side_effect=boom):
            self.assertFalse(spawn.kill_tree(123))

    def test_git_is_resolved_on_path_never_in_cwd(self) -> None:
        exe = spawn.git_exe()
        self.assertTrue(Path(exe).is_absolute())
        self.assertTrue(Path(exe).is_file())
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "git.exe").write_bytes(b"MZ not really")
            here = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.dict(os.environ, {"PATH": ""}):
                    with self.assertRaises(FileNotFoundError):
                        spawn.git_exe()
            finally:
                os.chdir(here)


class TimeoutRecord(unittest.TestCase):
    """The full `xo ask --sync` flow: what the ledger and meta.json say."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"XO_HOME": str(Path(self._tmp.name) / "xo_home")}
        )
        self._env.start()
        with contextlib.redirect_stdout(io.StringIO()):
            init_cmd.run()
        self.project = paths.project_dir()
        # Capture every Popen the dispatch launches so a deliberately
        # surviving child can be reaped by the test that asked for it.
        self.launched: list[subprocess.Popen] = []
        real_launch = spawn.launch

        def capturing_launch(*args, **kwargs):
            proc = real_launch(*args, **kwargs)
            self.launched.append(proc)
            return proc

        self._launch = mock.patch.object(spawn, "launch", side_effect=capturing_launch)
        self._launch.start()

    def tearDown(self) -> None:
        self._launch.stop()
        for proc in self.launched:
            if proc.poll() is None:
                reap(proc)
        self._env.stop()
        self._tmp.cleanup()

    def dispatch(self, timeout: int = 1) -> tuple[int, str]:
        prompt_path = Path(self._tmp.name) / "prompt-in.md"
        prompt_path.write_text("sleep", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), timeout=timeout)
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter(SLEEP_SCRIPT)}):
            with contextlib.redirect_stdout(out):
                code = ask_cmd.run(args)
        return code, out.getvalue()

    def row(self):
        conn = db.connect(paths.ledger_path(self.project))
        try:
            [row] = db.recent(conn, 100)
        finally:
            conn.close()
        return row

    def show(self, turn_id: int) -> str:
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            show_cmd.run(argparse.Namespace(id=turn_id, meta=False))
        return err.getvalue()

    def status(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status_cmd.run(argparse.Namespace(json=False))
        return out.getvalue()

    def test_confirmed_kill_is_recorded_as_killed_and_cleans_up(self) -> None:
        code, out = self.dispatch(timeout=1)
        self.assertEqual(code, 1)
        self.assertIn("timeout", out)
        row = self.row()
        self.assertEqual(row.status, "timeout")
        self.assertIsNone(row.exit_code)
        self.assertEqual(row.error, "agent exceeded the 1s timeout and was killed")
        turn_dir = meta.resolve_turn_dir(self.project, row)
        self.assertEqual(meta.read(turn_dir).error, row.error)
        self.assertIn(row.error, (turn_dir / "xo.log").read_text(encoding="utf-8"))
        [proc] = self.launched
        self.assertIsNotNone(proc.poll(), "the normal timeout path must reap the child")
        # The dead child holds nothing open: the turn directory is removable,
        # which is what `PermissionError [WinError 32]` used to break.
        shutil.rmtree(turn_dir)
        self.assertFalse(turn_dir.exists())

    def test_direct_fallback_is_recorded_as_unconfirmed(self) -> None:
        with taskkill_fails():
            code, _ = self.dispatch(timeout=1)
        self.assertEqual(code, 1)
        row = self.row()
        [proc] = self.launched
        self.assertEqual(row.status, "timeout")
        self.assertIsNotNone(proc.poll())
        self.assertFalse(row.error.endswith("was killed"), row.error)
        self.assertIn("taskkill failed", row.error)
        self.assertIn(f"pid {proc.pid} was killed directly", row.error)
        self.assertIn("child processes it spawned may still be running", row.error)

    def test_survivor_keeps_its_identity_and_is_visible_everywhere(self) -> None:
        with nothing_kills():
            start = time.monotonic()
            code, _ = self.dispatch(timeout=1)
            elapsed = time.monotonic() - start
        self.assertEqual(code, 1)
        self.assertLess(elapsed, 1 + 2 * GRACE + 10, "the survivor path must stay bounded")
        row = self.row()
        [proc] = self.launched
        self.assertIsNone(proc.poll(), "the test's premise is that the child survived")

        # Status stays `timeout`; the truth is in `error`, leading with the pid.
        self.assertEqual(row.status, "timeout")
        self.assertTrue(
            row.error.startswith(f"agent pid {proc.pid} may still be running"), row.error
        )
        self.assertIn("could not be killed", row.error)
        self.assertNotIn("was killed", row.error)
        # Identity is retained so the survivor can be found by hand.
        self.assertEqual(row.agent_pid, proc.pid)
        self.assertIsNotNone(row.agent_start)
        turn_dir = meta.resolve_turn_dir(self.project, row)
        on_disk = meta.read(turn_dir)
        self.assertEqual((on_disk.agent_pid, on_disk.agent_start), (row.agent_pid, row.agent_start))
        # Durable diagnostic, and surfaced by the commands an operator reads.
        self.assertIn(row.error, (turn_dir / "xo.log").read_text(encoding="utf-8"))
        self.assertIn("may still be running", self.show(row.id))
        self.assertIn(f"agent pid {proc.pid} may still be running", self.status())

        reap(proc)
        self.assertIsNotNone(proc.poll())
