"""Phase 4 tests that spend nothing.

The waiter's dispatch tail runs in-process against the FakeAdapter (python.exe
as the agent), so pid recording, timeout kill, and finalization order are all
real. One test runs `python -m xo.waiter` as an actual subprocess to prove the
entry point stands on its own. The orphan sweep is tested against genuinely
dead pids. Live acceptance (real codex, detached waiter surviving its parent)
is run by hand.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, config, db, init_cmd, liveness, meta, paths, wait_cmd, waiter  # noqa: E402
from xo.adapters import REGISTRY  # noqa: E402

from .test_phase2 import (  # noqa: E402
    EXIT_3_SCRIPT,
    RESPONSE_SCRIPT,
    SLEEP_SCRIPT,
    FakeAdapter,
    make_args,
)

PY = sys.executable


def dead_pid() -> int:
    """A pid that verifiably belonged to a process that has exited."""
    proc = subprocess.Popen([PY, "-c", "pass"], stdout=subprocess.DEVNULL)
    proc.wait()
    return proc.pid


def utc_ago(seconds: int) -> str:
    stamp = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(
        seconds=seconds
    )
    return stamp.isoformat().replace("+00:00", "Z")


class ProjectCase(unittest.TestCase):
    """XO_HOME in a temp dir, project initialized, helpers shared."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"XO_HOME": str(Path(self._tmp.name) / "xo_home")}
        )
        self._env.start()
        # The real scratch default is C:\dev\scratch, and nothing the suite
        # runs may create it: every case gets one under its temp xo home.
        self._scratch = mock.patch.object(
            config,
            "DEFAULT_COWORK_SCRATCH",
            str(paths.xo_home() / "cowork" / "scratch"),
        )
        self._scratch.start()
        with contextlib.redirect_stdout(io.StringIO()):
            init_cmd.run()
        self.project = paths.project_dir()

    def tearDown(self) -> None:
        self._scratch.stop()
        self._env.stop()
        self._tmp.cleanup()

    def make_pending(self, turn_id: int = 1, **over) -> tuple[meta.Turn, Path]:
        """A committed-pending turn on disk and in the ledger, no dispatch."""
        turn_dir = paths.turn_dir(self.project, turn_id, "fake", "note")
        turn_dir.mkdir(parents=True)
        fields = dict(
            id=turn_id,
            ts=meta.utc_now(),
            agent="fake",
            kind="note",
            status="pending",
            sandbox="read-only",
            turn_dir=meta.relative_turn_dir(self.project, turn_dir),
            work_dir=str(Path.cwd()),
        )
        fields.update(over)
        turn = meta.Turn(**fields)
        meta.write(turn_dir, turn)
        (turn_dir / "prompt.md").write_text("say pong", encoding="utf-8")
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, turn)
        finally:
            conn.close()
        return turn, turn_dir

    def row(self, turn_id: int) -> meta.Turn | None:
        conn = db.connect(paths.ledger_path(self.project))
        try:
            return db.get(conn, turn_id)
        finally:
            conn.close()


