"""Regression tests for the Phase 2 adversarial review (a510ec0..ca4b198).

Two critical, four high, two medium. Each test here reproduces one finding
against the pre-fix behavior and pins the fix. Where the review flagged a
verification gap -- candidate tests that mocked away the cwd search, timeout
coverage that only tried a successful kill, no coverage of show/status or of
invalid config -- these go through the real path instead of a stand-in.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from xo import ask_cmd, db, init_cmd, meta, paths, show_cmd, spawn, status_cmd  # noqa: E402
from xo.adapters import REGISTRY, codex  # noqa: E402
from xo.adapters.base import DispatchRefused, Result, Spec  # noqa: E402
from test_phase2 import FakeAdapter, make_args, SLEEP_SCRIPT  # noqa: E402

PY = sys.executable


# --- C1 ------------------------------------------------------------------
class CwdExecutableSearch(unittest.TestCase):
    """A codex.cmd sitting in an untrusted repo must never be a candidate.

    Real filesystem, real PATH, real cwd -- the review's point was that a test
    which mocks `spawn.candidates` cannot see Windows' implicit current-
    directory search, so this one mocks nothing.

    It also scrubs `NoDefaultCurrentDirectoryInExePath` from the environment,
    which is the whole reason this class exists in its present form. Windows
    only skips the cwd search when that variable is set; nothing on a stock
    box sets it, but some developer shells do -- and under one of those, an
    implementation that searched cwd passed every test here. The suite was
    certifying a guarantee it never checked. `setUp` now puts the process in
    the hostile configuration an operator actually runs in, and
    `test_the_hostile_configuration_is_actually_in_effect` fails loudly if a
    future runtime makes that scrub a no-op.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.evil = Path(self._tmp.name) / "untrusted_repo"
        self.evil.mkdir()
        (self.evil / "codex.cmd").write_text("@echo pwned 9.9.9", encoding="utf-8")
        self.empty = Path(self._tmp.name) / "empty_bin"
        self.empty.mkdir()
        self._cwd = os.getcwd()
        self._path = os.environ.get("PATH", "")
        self._pathext = os.environ.get("PATHEXT")
        # Deleting it through os.environ reaches the real Win32 environment
        # block, which is what NeedCurrentDirectoryForExePath reads.
        self._nodefault = os.environ.pop("NoDefaultCurrentDirectoryInExePath", None)
        os.chdir(self.evil)

    def tearDown(self) -> None:
        os.chdir(self._cwd)
        os.environ["PATH"] = self._path
        if self._pathext is None:
            os.environ.pop("PATHEXT", None)
        else:
            os.environ["PATHEXT"] = self._pathext
        if self._nodefault is not None:
            os.environ["NoDefaultCurrentDirectoryInExePath"] = self._nodefault
        self._tmp.cleanup()

    def test_the_hostile_configuration_is_actually_in_effect(self) -> None:
        # Guard for the tests below: if Windows is not asking for the cwd
        # search, they cannot prove xo declines it, and a regression to
        # shutil.which would sail through green.
        if sys.platform != "win32":
            self.skipTest("cwd search is a Windows behavior")
        import _winapi

        self.assertTrue(
            _winapi.NeedCurrentDirectoryForExePath("codex"),
            "the cwd search is disabled in this environment, so the tests "
            "below are vacuous -- scrubbing the env var no longer works",
        )
        # And the stdlib really would hand back the planted shim here.
        import shutil

        self.assertIsNotNone(shutil.which("codex", path=str(self.empty)))

    def test_cwd_local_shim_is_not_resolved(self) -> None:
        os.environ["PATH"] = str(self.empty)
        self.assertEqual(spawn.candidates("codex"), [])
        self.assertIsNone(spawn.resolve("codex"))

    def test_relative_path_entry_does_not_reach_cwd(self) -> None:
        # "." on PATH is the same hole by another door.
        os.environ["PATH"] = os.pathsep.join([".", str(self.empty)])
        self.assertEqual(spawn.candidates("codex"), [])

    def test_empty_path_component_does_not_reach_cwd(self) -> None:
        # A trailing or doubled separator leaves an empty entry, which cmd.exe
        # reads as the current directory.
        os.environ["PATH"] = os.pathsep.join(["", str(self.empty), ""])
        self.assertEqual(spawn.candidates("codex"), [])

    def test_absolute_path_entry_still_works(self) -> None:
        # The safe case must keep working: a directory the user put on PATH by
        # absolute path resolves normally.
        os.environ["PATH"] = str(self.evil)
        found = spawn.candidates("codex")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].parent, self.evil.resolve())

    def test_path_order_is_preserved_across_directories(self) -> None:
        first = Path(self._tmp.name) / "first bin"  # a space, on purpose
        second = Path(self._tmp.name) / "second_bin"
        for directory in (first, second):
            directory.mkdir()
            (directory / "codex.cmd").write_text("@echo hi", encoding="utf-8")
        os.environ["PATH"] = os.pathsep.join([str(first), str(second)])
        self.assertEqual(
            [p.parent for p in spawn.candidates("codex")],
            [first.resolve(), second.resolve()],
        )
        self.assertEqual(spawn.resolve("codex").parent, first.resolve())

    def test_pathext_order_decides_within_one_directory(self) -> None:
        # Two spellings in one directory: cmd.exe would launch the .EXE, so
        # that is the one candidate this directory contributes.
        bin_dir = Path(self._tmp.name) / "both"
        bin_dir.mkdir()
        (bin_dir / "codex.cmd").write_text("@echo shim", encoding="utf-8")
        (bin_dir / "codex.exe").write_bytes(b"MZ")
        os.environ["PATHEXT"] = ".EXE;.CMD"
        os.environ["PATH"] = str(bin_dir)
        self.assertEqual(
            spawn.candidates("codex"), [(bin_dir / "codex.exe").resolve()]
        )
        os.environ["PATHEXT"] = ".CMD;.EXE"
        self.assertEqual(
            spawn.candidates("codex"), [(bin_dir / "codex.cmd").resolve()]
        )

    def test_repeated_path_entry_is_not_listed_twice(self) -> None:
        os.environ["PATH"] = os.pathsep.join([str(self.evil), str(self.evil)])
        self.assertEqual(len(spawn.candidates("codex")), 1)

    def test_a_directory_named_like_the_program_is_not_a_candidate(self) -> None:
        bin_dir = Path(self._tmp.name) / "trap"
        bin_dir.mkdir()
        (bin_dir / "codex.exe").mkdir()  # a directory, not a program
        os.environ["PATH"] = str(bin_dir)
        self.assertEqual(spawn.candidates("codex"), [])

    def test_a_broken_earlier_install_does_not_hide_a_later_one(self) -> None:
        # candidates() is existence-only by contract; the adapters probe each
        # one with --version. Both must be offered, in PATH order, or the
        # "later working install wins" path upstream has nothing to choose.
        broken = Path(self._tmp.name) / "broken_bin"
        working = Path(self._tmp.name) / "working_bin"
        for directory in (broken, working):
            directory.mkdir()
            (directory / "codex.cmd").write_text("@echo hi", encoding="utf-8")
        os.environ["PATH"] = os.pathsep.join([str(broken), str(working)])
        self.assertEqual(
            [p.parent for p in spawn.candidates("codex")],
            [broken.resolve(), working.resolve()],
        )


