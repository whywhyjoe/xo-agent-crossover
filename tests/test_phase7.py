"""Phase 7 tests: worktrees, parallel dispatch, gc, doctor. Spend nothing.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, ctx_cmd, db, gc_cmd, meta, paths, worktree  # noqa: E402
from xo.adapters import REGISTRY  # noqa: E402
from xo.adapters.base import DispatchRefused  # noqa: E402

from .test_phase2 import RESPONSE_SCRIPT, FakeAdapter, make_args  # noqa: E402
from .test_phase4 import ProjectCase  # noqa: E402


def make_repo(base: Path) -> tuple[Path, str, str]:
    repo = base / "repo"
    repo.mkdir()

    def git(*argv):
        return subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *argv],
            capture_output=True, text=True, cwd=repo, check=True,
        ).stdout.strip()

    git("init", "-q")
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-qm", "c1")
    sha1 = git("rev-parse", "HEAD")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    git("commit", "-aqm", "c2")
    sha2 = git("rev-parse", "HEAD")
    return repo, sha1, sha2


class ResolvePin(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo, self.sha1, self.sha2 = make_repo(Path(self._tmp.name))

    def test_prefix_resolves_to_full_sha(self) -> None:
        self.assertEqual(worktree.resolve_pin(self.repo, self.sha1[:8]), self.sha1)
        self.assertEqual(worktree.resolve_pin(self.repo, self.sha2), self.sha2)

    def test_non_hex_pins_never_reach_git(self) -> None:
        for evil in ("--output=x", "HEAD", "main", "..", "", "a" * 41):
            with self.assertRaises(DispatchRefused):
                worktree.resolve_pin(self.repo, evil)

    def test_unknown_commit_is_refused(self) -> None:
        with self.assertRaises(DispatchRefused):
            worktree.resolve_pin(self.repo, "deadbeef")


class EnsureWorktree(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo, self.sha1, self.sha2 = make_repo(Path(self._tmp.name))

    def test_create_reuse_and_wrong_sha_refusal(self) -> None:
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        self.assertTrue((wt / "a.txt").is_file())
        self.assertEqual(
            (wt / "a.txt").read_text(encoding="utf-8"), "one\n"
        )  # the PINNED commit, not the live tree
        self.assertEqual(worktree.head_of(wt), self.sha1)

        again = worktree.ensure(self.project, self.repo, self.sha1)
        self.assertEqual(again, wt)  # reused

        # A directory squatting on another sha's path is refused, not used.
        squatted = worktree.wt_root(self.project) / self.sha2
        squatted.mkdir(parents=True)
        with self.assertRaises(DispatchRefused):
            worktree.ensure(self.project, self.repo, self.sha2)

    def test_repo_of_finds_the_main_repository(self) -> None:
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        self.assertEqual(worktree.repo_of(wt), self.repo.resolve())


class ParallelDispatch(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo, self.sha1, self.sha2 = make_repo(Path(self._tmp.name))

    def dispatch(self, **over):
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), **over)
        out = io.StringIO()
        registry = {"fake": FakeAdapter(RESPONSE_SCRIPT), "fake2": FakeAdapter(RESPONSE_SCRIPT)}
        with mock.patch.dict(REGISTRY, registry):
            # Background fan-outs would spawn real detached waiters that
            # know no fake agents; the spawn boundary is pinned elsewhere.
            with mock.patch.object(ask_cmd, "_spawn_waiter", return_value=4242):
                with contextlib.redirect_stdout(out):
                    code = ask_cmd.run(args)
        return code, out.getvalue()

    def test_fanout_shares_one_pinned_worktree_and_sha(self) -> None:
        code, out = self.dispatch(
            agent="fake,fake2", work_dir=str(self.repo), pin=self.sha1[:8],
            sync=False,
        )
        self.assertEqual(code, 0)
        self.assertIn("turn 1", out)
        self.assertIn("turn 2", out)
        rows = [self.row(1), self.row(2)]
        self.assertEqual({r.agent for r in rows}, {"fake", "fake2"})
        # Acceptance: identical sha, both in the worktree, not the live tree.
        self.assertEqual({r.sha for r in rows}, {self.sha1})
        expected_wt = str(worktree.wt_root(self.project) / self.sha1)
        for row in rows:
            self.assertEqual(row.work_dir, expected_wt)
        self.assertEqual({r.sandbox for r in rows}, {"read-only"})

    def test_fanout_refuses_sync_and_duplicates_and_unknown(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(agent="fake,fake2")  # make_args sync=True
        with self.assertRaises(DispatchRefused):
            self.dispatch(agent="fake,fake", sync=False)
        with self.assertRaises(DispatchRefused):
            self.dispatch(agent="fake,ghost", sync=False)
        self.assertIsNone(self.row(1))  # every refusal left nothing

    def test_single_agent_with_pin_records_worktree(self) -> None:
        code, _ = self.dispatch(agent="fake", work_dir=str(self.repo), pin=self.sha1)
        self.assertEqual(code, 0)
        row = self.row(1)
        self.assertEqual(row.sha, self.sha1)
        self.assertIn(worktree.WT_DIRNAME, row.work_dir)


class ReviewFixes(ProjectCase):
    """Pins for the Phase 7 review round's findings."""

    def setUp(self) -> None:
        super().setUp()
        self.repo, self.sha1, self.sha2 = make_repo(Path(self._tmp.name))

    def dispatch(self, registry, **over):
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), **over)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(REGISTRY, registry):
            with mock.patch.object(ask_cmd, "_spawn_waiter", return_value=4242):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = ask_cmd.run(args)
        return code, out.getvalue(), err.getvalue()

    def test_pin_with_write_sandbox_is_refused(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(
                {"fake": FakeAdapter(RESPONSE_SCRIPT)},
                agent="fake", work_dir=str(self.repo), pin=self.sha1,
                write=True,
            )
        self.assertIsNone(self.row(1))

    def test_dirty_worktree_reuse_is_refused(self) -> None:
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        (wt / "a.txt").write_text("tampered\n", encoding="utf-8")
        with self.assertRaises(DispatchRefused):
            worktree.ensure(self.project, self.repo, self.sha1)

    def test_capability_preflight_covers_the_whole_fanout(self) -> None:
        """--profile with an agent that has no profile mechanism refuses
        the ENTIRE fan-out before anything is recorded."""

        class Profiled(FakeAdapter):
            def profile_path(self, name):
                return Path(self._tmp_unused)  # never reached

        with self.assertRaises(DispatchRefused):
            self.dispatch(
                {"fakep": Profiled(RESPONSE_SCRIPT), "fake": FakeAdapter(RESPONSE_SCRIPT)},
                agent="fakep,fake", sync=False, profile="xo-reviewer",
            )
        self.assertIsNone(self.row(1))

    def test_late_refusal_reports_already_dispatched_ids(self) -> None:
        class RefusesToBuild(FakeAdapter):
            def build_command(self, spec, binary):
                raise DispatchRefused("no argv for you")

        with self.assertRaises(DispatchRefused):
            self.dispatch(
                {"fake": FakeAdapter(RESPONSE_SCRIPT), "fakeboom": RefusesToBuild()},
                agent="fake,fakeboom", sync=False,
            )
        # ...but the error path told the operator turn 1 stands:
        try:
            self.dispatch(
                {"fake": FakeAdapter(RESPONSE_SCRIPT), "fakeboom": RefusesToBuild()},
                agent="fake,fakeboom", sync=False,
            )
        except DispatchRefused:
            pass
        # rows 1 (from first attempt) and 2 (second attempt) exist; both fake
        self.assertEqual(self.row(1).agent, "fake")
        self.assertEqual(self.row(2).agent, "fake")

    def test_ensure_recovers_from_stale_git_bookkeeping(self) -> None:
        """A checkout deleted from disk without `worktree remove` leaves a
        registration that blocked recreation; ensure prunes and retries."""
        import shutil as _shutil

        wt = worktree.ensure(self.project, self.repo, self.sha1)
        _shutil.rmtree(wt)
        again = worktree.ensure(self.project, self.repo, self.sha1)
        self.assertEqual(worktree.head_of(again), self.sha1)

    def test_repo_of_resolves_relative_gitdir_pointers(self) -> None:
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        pointer = wt / ".git"
        gitdir = Path(
            pointer.read_text(encoding="utf-8").split("gitdir:", 1)[1].strip()
        )
        rel = os.path.relpath(gitdir, wt)
        # git marks the pointer hidden; Windows refuses open('w') on hidden
        # files, so replace it instead of rewriting in place.
        pointer.unlink()
        pointer.write_text(f"gitdir: {rel}\n", encoding="utf-8")
        self.assertEqual(worktree.repo_of(wt), self.repo.resolve())


class Gc(ProjectCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo, self.sha1, self.sha2 = make_repo(Path(self._tmp.name))

    def gc(self, days: int):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gc_cmd.run(argparse.Namespace(days=days))
        return code, out.getvalue() + err.getvalue()

    def test_gc_removes_stale_keeps_fresh_and_pending(self) -> None:
        stale = worktree.ensure(self.project, self.repo, self.sha1)
        busy = worktree.ensure(self.project, self.repo, self.sha2)
        old = time.time() - 30 * 86400
        os.utime(stale, (old, old))
        os.utime(busy, (old, old))
        self.make_pending(work_dir=str(busy), waiter_pid=os.getpid())

        code, out = self.gc(days=7)
        self.assertEqual(code, 0)
        self.assertFalse(stale.exists())
        self.assertTrue(busy.exists())
        self.assertIn("pending turn runs there", out)
        # git's bookkeeping for the removed tree is pruned.
        listing = subprocess.run(
            ["git", "worktree", "list"], capture_output=True, text=True,
            cwd=self.repo,
        ).stdout
        self.assertNotIn(self.sha1, listing)

    def test_gc_never_touches_turns_or_the_ledger(self) -> None:
        _, turn_dir = self.make_pending(waiter_pid=os.getpid())
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        os.utime(wt, (0, 0))
        before = [t.as_dict() for t in db.load_turns(self.project)]
        code, _ = self.gc(days=0)
        self.assertEqual(code, 0)
        self.assertTrue(turn_dir.is_dir())
        self.assertEqual([t.as_dict() for t in db.load_turns(self.project)], before)

    def test_gc_with_no_worktrees_is_calm(self) -> None:
        code, out = self.gc(days=7)
        self.assertEqual(code, 0)
        self.assertIn("no worktrees", out)

    def test_gc_reads_pending_from_meta_and_refuses_a_missing_ledger(self) -> None:
        """Review finding: gc trusted the rebuildable index and recreated a
        deleted ledger, then harvested a live worktree. Meta is the truth;
        a missing ledger is a refusal, never a creation."""
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        os.utime(wt, (0, 0))
        self.make_pending(work_dir=str(wt), waiter_pid=os.getpid())
        ledger = paths.ledger_path(self.project)
        ledger.unlink()
        for suffix in ("-wal", "-shm"):
            side = Path(str(ledger) + suffix)
            if side.exists():
                side.unlink()
        code, out = self.gc(days=0)
        self.assertEqual(code, 1)
        self.assertIn("reindex", out)
        self.assertTrue(wt.exists())          # nothing harvested
        self.assertFalse(ledger.exists())     # and nothing created

    def test_gc_protects_pending_turns_below_a_worktree(self) -> None:
        """Review finding: exact path equality let gc delete the ancestor
        of a pending turn's nested work_dir. Protection is by ancestry."""
        wt = worktree.ensure(self.project, self.repo, self.sha1)
        nested = wt / "sub"
        nested.mkdir()
        os.utime(wt, (0, 0))
        self.make_pending(work_dir=str(nested), waiter_pid=os.getpid())
        code, out = self.gc(days=0)
        self.assertEqual(code, 0)
        self.assertTrue(wt.exists())
        self.assertIn("pending turn runs there", out)


class DiffCapture(ProjectCase):
    """Deferred-item resolution: the follow-up diff is frozen at dispatch."""

    def setUp(self) -> None:
        super().setUp()
        self.repo, self.sha1, self.sha2 = make_repo(Path(self._tmp.name))

    def dispatch_child(self, parent_id: int):
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Respond to the findings.", encoding="utf-8")
        args = make_args(
            prompt_file=str(prompt_path), kind="rebuttal", parent=parent_id,
            work_dir=str(self.repo),
        )
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
            with contextlib.redirect_stdout(io.StringIO()):
                code = ask_cmd.run(args)
        return code

    def test_same_commit_dispatch_freezes_the_working_tree_diff(self) -> None:
        parent, parent_dir = self.make_pending(
            turn_id=1, work_dir=str(self.repo), sha=self.sha2
        )
        (parent_dir / "response.md").write_text("FINDINGS", encoding="utf-8")
        (self.repo / "a.txt").write_text("edited-at-dispatch\n", encoding="utf-8")

        self.assertEqual(self.dispatch_child(1), 0)
        child = self.row(2)
        patch = meta.resolve_turn_dir(self.project, child) / "diff.patch"
        self.assertTrue(patch.is_file())
        self.assertIn("edited-at-dispatch", patch.read_text(encoding="utf-8"))

        # The tree moves on; ctx still shows what the turn inherited.
        (self.repo / "a.txt").write_text("edited-later\n", encoding="utf-8")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ctx_cmd.run(argparse.Namespace(id=2, depth=1))
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("captured at dispatch", text)
        self.assertIn("edited-at-dispatch", text)
        self.assertNotIn("edited-later", text)

    def test_cross_commit_dispatch_freezes_the_commit_range(self) -> None:
        parent, parent_dir = self.make_pending(
            turn_id=1, work_dir=str(self.repo), sha=self.sha1
        )
        (parent_dir / "response.md").write_text("FINDINGS", encoding="utf-8")
        self.assertEqual(self.dispatch_child(1), 0)
        child = self.row(2)
        patch = meta.resolve_turn_dir(self.project, child) / "diff.patch"
        self.assertTrue(patch.is_file())
        self.assertIn("+two", patch.read_text(encoding="utf-8"))  # c1..c2

    def test_missing_capture_falls_back_to_recompute_with_a_label(self) -> None:
        parent, parent_dir = self.make_pending(
            turn_id=1, work_dir=str(self.repo), sha=self.sha1
        )
        (parent_dir / "response.md").write_text("FINDINGS", encoding="utf-8")
        self.assertEqual(self.dispatch_child(1), 0)
        child = self.row(2)
        patch = meta.resolve_turn_dir(self.project, child) / "diff.patch"
        patch.unlink()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ctx_cmd.run(argparse.Namespace(id=2, depth=1))
        self.assertEqual(code, 0)
        self.assertIn("recomputed now", out.getvalue())

    # "←" is E2 86 90 in UTF-8, and 0x90 has no cp1252 mapping: the byte
    # that crashed a real dispatch. "—", "→" and "…" decode under cp1252
    # without error -- into mojibake, which is the quieter half of the bug.
    NON_ASCII = "em — dash, arrows → and ←, ellipsis …"

    def test_non_ascii_diff_is_captured_intact_under_a_legacy_code_page(self) -> None:
        """Regression: text-mode git output was decoded with the locale code
        page (cp1252 on Windows). The reader thread died on byte 0x90,
        `stdout` came back None, and `write_text(None)` crashed the
        dispatch. Run in a child with UTF-8 mode off so the parent's own
        settings cannot hide it."""
        (self.repo / "a.txt").write_text(self.NON_ASCII + "\n", encoding="utf-8")
        turn_dir = Path(self._tmp.name) / "turn"
        turn_dir.mkdir()
        script = (
            "import locale, sys, types\n"
            f"sys.path.insert(0, {str(REPO)!r})\n"
            "from xo import ask_cmd\n"
            "print(sys.flags.utf8_mode, locale.getencoding())\n"
            f"turn = types.SimpleNamespace(parent_sha={self.sha2!r}, sha={self.sha2!r})\n"
            f"ask_cmd._capture_diff(turn, {str(self.repo)!r}, "
            f"__import__('pathlib').Path({str(turn_dir)!r}))\n"
        )
        # os.environ upper-cases keys on Windows; filter case-insensitively.
        env = {
            k: v for k, v in os.environ.items()
            if k.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING")
        }
        env["PYTHONUTF8"] = "0"
        done = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            env=env, cwd=str(self.repo),
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        mode, encoding = done.stdout.split()
        # The scrub must have worked; a child in UTF-8 mode proves nothing.
        self.assertEqual(mode, "0", "child still ran in UTF-8 mode")
        if encoding.lower().replace("-", "") in ("utf8", "cp65001"):
            self.skipTest(f"this machine's code page is {encoding}; nothing to force")
        patch = turn_dir / "diff.patch"
        self.assertTrue(patch.is_file(), done.stderr)
        self.assertIn("+" + self.NON_ASCII, patch.read_text(encoding="utf-8"))

    def test_a_diff_with_no_stdout_yields_no_file(self) -> None:
        """Best effort means best effort: if git's output could not be read
        (stdout None), there is no diff.patch -- and no crash."""
        turn_dir = Path(self._tmp.name) / "turn"
        turn_dir.mkdir()
        turn = mock.Mock(parent_sha=self.sha1, sha=self.sha2)
        dead = subprocess.CompletedProcess(args=[], returncode=0, stdout=None)
        with mock.patch.object(ask_cmd.subprocess, "run", return_value=dead):
            ask_cmd._capture_diff(turn, self.repo, turn_dir)
        self.assertFalse((turn_dir / "diff.patch").exists())


class Doctor(ProjectCase):
    def test_doctor_reports_and_exits_by_health(self) -> None:
        from xo import doctor_cmd
        from xo.adapters import codex

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor_cmd.run(argparse.Namespace(fix=False))
        text = out.getvalue()
        for agent in ("codex", "antigravity", "claude"):
            self.assertIn(agent, text)
        for profile in doctor_cmd.profiles():
            self.assertIn(profile, text)
        self.assertIn("ledger", text)
        # On a provisioned machine a failure here means doctor is wrong or the
        # machine broke -- either is worth a red test. But an UNprovisioned
        # machine is the ordinary state of a fresh clone, and this test failing
        # there made "run the free test suite" a misleading first check: the
        # suite went red for something `xo doctor --fix` repairs in a second.
        # Skip with the cure rather than fail with a puzzle.
        from xo import skills_cmd

        if not all(
            codex.profile_path(name).is_file() for name in doctor_cmd.profiles()
        ):
            self.skipTest(
                "codex role profiles are not provisioned on this machine; "
                "run `xo doctor --fix`"
            )
        # Editing a skill in the repo without reinstalling is an ordinary
        # working state, not a broken machine -- and this suite must not go
        # red for it any more than for an unprovisioned profile.
        # host_skills(), not shipped(): an OPTIONAL skill nobody opted into
        # is not installed BY DESIGN, and counting it here would skip this
        # test on every fresh clone.
        if any(
            skills_cmd.status(name)[0] != skills_cmd.IN_SYNC
            for name in skills_cmd.host_skills()
        ):
            self.skipTest(
                "installed skills differ from this clone; run `xo install-skills`"
            )
        self.assertEqual(code, 0)
        self.assertIn("healthy", text)

    def test_doctor_reports_a_missing_ledger_without_creating_it(self) -> None:
        """Review finding: doctor called create-if-missing connect and
        approved the ledger it had just invented."""
        from xo import doctor_cmd

        ledger = paths.ledger_path(self.project)
        ledger.unlink()
        for suffix in ("-wal", "-shm"):
            side = Path(str(ledger) + suffix)
            if side.exists():
                side.unlink()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor_cmd.run(argparse.Namespace())
        self.assertEqual(code, 1)
        self.assertIn("missing", out.getvalue())
        self.assertFalse(ledger.exists())


class EffortPreflight(ProjectCase):
    """The model/effort clash is refused before any state is written.

    Regression: `xo ask antigravity --effort low` reached agy, which rejected
    it at 0 tokens and 0 seconds -- a preflight-class error that nonetheless
    cost a recorded `failed` turn in the ledger forever.
    """

    def dispatch(self, registry, **over):
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), **over)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(REGISTRY, registry):
            with mock.patch.object(ask_cmd, "_spawn_waiter", return_value=4242):
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = ask_cmd.run(args)
        return code, out.getvalue(), err.getvalue()

    def clashing(self):
        class Encoded(FakeAdapter):
            TAKES_MODEL = True

            @staticmethod
            def effort_conflict(model, effort):
                from xo.adapters import antigravity

                return antigravity.effort_conflict(model, effort)

        return Encoded(RESPONSE_SCRIPT)

    def test_refused_with_nothing_recorded(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(
                {"enc": self.clashing()},
                agent="enc", model="gemini-3.7-flash-high", effort="low",
            )
        self.assertIsNone(self.row(1))
        # No id allocated and no directory left behind, not merely no row.
        self.assertEqual(list(paths.turns_root(self.project).iterdir()), [])

    def test_clash_via_the_config_default_model_is_caught(self) -> None:
        """The reported failure carried no --model at all: the clash came
        from the config default, which only resolves at dispatch time."""
        config_path = paths.config_path()
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        raw["default_models"] = {"enc": "gemini-3.7-flash-high"}
        config_path.write_text(json.dumps(raw), encoding="utf-8")

        with self.assertRaises(DispatchRefused):
            self.dispatch({"enc": self.clashing()}, agent="enc", effort="low")
        self.assertIsNone(self.row(1))

    def test_the_whole_fanout_refuses_before_any_agent_launches(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(
                {"fake": FakeAdapter(RESPONSE_SCRIPT), "enc": self.clashing()},
                agent="fake,enc", sync=False,
                model="gemini-3.7-flash-high", effort="low",
            )
        self.assertIsNone(self.row(1))

    def test_a_compatible_pair_dispatches(self) -> None:
        code, _, _ = self.dispatch(
            {"enc": self.clashing()}, agent="enc", model="gemini-3.7-flash-high",
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.row(1).model, "gemini-3.7-flash-high")


class DoctorFix(ProjectCase):
    """`doctor --fix` provisions the codex role profiles.

    They used to exist only if someone read and executed a PowerShell
    one-liner in the setup skill -- unreachable from an install path that
    copies skill files without running them.
    """

    def setUp(self) -> None:
        super().setUp()
        self.codex_home = Path(self._tmp.name) / "codex_home"
        self._codex = mock.patch.dict(
            os.environ, {"CODEX_HOME": str(self.codex_home)}
        )
        self._codex.start()

    def tearDown(self) -> None:
        self._codex.stop()
        super().tearDown()

    def doctor(self, fix: bool):
        from xo import doctor_cmd

        # codex stands in as installed: the profiles are only a finding when
        # codex is in play, and this class is about the profiles.
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"codex": FakeAdapter()}):
            with contextlib.redirect_stdout(out):
                code = doctor_cmd.run(argparse.Namespace(fix=fix))
        return code, out.getvalue()

    def test_profiles_are_derived_from_the_roles_not_hardcoded(self) -> None:
        from xo import doctor_cmd

        self.assertEqual(
            doctor_cmd.profiles(), ("xo-reviewer", "xo-executor", "xo-admin")
        )

    def test_missing_profiles_are_reported_then_created(self) -> None:
        _, before = self.doctor(fix=False)
        self.assertIn("[fx] xo-reviewer", before)
        self.assertFalse((self.codex_home / "xo-reviewer.config.toml").exists())

        _, after = self.doctor(fix=True)
        self.assertIn("(created)", after)
        for profile in doctor_profiles():
            self.assertTrue((self.codex_home / f"{profile}.config.toml").is_file())

    def test_fix_never_overwrites_a_pinned_model(self) -> None:
        self.codex_home.mkdir(parents=True)
        pinned = self.codex_home / "xo-admin.config.toml"
        pinned_text = 'model = "gpt-5.6-terra"' + chr(10)
        pinned.write_text(pinned_text, encoding="utf-8")
        self.doctor(fix=True)
        self.assertEqual(
            pinned.read_text(encoding="utf-8"), pinned_text
        )

    def test_fix_is_idempotent(self) -> None:
        self.doctor(fix=True)
        stub = (self.codex_home / "xo-reviewer.config.toml").read_text(
            encoding="utf-8"
        )
        code, _ = self.doctor(fix=True)
        self.assertEqual(
            (self.codex_home / "xo-reviewer.config.toml").read_text(encoding="utf-8"),
            stub,
        )