class WaiterRun(ProjectCase):
    """The waiter's dispatch tail, in-process, agent played by python.exe."""

    def run_waiter(self, adapter, turn_dir: Path, timeout: float = 30) -> int:
        with mock.patch.dict(REGISTRY, {"fake": adapter}):
            with contextlib.redirect_stderr(io.StringIO()):
                return waiter.run(self.project, turn_dir, timeout)

    def test_happy_path_finalizes_done_with_both_pids(self) -> None:
        _, turn_dir = self.make_pending()
        code = self.run_waiter(FakeAdapter(RESPONSE_SCRIPT), turn_dir)
        self.assertEqual(code, 0)
        row = self.row(1)
        self.assertEqual(row.status, "done")
        self.assertEqual(row.waiter_pid, os.getpid())
        self.assertIsNotNone(row.agent_pid)
        self.assertEqual((row.input_tokens, row.output_tokens), (5, 2))
        self.assertEqual(row.session_id, "fake-thread")
        self.assertEqual(row.agent_version, "9.9.9")
        # meta.json and the row agree -- the waiter finalized both.
        self.assertEqual(meta.read(turn_dir).as_dict(), row.as_dict())

    def test_timeout_kills_the_agent_and_marks_the_turn(self) -> None:
        _, turn_dir = self.make_pending()
        code = self.run_waiter(FakeAdapter(SLEEP_SCRIPT), turn_dir, timeout=2)
        self.assertEqual(code, 1)
        row = self.row(1)
        self.assertEqual(row.status, "timeout")
        self.assertIsNone(row.exit_code)
        # The agent tree is dead: the recorded pid no longer runs python.
        image = liveness.image_of(row.agent_pid)
        self.assertTrue(image is None or "python" not in image.lower())

    def test_nonzero_exit_is_failed(self) -> None:
        _, turn_dir = self.make_pending()
        code = self.run_waiter(FakeAdapter(EXIT_3_SCRIPT), turn_dir)
        self.assertEqual(code, 1)
        row = self.row(1)
        self.assertEqual((row.status, row.exit_code), ("failed", 3))

    def test_failure_reason_is_recorded_and_reaches_stderr_log(self) -> None:
        """Regression: the reason a turn failed existed only as a line printed
        into waiter.log -- a file neither DESIGN.md's turn-directory listing
        nor the skill's troubleshooting step named. Operators followed the
        documented trail to a 0-byte stderr.log and concluded nothing."""
        _, turn_dir = self.make_pending()
        self.run_waiter(FakeAdapter(EXIT_3_SCRIPT), turn_dir)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        self.assertTrue(row.error, "a failed turn must say why")
        # On the record, not just in a log: `xo show` reads this.
        self.assertEqual(meta.read(turn_dir).error, row.error)
        # And on the documented trail.
        self.assertIn(row.error, (turn_dir / "stderr.log").read_text(encoding="utf-8"))
        self.assertIn(row.error, (turn_dir / "xo.log").read_text(encoding="utf-8"))

    def test_agent_reported_error_becomes_the_recorded_reason(self) -> None:
        """The shape that started this: agy exits non-zero and puts its own
        words in raw.jsonl. Those words are what the operator needs."""

        class Erroring(FakeAdapter):
            @staticmethod
            def parse_result(turn_dir):
                result = FakeAdapter.parse_result(turn_dir)
                result.error = "invalid model selection: conflicts with --effort=low"
                return result

        _, turn_dir = self.make_pending()
        self.run_waiter(Erroring(RESPONSE_SCRIPT), turn_dir)
        self.assertIn("--effort=low", self.row(1).error)

    def test_timeout_records_a_reason_too(self) -> None:
        """A timeout used to leave no note anywhere -- only a status and a
        null exit code."""
        _, turn_dir = self.make_pending()
        self.run_waiter(FakeAdapter(SLEEP_SCRIPT), turn_dir, timeout=2)
        row = self.row(1)
        self.assertEqual(row.status, "timeout")
        self.assertIn("timeout", row.error)

    def test_a_done_turn_records_no_reason(self) -> None:
        _, turn_dir = self.make_pending()
        self.run_waiter(FakeAdapter(RESPONSE_SCRIPT), turn_dir)
        self.assertIsNone(self.row(1).error)

    def test_unlaunchable_agent_is_failed_with_a_breadcrumb(self) -> None:
        class Unlaunchable(FakeAdapter):
            def locate(self):
                raise RuntimeError("binary vanished")

        _, turn_dir = self.make_pending()
        code = self.run_waiter(Unlaunchable(), turn_dir)
        self.assertEqual(code, 1)
        self.assertEqual(self.row(1).status, "failed")
        self.assertIn(
            "binary vanished", (turn_dir / "stderr.log").read_text(encoding="utf-8")
        )
        # Round-3 finding: stderr.log can be overwritten by a surviving
        # child that still holds the handle; xo.log is the durable copy.
        self.assertIn(
            "binary vanished", (turn_dir / "xo.log").read_text(encoding="utf-8")
        )

    def test_agent_is_killed_if_its_pid_cannot_be_recorded(self) -> None:
        """Review finding: a meta/ledger failure right after launch must not
        strand an agent nothing can identify."""
        _, turn_dir = self.make_pending()
        launched: list = []
        real_launch = waiter.spawn.launch

        def spying_launch(argv, cwd, td, stdin_path, env=None):
            proc = real_launch(argv, cwd, td, stdin_path, env=env)
            launched.append(proc)
            return proc

        real_write = meta.write
        calls = {"n": 0}

        def failing_second_write(td, turn):
            calls["n"] += 1
            if calls["n"] == 2:  # the agent-pid write
                raise PermissionError("meta locked")
            return real_write(td, turn)

        with mock.patch.object(waiter.spawn, "launch", side_effect=spying_launch):
            with mock.patch.object(waiter.meta, "write", side_effect=failing_second_write):
                code = self.run_waiter(FakeAdapter(SLEEP_SCRIPT), turn_dir)
        self.assertEqual(code, 1)
        [proc] = launched
        proc.wait(timeout=15)  # killed, not left sleeping for 60s
        self.assertIsNotNone(proc.poll())
        self.assertEqual(self.row(1).status, "failed")

    def test_unknown_agent_via_real_subprocess_entry_point(self) -> None:
        """`python -m xo.waiter` stands alone: parses args, reads meta,
        finalizes. An unknown agent exercises the whole path without
        needing a fake registry in the child process."""
        _, turn_dir = self.make_pending(agent="ghost")
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
        proc = subprocess.run(
            [
                PY, "-m", "xo.waiter",
                "--project", str(self.project),
                "--turn-dir", str(turn_dir),
                "--timeout", "30",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 1)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        self.assertIsNotNone(row.waiter_pid)
        self.assertIn("ghost", (turn_dir / "stderr.log").read_text(encoding="utf-8"))


class Liveness(unittest.TestCase):
    def test_own_process_is_python(self) -> None:
        image = liveness.image_of(os.getpid())
        self.assertIsNotNone(image)
        self.assertIn("python", image.lower())

    def test_dead_pid_has_no_image(self) -> None:
        self.assertIsNone(liveness.image_of(dead_pid()))

    def test_nonsense_pids_are_not_alive(self) -> None:
        self.assertIsNone(liveness.image_of(0))
        self.assertIsNone(liveness.image_of(-5))


class Sweep(ProjectCase):
    def sweep(self):
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                return liveness.sweep(conn, self.project)
        finally:
            conn.close()

    def test_dead_waiter_pending_meta_is_orphaned(self) -> None:
        _, turn_dir = self.make_pending(waiter_pid=dead_pid())
        actions = self.sweep()
        self.assertEqual([a for _, a in actions], ["orphaned"])
        self.assertEqual(self.row(1).status, "orphaned")
        self.assertEqual(meta.read(turn_dir).status, "orphaned")

    def test_dead_waiter_finalized_meta_is_recovered_not_orphaned(self) -> None:
        turn, turn_dir = self.make_pending(waiter_pid=dead_pid())
        # The waiter finished writing meta but died before updating the row.
        turn.status = "done"
        turn.exit_code = 0
        meta.write(turn_dir, turn)
        actions = self.sweep()
        self.assertEqual([a for _, a in actions], ["recovered"])
        row = self.row(1)
        self.assertEqual((row.status, row.exit_code), ("done", 0))
        self.assertEqual(meta.read(turn_dir).status, "done")

    def test_live_waiter_is_left_alone(self) -> None:
        self.make_pending(waiter_pid=os.getpid())  # this test process is "alive"
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.row(1).status, "pending")

    def test_missing_pid_within_grace_is_left_alone(self) -> None:
        self.make_pending(waiter_pid=None)
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.row(1).status, "pending")

    def test_missing_pid_past_grace_is_orphaned(self) -> None:
        self.make_pending(waiter_pid=None, ts=utc_ago(120))
        actions = self.sweep()
        self.assertEqual([a for _, a in actions], ["orphaned"])

    def test_agent_without_stored_identity_is_never_killed(self) -> None:
        """Review finding (critical): with no stored creation time there is
        no identity to verify, and an image name is far too generic to
        authorize a kill -- the agent pid is reported, never killed."""
        bystander = subprocess.Popen(
            [PY, "-c", SLEEP_SCRIPT], stdout=subprocess.DEVNULL
        )
        try:
            self.make_pending(waiter_pid=dead_pid(), agent_pid=bystander.pid)
            actions = self.sweep()
            self.assertEqual([a for _, a in actions], ["orphaned"])
            self.assertIsNone(bystander.poll())  # still running: not killed
        finally:
            bystander.kill()
            bystander.wait()

    def test_agent_identity_mismatch_is_not_killed(self) -> None:
        """Review finding (critical): a stored creation time that does not
        match the live process means pid reuse -- no kill."""
        bystander = subprocess.Popen(
            [PY, "-c", SLEEP_SCRIPT], stdout=subprocess.DEVNULL
        )
        try:
            self.make_pending(
                waiter_pid=dead_pid(),
                agent_pid=bystander.pid,
                agent_start=12345,  # provably not this process
            )
            actions = self.sweep()
            self.assertEqual([a for _, a in actions], ["orphaned"])
            self.assertIsNone(bystander.poll())  # identity mismatch: alive
        finally:
            bystander.kill()
            bystander.wait()

    def test_agent_identity_match_is_killed(self) -> None:
        bystander = subprocess.Popen(
            [PY, "-c", SLEEP_SCRIPT], stdout=subprocess.DEVNULL
        )
        try:
            self.make_pending(
                waiter_pid=dead_pid(),
                agent_pid=bystander.pid,
                agent_start=liveness.creation_time(bystander.pid),
            )
            actions = self.sweep()
            self.assertEqual([a for _, a in actions], ["orphaned"])
            bystander.wait(timeout=15)  # killed by the sweep
            self.assertIsNotNone(bystander.poll())
        finally:
            if bystander.poll() is None:
                bystander.kill()
                bystander.wait()

    def test_waiter_identity_mismatch_counts_as_dead(self) -> None:
        """A live python process wearing a recycled waiter pid is not our
        waiter; the turn is ownerless and gets orphaned."""
        self.make_pending(waiter_pid=os.getpid(), waiter_start=12345)
        actions = self.sweep()
        self.assertEqual([a for _, a in actions], ["orphaned"])

    def test_waiter_identity_match_counts_as_alive(self) -> None:
        self.make_pending(
            waiter_pid=os.getpid(),
            waiter_start=liveness.creation_time(os.getpid()),
        )
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.row(1).status, "pending")

    def test_unreadable_meta_is_skipped_not_transitioned(self) -> None:
        """Review finding: the row must never transition without the record.
        A missing/unreadable meta.json leaves the turn pending, loudly."""
        _, turn_dir = self.make_pending(waiter_pid=dead_pid())
        (turn_dir / meta.META_FILENAME).unlink()
        err = io.StringIO()
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.redirect_stderr(err):
                actions = liveness.sweep(conn, self.project)
        finally:
            conn.close()
        self.assertEqual(actions, [])
        self.assertEqual(self.row(1).status, "pending")
        self.assertIn("cannot read", err.getvalue())

    def test_row_pointing_outside_turns_root_is_skipped(self) -> None:
        """Review finding: the sweep applies show's containment rule; a
        corrupt row cannot make it rewrite files elsewhere."""
        turn = meta.Turn(
            id=7,
            ts=utc_ago(120),
            agent="fake",
            kind="note",
            status="pending",
            sandbox="read-only",
            turn_dir="../outside",
            waiter_pid=dead_pid(),
        )
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, turn)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                actions = liveness.sweep(conn, self.project)
        finally:
            conn.close()
        self.assertEqual(actions, [])
        self.assertEqual(self.row(7).status, "pending")
        self.assertIn("outside", err.getvalue())

    def test_future_timestamp_without_pid_is_orphaned(self) -> None:
        """Review finding: a future ts must not keep an ownerless turn
        alive forever."""
        self.make_pending(waiter_pid=None, ts=utc_ago(-3600))
        actions = self.sweep()
        self.assertEqual([a for _, a in actions], ["orphaned"])

    def test_only_id_restricts_the_sweep_to_one_turn(self) -> None:
        """Round-3 finding: `xo wait` must not spend its deadline probing
        every stale turn; its sweep is scoped to the turn it watches."""
        self.make_pending(turn_id=1, waiter_pid=dead_pid())
        self.make_pending(turn_id=2, waiter_pid=dead_pid())
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                actions = liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()
        self.assertEqual([(t.id, a) for t, a in actions], [(1, "orphaned")])
        self.assertEqual(self.row(1).status, "orphaned")
        self.assertEqual(self.row(2).status, "pending")

    def test_identified_agent_that_survives_the_kill_is_reported(self) -> None:
        """Round-3 finding: a positively identified agent whose kill fails
        must not be silently buried under an `orphaned` marking."""
        bystander = subprocess.Popen(
            [PY, "-c", SLEEP_SCRIPT], stdout=subprocess.DEVNULL
        )
        try:
            self.make_pending(
                waiter_pid=dead_pid(),
                agent_pid=bystander.pid,
                agent_start=liveness.creation_time(bystander.pid),
            )
            err = io.StringIO()
            conn = db.connect(paths.ledger_path(self.project))
            try:
                with mock.patch.object(
                    liveness.spawn, "kill_tree", return_value=False
                ):
                    with contextlib.redirect_stderr(err):
                        actions = liveness.sweep(conn, self.project)
            finally:
                conn.close()
            self.assertEqual([a for _, a in actions], ["orphaned"])
            self.assertIn("could not be killed", err.getvalue())
            self.assertIsNone(bystander.poll())
        finally:
            bystander.kill()
            bystander.wait()

    def test_fresh_meta_ownership_beats_a_stale_row_snapshot(self) -> None:
        """Round-4 finding: a live waiter that published its identity to
        meta after the row was read must not be judged by the stale row --
        the sweep revalidates from disk and leaves the turn alone."""
        turn, turn_dir = self.make_pending(ts=utc_ago(120))  # row: ownerless
        turn.waiter_pid = os.getpid()
        turn.waiter_start = liveness.creation_time(os.getpid())
        meta.write(turn_dir, turn)  # disk: owned by this live process
        self.assertEqual(self.sweep(), [])
        self.assertEqual(self.row(1).status, "pending")

    def test_record_reports_lost_ownership_without_touching_meta(self) -> None:
        """Round-5 finding: a row that transitioned before `_record` means
        ownership is lost -- report it, dispatch must stop, meta untouched."""
        turn, turn_dir = self.make_pending()
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, moved)
            turn.agent_pid = 4242
            turn.agent_start = 987654321
            still_owner = waiter._record(conn, turn_dir, turn)
        finally:
            conn.close()
        self.assertFalse(still_owner)
        self.assertEqual(self.row(1).status, "orphaned")
        self.assertIsNone(meta.read(turn_dir).agent_pid)

    def test_record_restores_meta_when_the_cas_loses_the_race(self) -> None:
        """Round-5 finding: if the transition lands between `_record`'s
        pre-check and its locked CAS, the stale meta write is undone from
        the row's state and ownership is reported lost."""
        turn, turn_dir = self.make_pending()
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        conn = db.connect(paths.ledger_path(self.project))
        try:
            pending_row = db.get(conn, 1)
            # First read (pre-check) sees pending; the read inside the CAS
            # sees the transition.
            with mock.patch.object(
                waiter.db, "get", side_effect=[pending_row, moved]
            ):
                turn.agent_pid = 4242
                turn.agent_start = 987654321
                still_owner = waiter._record(conn, turn_dir, turn)
        finally:
            conn.close()
        self.assertFalse(still_owner)
        on_disk = meta.read(turn_dir)
        self.assertEqual(on_disk.status, "orphaned")
        # Round-10 finding: this assertion used to require agent_pid to be
        # None, which encoded the bug. The row that wins the CAS was read
        # BEFORE our identity landed, so writing it back verbatim erases
        # the identity of an agent this process launched and knows is
        # alive -- and the sweep will not kill an identity-less record.
        # Status comes from the row; identity comes from what we just
        # observed, into meta AND the row.
        self.assertEqual(on_disk.agent_pid, 4242)
        self.assertEqual(on_disk.agent_start, 987654321)
        row = self.row(1)
        self.assertEqual(row.status, "orphaned")
        self.assertEqual(row.agent_pid, 4242)
        self.assertEqual(row.agent_start, 987654321)

    def test_sweep_reconciles_an_orphaned_row_behind_a_pending_meta(self) -> None:
        """Round-5 finding: the crash remainder (meta pending over an
        orphaned row) must have an automatic recovery path -- the reconcile
        pass brings the row back to meta, and the pending pass then orphans
        the dead dispatch properly."""
        turn, turn_dir = self.make_pending(waiter_pid=dead_pid())
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, moved)  # the row moved on; meta still pending
            with contextlib.redirect_stderr(io.StringIO()):
                actions = liveness.sweep(conn, self.project)
        finally:
            conn.close()
        self.assertEqual([a for _, a in actions], ["recovered", "orphaned"])
        self.assertEqual(self.row(1).status, "orphaned")
        self.assertEqual(meta.read(turn_dir).status, "orphaned")

    def _orphan_both_stores(self, turn_dir, error=None):
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        if error is not None:
            moved.error = error
        meta.write(turn_dir, moved)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, moved)
        finally:
            conn.close()
        return moved

    def _execute_lost_ownership(self, script: str, timeout: float = 30,
                                adapter=None, no_identity: bool = False,
                                orphan_error=None, extra_patches=(),
                                meta_stays_pending: bool = False):
        """Run waiter.execute on a turn whose ownership is already lost,
        with kill_tree neutered; returns (returned_turn, proc, turn_dir).

        `orphan_error` is the text the sweep would have written with its
        transition; `extra_patches` are entered only around the execute
        call, so a patch on `meta.read` cannot disturb the setup above.
        `meta_stays_pending` reproduces `_record`'s pre-check path (and the
        sweep crash remainder): the row transitioned, meta on disk did
        not."""
        from xo.adapters.base import Spec

        turn, turn_dir = self.make_pending()
        self._orphan_both_stores(turn_dir, error=orphan_error)
        if meta_stays_pending:
            still_pending = meta.read(turn_dir)
            still_pending.status = "pending"
            still_pending.error = None
            meta.write(turn_dir, still_pending)
        adapter = adapter or FakeAdapter(script)
        spec = Spec(
            agent="fake", kind="note", sandbox="read-only",
            work_dir=Path(turn.work_dir), timeout=int(timeout),
            prompt_path=turn_dir / "prompt.md", turn_dir=turn_dir,
        )
        argv = adapter.build_command(spec, Path(PY))
        launched: list = []
        real_launch = waiter.spawn.launch

        def spying_launch(*a, **k):
            proc = real_launch(*a, **k)
            launched.append(proc)
            return proc

        patches = [
            mock.patch.object(waiter, "_record", return_value=False),
            mock.patch.object(waiter.spawn, "launch", side_effect=spying_launch),
            mock.patch.object(waiter.spawn, "kill_tree", return_value=False),
            mock.patch.object(waiter.spawn, "KILL_GRACE", 0.5),
        ]
        if no_identity:
            patches.append(mock.patch.object(waiter, "_identity", return_value=None))
        patches.extend(extra_patches)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.ExitStack() as stack:
                for p in patches:
                    stack.enter_context(p)
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                returned = waiter.execute(conn, turn_dir, turn, adapter, argv, timeout)
        finally:
            conn.close()
        return returned, launched[0], turn_dir

    def test_lost_ownership_completion_after_failed_kill_records_done(self) -> None:
        """Round-7 finding: an agent that survives the kill but completes
        within the dispatch budget must be recorded `done` -- the waiter
        still owns the Popen and waits for a definitive exit."""
        slow_success = (
            "import sys, time, pathlib; time.sleep(1.5); "
            "d = pathlib.Path(sys.argv[1]); "
            "(d / 'response.md').write_text('pong', encoding='utf-8'); "
            "print('{\"type\": \"thread.started\", \"thread_id\": \"t\"}'); "
            "print('{\"type\": \"turn.completed\", \"usage\": {}}')"
        )
        returned, proc, turn_dir = self._execute_lost_ownership(
            slow_success, timeout=30
        )
        self.assertIsNotNone(proc.poll())
        self.assertEqual(returned.status, "done")
        self.assertEqual(self.row(1).status, "done")

    def test_lost_ownership_survivor_without_identity_gets_honest_note(self) -> None:
        """Round-7 finding: with no recorded identity the sweep cannot
        safely retry; the note must say so instead of promising a retry."""
        returned, proc, turn_dir = self._execute_lost_ownership(
            SLEEP_SCRIPT, timeout=1, no_identity=True
        )
        try:
            self.assertEqual(returned.status, "orphaned")
            self.assertIn(
                "NO recorded identity",
                (turn_dir / "xo.log").read_text(encoding="utf-8"),
            )
        finally:
            proc.kill()
            proc.wait()

    def test_lost_ownership_parser_crash_keeps_the_terminal_state(self) -> None:
        """Round-7 finding: a parser exception in the lost-ownership path
        must not relabel the terminal state as `failed`."""

        class CrashingParser(FakeAdapter):
            def parse_result(self, turn_dir):
                raise RuntimeError("parser exploded")

        returned, proc, turn_dir = self._execute_lost_ownership(
            RESPONSE_SCRIPT, adapter=CrashingParser(RESPONSE_SCRIPT)
        )
        self.assertEqual(returned.status, "orphaned")
        self.assertEqual(self.row(1).status, "orphaned")
        self.assertIn(
            "ended without completing",
            (turn_dir / "xo.log").read_text(encoding="utf-8"),
        )

    def test_sweep_recovers_a_completed_run_recorded_as_orphaned(self) -> None:
        """Round-7 finding: a clean completion record on disk (raw.jsonl +
        response.md) outranks an orphan marking no matter who died when --
        the sweep finalizes the truth."""
        # agent="codex" so the sweep's completion recovery finds a real
        # adapter in the registry to parse the completion record with.
        turn, turn_dir = self.make_pending(
            agent="codex", agent_pid=dead_pid(), agent_start=12345
        )
        (turn_dir / "response.md").write_text("pong", encoding="utf-8")
        (turn_dir / "raw.jsonl").write_text(
            '{"type": "thread.started", "thread_id": "t-99"}\n'
            '{"type": "turn.completed", "usage": '
            '{"input_tokens": 3, "output_tokens": 1}}\n',
            encoding="utf-8",
        )
        self._orphan_both_stores(turn_dir)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                actions = liveness.sweep(conn, self.project)
        finally:
            conn.close()
        self.assertEqual([a for _, a in actions], ["completed"])
        row = self.row(1)
        self.assertEqual(row.status, "done")
        self.assertEqual(row.session_id, "t-99")
        self.assertEqual(meta.read(turn_dir).status, "done")
        self.assertIn("result recovered", err.getvalue())

    def test_completed_but_still_live_agent_is_killed_before_recovery(self) -> None:
        """Round-8 finding: completion recovery must not hide a live
        identified survivor behind a `done` row -- the kill retry runs
        first, and only then is the result recovered."""
        completes_then_hangs = (
            "import sys, time, pathlib; "
            "d = pathlib.Path(sys.argv[1]); "
            "(d / 'response.md').write_text('pong', encoding='utf-8'); "
            "print('{\"type\": \"thread.started\", \"thread_id\": \"t-h\"}'); "
            "print('{\"type\": \"turn.completed\", \"usage\": {}}'); "
            "sys.stdout.flush(); time.sleep(60)"
        )
        turn, turn_dir = self.make_pending(agent="codex")
        raw_handle = open(turn_dir / "raw.jsonl", "wb")
        try:
            proc = subprocess.Popen(
                [PY, "-c", completes_then_hangs, str(turn_dir)],
                stdout=raw_handle,
            )
        finally:
            raw_handle.close()
        try:
            # Wait for the COMPLETION RECORD, not just response.md -- the
            # child writes response.md first, and sweeping in that gap
            # would kill it before the evidence exists (round-9 note).
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    raw = (turn_dir / "raw.jsonl").read_text(encoding="utf-8")
                except OSError:
                    raw = ""
                if "turn.completed" in raw:
                    break
                time.sleep(0.1)
            self.assertIn("turn.completed", raw)
            self.assertIsNone(proc.poll())  # completed its run, still alive
            turn.agent_pid = proc.pid
            turn.agent_start = liveness.creation_time(proc.pid)
            meta.write(turn_dir, turn)
            self._orphan_both_stores(turn_dir)
            err = io.StringIO()
            conn = db.connect(paths.ledger_path(self.project))
            try:
                with contextlib.redirect_stderr(err):
                    actions = liveness.sweep(conn, self.project)
            finally:
                conn.close()
            self.assertEqual([a for _, a in actions], ["completed"])
            proc.wait(timeout=15)
            self.assertIsNotNone(proc.poll())  # killed before recovery
            self.assertEqual(self.row(1).status, "done")
            self.assertIn("killed the surviving agent", err.getvalue())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_lost_ownership_survivor_is_reported_and_retried_by_sweep(self) -> None:
        """Round-6 finding: a failed kill on lost ownership must persist
        the survivor's identity so the sweep retries, not claim success."""
        returned, proc, turn_dir = self._execute_lost_ownership(
            SLEEP_SCRIPT, timeout=1
        )
        try:
            self.assertEqual(returned.status, "orphaned")
            self.assertIsNone(proc.poll())  # genuinely survived
            on_disk = meta.read(turn_dir)
            self.assertEqual(on_disk.agent_pid, proc.pid)
            self.assertIsNotNone(on_disk.agent_start)
            self.assertIn(
                "may still be running",
                (turn_dir / "xo.log").read_text(encoding="utf-8"),
            )
            # The sweep's retry pass now has an identity to go after.
            err = io.StringIO()
            conn = db.connect(paths.ledger_path(self.project))
            try:
                with contextlib.redirect_stderr(err):
                    liveness.sweep(conn, self.project)
            finally:
                conn.close()
            proc.wait(timeout=15)
            self.assertIsNotNone(proc.poll())  # retried and killed
            self.assertIn("killed the surviving agent", err.getvalue())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()

    def test_lost_ownership_survivor_never_writes_pending_back(self) -> None:
        """Round-10 finding: on the survivor path a transient meta.read
        failure must not let `pending` be finalized over the terminal
        record. The identity is still recorded -- taken from the ledger
        row, which carries the status and the sweep's reason."""
        returned, proc, turn_dir = self._execute_lost_ownership(
            SLEEP_SCRIPT,
            timeout=1,
            orphan_error="waiter died; no agent identity recorded",
            extra_patches=[
                mock.patch.object(
                    waiter.meta, "read", side_effect=OSError("sharing violation")
                )
            ],
        )
        try:
            self.assertEqual(returned.status, "orphaned")
            on_disk = meta.read(turn_dir)
            row = self.row(1)
            self.assertEqual(on_disk.status, "orphaned")
            self.assertEqual(row.status, "orphaned")
            # The sweep's reason must survive the identity write.
            self.assertEqual(
                on_disk.error, "waiter died; no agent identity recorded"
            )
            self.assertEqual(row.error, "waiter died; no agent identity recorded")
            # ...and the survivor's identity is what the write was FOR.
            self.assertEqual(on_disk.agent_pid, proc.pid)
            self.assertEqual(row.agent_pid, proc.pid)
            self.assertIsNotNone(on_disk.agent_start)
        finally:
            proc.kill()
            proc.wait()

    def test_lost_ownership_survivor_takes_the_status_from_the_row(self) -> None:
        """Round-10 finding, no injected failure: on `_record`'s pre-check
        path meta on disk is untouched -- still `pending` -- so reading it
        and finalizing gives a terminal record back its in-flight status.
        The row is the store that carries the transition."""
        returned, proc, turn_dir = self._execute_lost_ownership(
            SLEEP_SCRIPT,
            timeout=1,
            orphan_error="waiter died; no agent identity recorded",
            meta_stays_pending=True,
        )
        try:
            self.assertEqual(returned.status, "orphaned")
            on_disk = meta.read(turn_dir)
            self.assertEqual(on_disk.status, "orphaned")
            self.assertEqual(self.row(1).status, "orphaned")
            self.assertEqual(
                on_disk.error, "waiter died; no agent identity recorded"
            )
            self.assertEqual(on_disk.agent_pid, proc.pid)
        finally:
            proc.kill()
            proc.wait()

    def test_lost_ownership_survivor_refuses_to_finalize_without_a_status(self) -> None:
        """Round-10 finding, second half: if neither store can be read the
        waiter has no terminal status to attach the identity to -- it must
        report the survivor by hand rather than invent one."""
        returned, proc, turn_dir = self._execute_lost_ownership(
            SLEEP_SCRIPT,
            timeout=1,
            orphan_error="waiter died; no agent identity recorded",
            extra_patches=[
                mock.patch.object(
                    waiter.meta, "read", side_effect=OSError("sharing violation")
                ),
                mock.patch.object(waiter.db, "get", return_value=None),
            ],
        )
        try:
            # Nothing was written: both stores keep the sweep's transition.
            self.assertEqual(meta.read(turn_dir).status, "orphaned")
            self.assertEqual(self.row(1).status, "orphaned")
            self.assertIsNone(meta.read(turn_dir).agent_pid)
            log = (turn_dir / "xo.log").read_text(encoding="utf-8")
            self.assertIn(str(proc.pid), log)
            self.assertIn("check it by hand", log)
        finally:
            proc.kill()
            proc.wait()

    def test_lost_ownership_completion_outranks_the_kills_exit_code(self) -> None:
        """Round-10 finding: this path just issued taskkill, so a non-zero
        exit says nothing about whether the agent finished. A complete
        record (clean parse + response.md) is `done` regardless -- which is
        the same conclusion liveness._recover_completed reaches later."""
        completes_then_fails = (
            "import sys, pathlib; "
            "d = pathlib.Path(sys.argv[1]); "
            "(d / 'response.md').write_text('pong', encoding='utf-8'); "
            "print('{\"type\": \"thread.started\", \"thread_id\": \"fake-thread\"}'); "
            "print('{\"type\": \"turn.completed\", "
            "\"usage\": {\"input_tokens\": 5, \"output_tokens\": 2}}'); "
            "sys.stdout.flush(); sys.exit(3)"
        )
        returned, proc, turn_dir = self._execute_lost_ownership(completes_then_fails)
        self.assertEqual(proc.poll(), 3)
        self.assertEqual(returned.status, "done")
        row = self.row(1)
        self.assertEqual(row.status, "done")
        self.assertEqual(row.exit_code, 3)
        self.assertEqual((row.input_tokens, row.output_tokens), (5, 2))
        self.assertEqual(row.session_id, "fake-thread")

    def test_lost_ownership_without_a_response_stays_orphaned(self) -> None:
        """The completion test's sibling gate: raw.jsonl parses clean, but
        an agent that wrote no response.md produced no answer, so there is
        nothing that outranks the sweep's transition."""
        clean_log_no_response = (
            "import sys; "
            "print('{\"type\": \"thread.started\", \"thread_id\": \"fake-thread\"}'); "
            "print('{\"type\": \"turn.completed\", "
            "\"usage\": {\"input_tokens\": 5, \"output_tokens\": 2}}'); "
            "sys.stdout.flush(); sys.exit(0)"
        )
        returned, proc, turn_dir = self._execute_lost_ownership(
            clean_log_no_response
        )
        self.assertIsNotNone(proc.poll())
        self.assertFalse((turn_dir / "response.md").exists())
        self.assertEqual(returned.status, "orphaned")
        self.assertEqual(meta.read(turn_dir).status, "orphaned")
        self.assertEqual(self.row(1).status, "orphaned")
        for name in ("xo.log", "stderr.log"):
            self.assertIn(
                "ended without completing",
                (turn_dir / name).read_text(encoding="utf-8"),
                name,
            )

    def test_lost_ownership_with_a_broken_parse_stays_orphaned(self) -> None:
        """The other sibling gate: response.md on its own is not a
        completion record -- a raw.jsonl the parser reports an error for
        (here: no `turn.completed` event) leaves the orphan marking
        standing."""
        response_without_completion = (
            "import sys, pathlib; "
            "d = pathlib.Path(sys.argv[1]); "
            "(d / 'response.md').write_text('pong', encoding='utf-8'); "
            "print('{\"type\": \"thread.started\", \"thread_id\": \"fake-thread\"}'); "
            "sys.stdout.flush(); sys.exit(0)"
        )
        returned, proc, turn_dir = self._execute_lost_ownership(
            response_without_completion
        )
        self.assertIsNotNone(proc.poll())
        self.assertTrue((turn_dir / "response.md").is_file())
        self.assertEqual(returned.status, "orphaned")
        self.assertEqual(meta.read(turn_dir).status, "orphaned")
        self.assertEqual(self.row(1).status, "orphaned")
        for name in ("xo.log", "stderr.log"):
            self.assertIn(
                "ended without completing",
                (turn_dir / name).read_text(encoding="utf-8"),
                name,
            )

    def test_lost_ownership_but_completed_run_records_the_truth(self) -> None:
        """Round-6 finding: an agent that completed its run despite the
        concurrent transition must not be recorded as orphaned."""
        returned, proc, turn_dir = self._execute_lost_ownership(RESPONSE_SCRIPT)
        self.assertEqual(returned.status, "done")
        self.assertEqual(self.row(1).status, "done")
        self.assertEqual(
            (turn_dir / "response.md").read_text(encoding="utf-8"), "pong"
        )
        self.assertIn(
            "completed despite",
            (turn_dir / "xo.log").read_text(encoding="utf-8"),
        )

    def test_waiter_aborts_when_the_turn_was_transitioned_before_start(self) -> None:
        turn, turn_dir = self.make_pending()
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, moved)
        finally:
            conn.close()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
            with contextlib.redirect_stderr(io.StringIO()):
                code = waiter.run(self.project, turn_dir, 30)
        self.assertEqual(code, 1)
        self.assertFalse((turn_dir / "raw.jsonl").exists())  # nothing launched

    def test_only_id_does_not_scan_all_pending_rows(self) -> None:
        """Round-4 residual: a scoped sweep must not materialize every
        pending row first."""
        self.make_pending(turn_id=1, waiter_pid=os.getpid())
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with mock.patch.object(
                liveness.db, "by_status", side_effect=AssertionError("scanned")
            ):
                with contextlib.redirect_stderr(io.StringIO()):
                    liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()

    def test_probe_failure_counts_as_alive(self) -> None:
        """Cannot prove dead -> do not orphan, do not kill."""
        self.make_pending(waiter_pid=dead_pid())
        with mock.patch.object(
            liveness, "creation_time", side_effect=liveness.ProbeFailed("hung")
        ):
            actions = self.sweep()
        self.assertEqual(actions, [])
        self.assertEqual(self.row(1).status, "pending")