class AskReviewBase(unittest.TestCase):
    """Shared XO_HOME-in-temp harness for the ask-flow findings."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"XO_HOME": str(Path(self._tmp.name) / "xo_home")}
        )
        self._env.start()
        with contextlib.redirect_stdout(io.StringIO()):
            init_cmd.run()
        self.project = paths.project_dir()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def dispatch(self, adapter=None, **arg_over) -> tuple[int, str]:
        prompt = arg_over.pop("prompt", "Say only the word pong.")
        prompt_path = Path(self._tmp.name) / "prompt-in.md"
        prompt_path.write_text(prompt, encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), **arg_over)
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"fake": adapter or FakeAdapter()}):
            with contextlib.redirect_stdout(out):
                code = ask_cmd.run(args)
        return code, out.getvalue()

    def rows(self):
        conn = db.connect(paths.ledger_path(self.project))
        try:
            return db.recent(conn, 100)
        finally:
            conn.close()

    def turn_dirs(self):
        root = paths.turns_root(self.project)
        return sorted(p.name for p in root.iterdir()) if root.is_dir() else []


# --- C2 ------------------------------------------------------------------
class LedgerDeletionAllocation(AskReviewBase):
    def test_ask_after_ledger_deletion_does_not_reuse_an_id(self) -> None:
        code, _ = self.dispatch()
        self.assertEqual(code, 0)
        for f in self.project.glob("ledger.db*"):
            f.unlink()

        # A different kind => a different directory name, so the id collision
        # is not caught by mkdir(exist_ok=False). Allocation itself must see
        # the id already on disk.
        code, out = self.dispatch(kind="review")
        self.assertEqual(code, 0)
        self.assertIn("turn 2", out)

        ids = []
        for d in self.turn_dirs():
            payload = json.loads(
                (paths.turns_root(self.project) / d / "meta.json").read_text(
                    encoding="utf-8"
                )
            )
            ids.append(payload["id"])
        self.assertEqual(sorted(ids), [1, 2], "a deleted ledger must not mint a dup id")


# --- H1 ------------------------------------------------------------------
class RefusingAdapter(FakeAdapter):
    def build_command(self, spec: Spec, binary: Path) -> list[str]:
        raise DispatchRefused("adapter rejects this spec")


class LateRefusalLeavesNothing(AskReviewBase):
    def test_build_command_refusal_writes_no_state(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(adapter=RefusingAdapter())
        self.assertEqual(self.rows(), [], "a build-time refusal must not write a row")
        self.assertEqual(self.turn_dirs(), [], "...nor a turn directory")

    def test_refusal_does_not_consume_an_id(self) -> None:
        self.dispatch()
        with self.assertRaises(DispatchRefused):
            self.dispatch(adapter=RefusingAdapter())
        code, out = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("turn 2", out, "the refused dispatch must not burn id 2")


# --- H2 ------------------------------------------------------------------
class VanishedBinaryAdapter(FakeAdapter):
    def build_command(self, spec: Spec, binary: Path) -> list[str]:
        return [str(Path(spec.turn_dir) / "does-not-exist.exe")]


class CrashingParserAdapter(FakeAdapter):
    def parse_result(self, turn_dir: Path) -> Result:
        raise RuntimeError("parser exploded")


class PostCommitFailureFinalizes(AskReviewBase):
    def test_launch_failure_marks_failed_not_pending(self) -> None:
        code, _ = self.dispatch(adapter=VanishedBinaryAdapter())
        self.assertEqual(code, 1)
        [row] = self.rows()
        self.assertEqual(row.status, "failed", "a dispatch that could not launch is failed")
        self.assertNotEqual(row.status, "pending")

    def test_parser_failure_marks_failed_not_pending(self) -> None:
        code, _ = self.dispatch(adapter=CrashingParserAdapter())
        self.assertEqual(code, 1)
        [row] = self.rows()
        self.assertEqual(row.status, "failed")

    def test_failed_turn_keeps_a_diagnostic(self) -> None:
        self.dispatch(adapter=VanishedBinaryAdapter())
        [row] = self.rows()
        stderr = (
            meta.resolve_turn_dir(self.project, row) / "stderr.log"
        ).read_text(encoding="utf-8")
        self.assertIn("[xo]", stderr)


# --- H3 ------------------------------------------------------------------
class InterruptKillsAndFinalizes(AskReviewBase):
    def test_keyboard_interrupt_finalizes_then_propagates(self) -> None:
        def interrupt(proc, timeout):
            # Mirror the real wait_and_reap contract: the tree dies before
            # the interrupt propagates (and the temp dir stays deletable).
            proc.kill()
            proc.wait()
            raise KeyboardInterrupt

        # The sync dispatch waits in spawn.wait_and_reap (via the shared
        # waiter.execute tail); the interrupt lands there.
        with mock.patch.object(spawn, "wait_and_reap", side_effect=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.dispatch()
        [row] = self.rows()
        self.assertEqual(row.status, "failed", "an interrupted turn must not stay pending")


# --- H4 ------------------------------------------------------------------
class FailedKillIsBounded(unittest.TestCase):
    """A kill that does not terminate the process must not hang run_sync."""

    def test_run_sync_returns_promptly_when_kill_fails(self) -> None:
        import subprocess

        # The child really survives: taskkill is reported as failed and the
        # direct-kill fallback is neutered too. The Popen is captured so the
        # test can reap the child itself before the object is collected --
        # a survivor left to the garbage collector is a ResourceWarning.
        launched: list[subprocess.Popen] = []
        real_launch = spawn.launch

        def capturing_launch(*args, **kwargs):
            proc = real_launch(*args, **kwargs)
            launched.append(proc)
            return proc

        # ignore_cleanup_errors: the surviving child holds raw.jsonl open until
        # we reap it below; on Windows the handle can outlive the kill briefly.
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            turn_dir = Path(tmp)
            argv = [PY, "-c", SLEEP_SCRIPT]  # sleeps 60s; never exits on its own
            try:
                with mock.patch.object(spawn, "kill_tree", return_value=False), \
                     mock.patch.object(subprocess.Popen, "kill", lambda self: None), \
                     mock.patch.object(spawn, "launch", side_effect=capturing_launch), \
                     mock.patch.object(spawn, "KILL_GRACE", 2.0):
                    start = time.monotonic()
                    exit_code, timed_out, termination = spawn.run_sync(
                        argv, turn_dir, turn_dir, None, timeout=1.0
                    )
                    elapsed = time.monotonic() - start
                self.assertTrue(timed_out)
                self.assertIsNone(exit_code)
                self.assertEqual(termination.verdict, "survived")
                # timeout (1) + two bounded graces (2 + 2). A regression to an
                # unbounded wait would sit here for the full 60s sleep.
                self.assertLess(
                    elapsed, 20.0, "run_sync waited unbounded after a failed kill"
                )
            finally:
                for proc in launched:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                    )
                    proc.wait(timeout=10)
                time.sleep(0.3)  # let the OS release the inherited file handles


# --- M1 ------------------------------------------------------------------
class ConfigDefaultsValidated(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(
            os.environ, {"XO_HOME": str(Path(self._tmp.name) / "xo_home")}
        )
        self._env.start()
        paths.xo_home().mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def write_config(self, obj) -> None:
        paths.config_path().write_text(json.dumps(obj), encoding="utf-8")

    def test_bogus_sandbox_falls_back(self) -> None:
        from xo.config import defaults

        self.write_config({"default_sandbox": "bogus", "default_timeout": 900})
        self.assertEqual(defaults()["default_sandbox"], "read-only")

    def test_bad_timeout_falls_back(self) -> None:
        from xo.config import defaults

        for bad in (-5, 0, True, "900", 1.5):
            with self.subTest(bad=bad):
                self.write_config({"default_timeout": bad})
                self.assertEqual(defaults()["default_timeout"], 900)

    def test_non_object_config_falls_back(self) -> None:
        from xo.config import defaults

        self.write_config([1, 2, 3])
        self.assertEqual(defaults()["default_sandbox"], "read-only")

    def test_parser_never_carries_the_bogus_value(self) -> None:
        # Since Phase 6, --sandbox defaults to None (roles sit between the
        # flag and the config default); resolution happens in ask through
        # xo.config.defaults, which is what must never emit the bogus value.
        from xo.__main__ import build_parser
        from xo.config import defaults

        self.write_config({"default_sandbox": "bogus"})
        args = build_parser().parse_args(["ask", "codex"])
        self.assertIsNone(args.sandbox)
        self.assertIn(defaults()["default_sandbox"], meta.SANDBOXES)


# --- M2 ------------------------------------------------------------------
class ShowTrustsNoIndexPath(AskReviewBase):
    def craft_row(self, **over) -> None:
        base = dict(
            id=1, ts=meta.utc_now(), agent="codex", kind="note",
            status="done", sandbox="read-only", turn_dir="turns/0001-codex-note",
        )
        base.update(over)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, meta.Turn(**base))
        finally:
            conn.close()

    def show(self, turn_id: int, want_meta: bool = False) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        args = make_args()
        args.id = turn_id
        args.meta = want_meta
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = show_cmd.run(args)
        return code, out.getvalue() + err.getvalue()

    def test_turn_dir_escaping_the_tree_is_refused(self) -> None:
        self.craft_row(id=5, turn_dir="../../../leak")
        code, text = self.show(5)
        self.assertEqual(code, 1)
        self.assertIn("outside", text)

    def test_row_pointing_at_another_turns_dir_is_refused(self) -> None:
        self.dispatch()  # real turn 1 on disk
        self.craft_row(id=99, turn_dir="turns/0001-fake-note")
        code, text = self.show(99)
        self.assertEqual(code, 1)
        self.assertIn("reindex", text.lower())

    def test_ordinary_show_still_works(self) -> None:
        self.dispatch()
        [row] = self.rows()
        code, text = self.show(row.id)
        self.assertEqual(code, 0)
        self.assertEqual(text, "pong")

    def test_show_meta_still_works(self) -> None:
        self.dispatch()
        [row] = self.rows()
        code, text = self.show(row.id, want_meta=True)
        self.assertEqual(code, 0)
        self.assertIn('"status": "done"', text)


# --- coverage the review said was missing: status, unresolvable known agent
class StatusCommand(AskReviewBase):
    def status(self) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status_cmd.run(make_args())
        return out.getvalue()

    def test_empty_project(self) -> None:
        self.assertIn("no turns yet", self.status())

    def test_lists_a_dispatched_turn(self) -> None:
        self.dispatch()
        text = self.status()
        self.assertIn("done", text)
        self.assertIn("codex" if False else "fake", text)

    # --- the cache split -------------------------------------------------
    # `input_tokens` is everything submitted; `cached_input_tokens` is the
    # part the vendor served from its prompt cache. A 2.8M total reads as an
    # alarm when only ~150k of it was fresh, so the row prints both. Fresh
    # is computed here at display time and never stored. Raw integers, as
    # before: status is meant to be greppable.

    def craft_row(self, **over) -> None:
        base = dict(
            id=1, ts=meta.utc_now(), agent="codex", kind="note",
            status="done", sandbox="read-only", turn_dir="turns/0001-codex-note",
        )
        base.update(over)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, meta.Turn(**base))
        finally:
            conn.close()

    def test_a_reported_split_prints_the_fresh_figure(self) -> None:
        self.craft_row(
            input_tokens=2797412, output_tokens=22232,
            cached_input_tokens=2644864,
        )
        text = self.status()
        self.assertIn("2797412 (152548 fresh)/22232", text)
        self.assertIn("in (fresh)/out", text)  # the header says what it is

    def row(self) -> str:
        """The turn's line, not the header -- the header itself says
        "in (fresh)/out", so "no fresh figure" has to be asserted about
        the row."""
        return self.status().splitlines()[1]

    def test_no_split_reported_prints_the_old_form(self) -> None:
        """antigravity reports no split, and records predate the field.
        None is not zero: nothing may be claimed as fresh."""
        self.craft_row(input_tokens=33697, output_tokens=4)
        row = self.row()
        self.assertIn("33697/4", row)
        self.assertNotIn("fresh", row)

    def test_a_cached_value_above_the_input_prints_the_old_form(self) -> None:
        """A corrupt record must not produce a negative "fresh"."""
        self.craft_row(input_tokens=100, output_tokens=7, cached_input_tokens=900)
        row = self.row()
        self.assertIn("100/7", row)
        self.assertNotIn("-800", row)
        self.assertNotIn("fresh", row)

    def test_a_fully_cached_turn_reports_zero_fresh(self) -> None:
        self.craft_row(input_tokens=100, output_tokens=7, cached_input_tokens=100)
        self.assertIn("100 (0 fresh)/7", self.status())


class UnresolvableKnownAgent(AskReviewBase):
    """PLAN acceptance 2 names 'an unresolvable agent' -- codex known but its
    binary does not resolve, which the earlier live run substituted with an
    unknown registry name. That returns before the resolver even runs, so it
    proved nothing about locate(). This drives the real path."""

    def test_known_agent_that_does_not_resolve_is_refused_cleanly(self) -> None:
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("hello", encoding="utf-8")
        args = make_args(agent="codex", prompt_file=str(prompt_path))
        with mock.patch.object(spawn, "candidates", return_value=[]):
            with self.assertRaises(DispatchRefused) as ctx:
                ask_cmd.run(args)
        self.assertIn("not found", str(ctx.exception).lower())
        self.assertEqual(self.rows(), [])
        self.assertEqual(self.turn_dirs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