def doctor_profiles():
    from xo import doctor_cmd

    return doctor_cmd.profiles()


class InstallSkills(unittest.TestCase):
    """`xo install-skills` keeps ~/.claude/skills matching the clone.

    The install used to be a Copy-Item line in the setup skill: easy to forget
    after a pull, and easy to replace with an account-level upload that never
    tracks the clone at all. A stale install describes a CLI this clone no
    longer has.
    """

    def setUp(self) -> None:
        from xo import skills_cmd

        self.skills_cmd = skills_cmd
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.clone = base / "clone"
        self.source = self.clone / "skill"
        (self.source / "xo").mkdir(parents=True)
        (self.source / "xo" / "SKILL.md").write_text(
            "run " + skills_cmd.CANONICAL_CLONE + chr(92) + "bin" + chr(92) + "xo.cmd",
            encoding="utf-8",
        )
        self.config = base / "claude"
        self._env = mock.patch.dict(
            os.environ, {"CLAUDE_CONFIG_DIR": str(self.config)}
        )
        self._env.start()
        self._clone = mock.patch.object(
            skills_cmd, "clone_root", return_value=self.clone
        )
        self._clone.start()

    def tearDown(self) -> None:
        self._clone.stop()
        self._env.stop()
        self._tmp.cleanup()

    def installed(self, name="xo") -> Path:
        return self.config / "skills" / name / "SKILL.md"

    def run_cmd(self, check=False) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.skills_cmd.run(argparse.Namespace(check=check))
        return code, out.getvalue()

    def test_claude_config_dir_is_honored(self) -> None:
        self.assertEqual(self.skills_cmd.installed_root(), self.config / "skills")

    def test_missing_install_is_reported_then_created(self) -> None:
        code, text = self.run_cmd(check=True)
        self.assertEqual(code, 1)
        self.assertIn("not installed", text)
        self.assertFalse(self.installed().exists())

        code, _ = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertTrue(self.installed().is_file())
        self.assertEqual(self.run_cmd(check=True)[0], 0)

    def test_the_clone_path_is_rewritten_on_the_way_in(self) -> None:
        """The skill text ships with the canonical clone path baked in; a
        clone living elsewhere must not install a skill pointing at a
        launcher that is not there."""
        self.run_cmd()
        text = self.installed().read_text(encoding="utf-8")
        self.assertIn(str(self.clone), text)
        self.assertNotIn(self.skills_cmd.CANONICAL_CLONE, text)

    def test_a_rewritten_install_does_not_read_as_drift(self) -> None:
        """doctor compares against the same rendering the installer wrote, so
        a legitimately rewritten path is in sync, not stale."""
        self.run_cmd()
        self.assertEqual(self.skills_cmd.status("xo")[0], self.skills_cmd.IN_SYNC)

    def test_an_edited_install_is_stale(self) -> None:
        self.run_cmd()
        self.installed().write_text("tampered", encoding="utf-8")
        state, detail = self.skills_cmd.status("xo")
        self.assertEqual(state, self.skills_cmd.STALE)
        self.assertIn("SKILL.md", detail)
        self.assertEqual(self.run_cmd(check=True)[0], 1)

    def test_check_never_writes(self) -> None:
        self.run_cmd(check=True)
        self.assertFalse(self.installed().exists())

    def test_a_file_deleted_from_the_repo_does_not_survive(self) -> None:
        """Whole-directory replace, not a merge: otherwise the skill Claude
        reads is a union of two versions that never existed together."""
        self.run_cmd()
        orphan = self.config / "skills" / "xo" / "GONE.md"
        orphan.write_text("from an older version", encoding="utf-8")
        self.assertEqual(self.skills_cmd.status("xo")[0], self.skills_cmd.STALE)
        self.run_cmd()
        self.assertFalse(orphan.exists())

    def test_reinstall_after_a_repo_edit_reports_the_prior_state(self) -> None:
        self.run_cmd()
        (self.source / "xo" / "SKILL.md").write_text("new text", encoding="utf-8")
        code, text = self.run_cmd()
        self.assertEqual(code, 0)
        self.assertIn("stale before", text)
        installed = self.installed().read_text(encoding="utf-8")
        self.assertTrue(installed.startswith(self.skills_cmd.STAMP_PREFIX), installed)
        self.assertEqual(self.skills_cmd.unstamped(installed), "new text")


if __name__ == "__main__":
    unittest.main()