class RecordDurability(ProjectCase):
    def test_record_lands_in_meta_even_when_the_ledger_stays_locked(self) -> None:
        """Round-3 finding: what a dispatch just learned (its pid, the
        agent's identity) must be durable in meta.json BEFORE the possibly
        contended ledger lock -- a hard kill while blocked on the row write
        must leave a sweep-killable record."""
        turn, turn_dir = self.make_pending()
        blocker = db.connect(paths.ledger_path(self.project))
        try:
            blocker.execute("BEGIN IMMEDIATE")
            conn = db.connect(paths.ledger_path(self.project))
            try:
                turn.agent_pid = 4242
                turn.agent_start = 987654321
                with mock.patch.object(waiter, "_FINALIZE_ATTEMPTS", 2), \
                        mock.patch.object(waiter, "_FINALIZE_BACKOFF", 0.05):
                    with self.assertRaises(Exception):
                        waiter._record(conn, turn_dir, turn)
            finally:
                conn.close()
        finally:
            blocker.rollback()
            blocker.close()
        on_disk = meta.read(turn_dir)
        self.assertEqual(on_disk.agent_pid, 4242)
        self.assertEqual(on_disk.agent_start, 987654321)


class BackgroundAsk(ProjectCase):
    def dispatch(self, **arg_over) -> tuple[int, str]:
        prompt_path = Path(self._tmp.name) / "prompt-in.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), sync=False, **arg_over)
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
            with contextlib.redirect_stdout(out):
                code = ask_cmd.run(args)
        return code, out.getvalue()

    def test_background_commits_pending_and_spawns_the_waiter(self) -> None:
        with mock.patch.object(ask_cmd, "_spawn_waiter", return_value=4242) as spy:
            code, out = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("turn 1: pending", out)
        self.assertIn("xo wait 1", out)
        row = self.row(1)
        # The parent wrote the pending record BEFORE the spawn and nothing
        # after it; pid ownership is the waiter's alone.
        self.assertEqual((row.status, row.waiter_pid), ("pending", None))
        spy.assert_called_once()

    def test_parent_never_overwrites_a_fast_waiter(self) -> None:
        """Review finding: a waiter that finalizes before `xo ask` returns
        must not have its result reverted to pending by the parent."""

        def finalize_like_a_fast_waiter(project, turn_dir, timeout):
            done = meta.read(turn_dir)
            done.status = "done"
            done.exit_code = 0
            meta.write(turn_dir, done)
            conn = db.connect(paths.ledger_path(project))
            try:
                db.upsert(conn, done)
            finally:
                conn.close()
            return 4242

        with mock.patch.object(
            ask_cmd, "_spawn_waiter", side_effect=finalize_like_a_fast_waiter
        ):
            code, _ = self.dispatch()
        self.assertEqual(code, 0)
        row = self.row(1)
        self.assertEqual((row.status, row.exit_code), ("done", 0))
        turn_dir = meta.resolve_turn_dir(self.project, row)
        self.assertEqual(meta.read(turn_dir).status, "done")

    def test_sync_dispatch_records_its_own_identity(self) -> None:
        """Review finding: a long --sync run must not look ownerless to the
        sweep; the ask process IS the waiter and records itself."""
        prompt_path = Path(self._tmp.name) / "prompt-sync.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), sync=True)
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
            with contextlib.redirect_stdout(io.StringIO()):
                code = ask_cmd.run(args)
        self.assertEqual(code, 0)
        row = self.row(1)
        self.assertEqual(row.waiter_pid, os.getpid())
        self.assertIsNotNone(row.waiter_start)
        # Round-2 finding: the sync path records the AGENT identity too, so
        # a hard-killed sync dispatch leaves an agent the sweep can kill.
        self.assertIsNotNone(row.agent_pid)
        self.assertIsNotNone(row.agent_start)

    def test_waiter_spawn_failure_is_a_failed_turn(self) -> None:
        with mock.patch.object(
            ask_cmd, "_spawn_waiter", side_effect=OSError("no python")
        ):
            code, out = self.dispatch()
        self.assertEqual(code, 1)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        turn_dir = meta.resolve_turn_dir(self.project, row)
        self.assertIn(
            "could not launch waiter",
            (turn_dir / "stderr.log").read_text(encoding="utf-8"),
        )

    def test_real_spawn_produces_a_live_detached_waiter(self) -> None:
        """The real _spawn_waiter, agent unknown to the child process, so the
        waiter starts, finalizes `failed`, and exits -- proving the detached
        spawn mechanics without any API spend."""
        _, turn_dir = self.make_pending(agent="ghost")
        pid = ask_cmd._spawn_waiter(self.project, turn_dir, 30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            if self.row(1).status != "pending":
                break
            time.sleep(0.2)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        self.assertEqual(row.waiter_pid, pid)
        self.assertTrue((turn_dir / "waiter.log").is_file())
        # Reap the detached child so the test process exits without a
        # ResourceWarning; the real CLI never waits, by design.
        for proc in ask_cmd._DETACHED:
            proc.wait(timeout=30)


class Wait(ProjectCase):
    def wait(self, turn_id: int, timeout=None) -> tuple[int, str]:
        args = argparse.Namespace(id=turn_id, timeout=timeout)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            with mock.patch.object(wait_cmd, "POLL_SECONDS", 0.05):
                code = wait_cmd.run(args)
        return code, out.getvalue()

    def test_returns_when_the_turn_completes(self) -> None:
        turn, turn_dir = self.make_pending(waiter_pid=os.getpid())

        def finish() -> None:
            time.sleep(0.3)
            turn.status = "done"
            meta.write(turn_dir, turn)
            conn = db.connect(paths.ledger_path(self.project))
            try:
                db.upsert(conn, turn)
            finally:
                conn.close()

        worker = threading.Thread(target=finish)
        worker.start()
        try:
            code, out = self.wait(1)
        finally:
            worker.join()
        self.assertEqual(code, 0)
        self.assertIn("turn 1: done", out)

    def test_dead_waiter_ends_the_wait_as_orphaned(self) -> None:
        self.make_pending(waiter_pid=dead_pid())
        code, out = self.wait(1)
        self.assertEqual(code, 1)
        self.assertIn("orphaned", out)

    def test_timeout_gives_up_but_leaves_the_turn_pending(self) -> None:
        self.make_pending(waiter_pid=os.getpid())
        code, out = self.wait(1, timeout=1)
        self.assertEqual(code, 1)
        self.assertIn("still pending", out)
        self.assertEqual(self.row(1).status, "pending")

    def test_unknown_turn_is_an_error(self) -> None:
        code, out = self.wait(99)
        self.assertEqual(code, 1)
        self.assertIn("no turn 99", out)

    def test_timeout_zero_checks_once_and_returns(self) -> None:
        """Review finding: --timeout 0 must bound the wait, not disable it."""
        self.make_pending(waiter_pid=os.getpid())
        start = time.monotonic()
        code, out = self.wait(1, timeout=0)
        self.assertEqual(code, 1)
        self.assertIn("still pending", out)
        self.assertLess(time.monotonic() - start, 5)

    def test_negative_timeout_is_bounded_too(self) -> None:
        self.make_pending(waiter_pid=os.getpid())
        start = time.monotonic()
        code, _ = self.wait(1, timeout=-7)
        self.assertEqual(code, 1)
        self.assertLess(time.monotonic() - start, 5)


if __name__ == "__main__":
    unittest.main()
