"""Model/author identity recording: the exchange's two names.

`model` says who answered (dispatched, config-resolved for codex, or
vendor-reported for claude); `author` says who asked (`--from`, XO_AUTHOR,
or the CLAUDECODE marker). Both are best-effort enrichment: nothing here
may ever refuse a dispatch or overwrite an operator-supplied value.
"""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, db, liveness, meta, paths, waiter  # noqa: E402
from xo.__main__ import build_parser  # noqa: E402
from xo.adapters import REGISTRY, claude, codex  # noqa: E402

from .test_phase2 import FakeAdapter  # noqa: E402
from .test_phase4 import ProjectCase, dead_pid  # noqa: E402


class ClaudeModelFromUsage(unittest.TestCase):
    def test_picks_the_model_with_most_output(self) -> None:
        usage = {
            "claude-haiku-4-5": {"outputTokens": 12, "canonicalModel": "claude-haiku-4-5"},
            "claude-opus-5[1m]": {"outputTokens": 22253, "canonicalModel": "claude-opus-5"},
        }
        self.assertEqual(claude._model_from_usage(usage), "claude-opus-5")

    def test_falls_back_to_key_without_canonical(self) -> None:
        self.assertEqual(
            claude._model_from_usage({"gemini-3.1-pro-high": {"outputTokens": 5}}),
            "gemini-3.1-pro-high",
        )

    def test_tolerates_junk(self) -> None:
        self.assertIsNone(claude._model_from_usage(None))
        self.assertIsNone(claude._model_from_usage({}))
        self.assertIsNone(claude._model_from_usage("not a dict"))
        # Malformed stats still yield the name -- the run itself was fine.
        self.assertEqual(
            claude._model_from_usage({"m": "not stats"}), "m"
        )


class CodexResolvedModel(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = self._tmp.name
        self.home = Path(self._tmp.name)

    def tearDown(self) -> None:
        if self._prev is None:
            os.environ.pop("CODEX_HOME", None)
        else:
            os.environ["CODEX_HOME"] = self._prev
        self._tmp.cleanup()

    def test_profile_wins_base_fills(self) -> None:
        (self.home / "config.toml").write_text(
            'model = "gpt-5.6-sol"\nmodel_reasoning_effort = "high"\n',
            encoding="utf-8",
        )
        (self.home / "xo-admin.config.toml").write_text(
            'model = "gpt-5.6-terra"\n', encoding="utf-8"
        )
        self.assertEqual(codex.resolved_model("xo-admin"), ("gpt-5.6-terra", "high"))
        self.assertEqual(codex.resolved_model(None), ("gpt-5.6-sol", "high"))

    def test_missing_or_bad_config_yields_none(self) -> None:
        self.assertEqual(codex.resolved_model(None), (None, None))
        (self.home / "config.toml").write_text("not = valid = toml", encoding="utf-8")
        self.assertEqual(codex.resolved_model("ghost"), (None, None))


class WaiterRebuildWithRecordedModel(unittest.TestCase):
    def test_codex_spec_never_carries_the_recorded_model(self) -> None:
        """Regression: the config-resolved model is RECORDED on the turn but
        was never a command-line flag; the waiter's rebuild must not feed it
        back. Found live 2026-08-30, when codex refused `-m`: every background
        codex dispatch failed its own rebuild. Since codex takes `-m` it would
        instead silently override the profile the value came from.
        tests/test_model_flags.py::WaiterRebuild runs the whole path."""
        with tempfile.TemporaryDirectory() as tmp:
            turn = SimpleNamespace(agent="codex", model="gpt-5.6-sol", effort="high")
            self.assertEqual(waiter._passed_flags(Path(tmp), turn), (None, None))


class DefaultModels(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev = os.environ.get("XO_HOME")
        os.environ["XO_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._prev is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev
        self._tmp.cleanup()

    def _write_config(self, payload: dict) -> None:
        import json

        from xo import paths

        paths.config_path().parent.mkdir(parents=True, exist_ok=True)
        paths.config_path().write_text(json.dumps(payload), encoding="utf-8")

    def test_builtin_ships_antigravity_only(self) -> None:
        from xo import config

        models = config.defaults()["default_models"]
        self.assertEqual(models, {"antigravity": "gemini-3.7-flash-high"})

    def test_operator_can_override_add_and_clear(self) -> None:
        from xo import config

        self._write_config(
            {"default_models": {"antigravity": "gemini-3.1-pro-high",
                                "claude": "claude-opus-5"}}
        )
        models = config.defaults()["default_models"]
        self.assertEqual(models["antigravity"], "gemini-3.1-pro-high")
        self.assertEqual(models["claude"], "claude-opus-5")

        self._write_config({"default_models": {"antigravity": ""}})
        self.assertEqual(config.defaults()["default_models"], {})

    def test_junk_is_ignored(self) -> None:
        from xo import config

        self._write_config({"default_models": {"antigravity": 7}})
        self.assertEqual(
            config.defaults()["default_models"],
            {"antigravity": "gemini-3.7-flash-high"},
        )
        self._write_config({"default_models": "not a dict"})
        self.assertEqual(
            config.defaults()["default_models"],
            {"antigravity": "gemini-3.7-flash-high"},
        )


# python.exe playing claude: one stream-json `system/init` line on stdout
# (which spawn.launch redirects into raw.jsonl), then the run goes wrong in
# the two ways that never produce a result object. Single quotes only --
# the argv rides Windows' list2cmdline, and json.dumps supplies the real
# double-quoted JSON.
_INIT_LINE = (
    "import json, sys, time; "
    "print(json.dumps({'type': 'system', 'subtype': 'init', "
    "'session_id': 's-early', 'model': 'claude-opus-5', "
    "'tools': ['Read']}), flush=True); "
)
CLAUDE_TIMEOUT_SCRIPT = _INIT_LINE + "time.sleep(60)"
CLAUDE_FAILED_SCRIPT = _INIT_LINE + "sys.exit(1)"
# A clean run whose completion record carries NO modelUsage: the result
# object parses, response.md gets written from its `result` field, and the
# only thing on disk that names a model is the init event.
CLAUDE_COMPLETES_UNNAMED = _INIT_LINE + (
    "print(json.dumps({'type': 'result', 'subtype': 'success', "
    "'is_error': False, 'session_id': 's-early', "
    "'usage': {'input_tokens': 5, 'output_tokens': 2}, "
    "'result': 'pong'}), flush=True)"
)
CLAUDE_INIT_ONLY = (
    '{"type": "system", "subtype": "init", "session_id": "s-early", '
    '"model": "claude-opus-5", "tools": ["Read"]}\n'
)
# The same run as CLAUDE_COMPLETES_UNNAMED, already on disk: what an
# orphaned turn's raw.jsonl looks like when its agent finished but nothing
# lived to finalize it.
CLAUDE_COMPLETED_RAW = CLAUDE_INIT_ONLY + (
    '{"type": "result", "subtype": "success", "is_error": false, '
    '"session_id": "s-early", "usage": {"input_tokens": 5, '
    '"output_tokens": 2}, "result": "pong"}\n'
)


class ClaudeFake(FakeAdapter):
    """The fake agent wearing claude's parser and hooks, so the real
    adapter code decides what the record learns."""

    parse_result = staticmethod(claude.parse_result)
    keep_event = staticmethod(claude.keep_event)
    early_model = staticmethod(claude.early_model)


class EarlyModelOnUnfinishedTurns(ProjectCase):
    """"Which model answered" is known from the init event, so a turn that
    never reaches a result object still records it. Fill-only throughout:
    a dispatched model outranks anything the vendor says."""

    def run_waiter(self, script: str, turn_dir: Path, timeout: float = 30) -> int:
        with mock.patch.dict(REGISTRY, {"claude": ClaudeFake(script)}):
            with contextlib.redirect_stderr(io.StringIO()):
                return waiter.run(self.project, turn_dir, timeout)

    def test_timeout_records_the_init_model(self) -> None:
        _, turn_dir = self.make_pending(agent="claude")
        self.assertEqual(self.run_waiter(CLAUDE_TIMEOUT_SCRIPT, turn_dir, timeout=2), 1)
        row = self.row(1)
        self.assertEqual(row.status, "timeout")
        self.assertEqual(row.model, "claude-opus-5")
        self.assertEqual(meta.read(turn_dir).model, "claude-opus-5")

    def test_failed_run_records_the_init_model(self) -> None:
        _, turn_dir = self.make_pending(agent="claude")
        self.assertEqual(self.run_waiter(CLAUDE_FAILED_SCRIPT, turn_dir), 1)
        row = self.row(1)
        self.assertEqual((row.status, row.exit_code), ("failed", 1))
        self.assertEqual(row.model, "claude-opus-5")

    # The three post-launch `_fail` paths. Each finalizes without ever
    # reaching the normal fill, and each happens with the init event
    # already on disk -- so each has to fill the model itself.

    def test_a_crashed_dispatch_records_the_init_model(self) -> None:
        """`dispatch crashed before completion`: wait_and_reap, the prune or
        the parser blew up. The run still announced its model."""

        class CrashingParser(ClaudeFake):
            def parse_result(self, turn_dir):
                raise RuntimeError("parser exploded")

        _, turn_dir = self.make_pending(agent="claude")
        with mock.patch.dict(REGISTRY, {"claude": CrashingParser(CLAUDE_FAILED_SCRIPT)}):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(waiter.run(self.project, turn_dir, 30), 1)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        self.assertTrue(row.error.startswith("dispatch crashed"), row.error)
        self.assertEqual(row.model, "claude-opus-5")
        self.assertEqual(meta.read(turn_dir).model, "claude-opus-5")

    def test_an_interrupted_dispatch_records_the_init_model(self) -> None:
        """Ctrl+C finalizes `failed` and then propagates; the record it
        leaves behind still knows who answered."""
        _, turn_dir = self.make_pending(agent="claude")
        real_wait = waiter.spawn.wait_and_reap

        def interrupted(proc, timeout):
            real_wait(proc, timeout)  # as the real path does, before re-raising
            raise KeyboardInterrupt

        with mock.patch.object(waiter.spawn, "wait_and_reap", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                self.run_waiter(CLAUDE_FAILED_SCRIPT, turn_dir)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        self.assertIn("interrupted", row.error)
        self.assertEqual(row.model, "claude-opus-5")

    def test_an_unrecordable_pid_still_records_the_init_model(self) -> None:
        """`could not record agent pid`: the write right after launch failed.
        The agent is killed and the turn failed -- with what it did say."""
        _, turn_dir = self.make_pending(agent="claude")
        real_write = meta.write
        calls = {"n": 0}

        def failing_second_write(td, turn):
            calls["n"] += 1
            if calls["n"] != 2:  # 2 is the agent-pid write
                return real_write(td, turn)
            # Fail only once the child has actually announced itself: the
            # fill can recover nothing from an empty raw.jsonl, and this
            # test is about the fill, not about the race.
            raw = Path(td) / "raw.jsonl"
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not (
                raw.is_file() and raw.stat().st_size
            ):
                time.sleep(0.05)
            raise PermissionError("meta locked")

        with mock.patch.object(waiter.meta, "write", side_effect=failing_second_write):
            self.assertEqual(self.run_waiter(CLAUDE_TIMEOUT_SCRIPT, turn_dir), 1)
        row = self.row(1)
        self.assertEqual(row.status, "failed")
        self.assertIn("could not record agent pid", row.error)
        self.assertEqual(row.model, "claude-opus-5")

    def _lost_ownership(self, script: str, timeout: float = 30):
        """waiter.execute on a turn a sweep already transitioned out from
        under it -- the shape of `tests.test_phase4.Sweep`'s helper, wearing
        the claude adapter. Returns (returned turn, turn_dir)."""
        from xo.adapters.base import Spec

        turn, turn_dir = self.make_pending(agent="claude")
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        meta.write(turn_dir, moved)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, moved)
        finally:
            conn.close()

        adapter = ClaudeFake(script)
        spec = Spec(
            agent="claude", kind="note", sandbox="read-only",
            work_dir=Path(turn.work_dir), timeout=int(timeout),
            prompt_path=turn_dir / "prompt.md", turn_dir=turn_dir,
        )
        argv = adapter.build_command(spec, Path(sys.executable))
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(waiter, "_record", return_value=False)
                )
                stack.enter_context(
                    mock.patch.object(waiter.spawn, "kill_tree", return_value=False)
                )
                stack.enter_context(mock.patch.object(waiter.spawn, "KILL_GRACE", 0.5))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                returned = waiter.execute(
                    conn, turn_dir, turn, adapter, argv, timeout
                )
        finally:
            conn.close()
        return returned, turn_dir

    def test_lost_ownership_completion_records_the_init_model(self) -> None:
        """The completion outranks the sweep's marking -- and the `done`
        record it writes carries the model, even though the completion
        record itself named none."""
        returned, turn_dir = self._lost_ownership(CLAUDE_COMPLETES_UNNAMED)
        self.assertEqual(returned.status, "done")
        row = self.row(1)
        self.assertEqual(row.status, "done")
        self.assertEqual(row.model, "claude-opus-5")
        self.assertEqual(meta.read(turn_dir).model, "claude-opus-5")

    def test_sweep_completion_recovery_fills_the_model(self) -> None:
        """`liveness._recover_completed`: an orphaned turn whose run finished
        is recovered as `done`, and that record names the model too."""
        _, turn_dir = self.make_pending(agent="claude", waiter_pid=dead_pid())
        (turn_dir / "raw.jsonl").write_text(CLAUDE_COMPLETED_RAW, encoding="utf-8")
        (turn_dir / "response.md").write_text("pong", encoding="utf-8")
        orphaned = meta.read(turn_dir)
        orphaned.status = "orphaned"
        meta.write(turn_dir, orphaned)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, orphaned)
            with contextlib.redirect_stderr(io.StringIO()):
                actions = liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()
        self.assertEqual([action for _, action in actions], ["completed"])
        row = self.row(1)
        self.assertEqual(row.status, "done")
        self.assertEqual(row.model, "claude-opus-5")
        self.assertEqual(meta.read(turn_dir).model, "claude-opus-5")

    # The negative half of the suite: each of the three below pins that the
    # fill does NOT happen, and each has a positive twin above that pins
    # that it does -- read them as pairs, or the "unchanged" assertions
    # look like the whole story.
    #   dispatched model wins        <-> test_failed_run_records_the_init_model
    #   no hook, no fill             <-> test_failed_run_records_the_init_model
    #   sweep keeps a dispatched one <-> test_orphan_sweep_fills_the_model

    def test_a_dispatched_model_is_never_overwritten(self) -> None:
        """`--model X` is what the operator asked for; the vendor naming Y
        does not get to rewrite the request on the record."""
        _, turn_dir = self.make_pending(agent="claude", model="claude-sonnet-4-5")
        self.run_waiter(CLAUDE_FAILED_SCRIPT, turn_dir)
        self.assertEqual(self.row(1).model, "claude-sonnet-4-5")

    def test_an_agent_without_the_hook_is_unchanged(self) -> None:
        """The hook is optional: an adapter that cannot read a model early
        leaves the field null, exactly as before."""
        _, turn_dir = self.make_pending(agent="claude")
        with mock.patch.dict(REGISTRY, {"claude": FakeAdapter(CLAUDE_FAILED_SCRIPT)}):
            with contextlib.redirect_stderr(io.StringIO()):
                waiter.run(self.project, turn_dir, 30)
        self.assertEqual(self.row(1).status, "failed")
        self.assertIsNone(self.row(1).model)

    def test_orphan_sweep_fills_the_model(self) -> None:
        """No waiter left to finalize, no completion record -- but the
        agent answered, and its init event is on disk."""
        _, turn_dir = self.make_pending(agent="claude", waiter_pid=dead_pid())
        (turn_dir / "raw.jsonl").write_text(CLAUDE_INIT_ONLY, encoding="utf-8")
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                actions = liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()
        self.assertEqual([action for _, action in actions], ["orphaned"])
        row = self.row(1)
        self.assertEqual(row.status, "orphaned")
        self.assertEqual(row.model, "claude-opus-5")
        self.assertEqual(meta.read(turn_dir).model, "claude-opus-5")

    # The third negative (see the pairing note above): its positive twin is
    # test_orphan_sweep_fills_the_model, directly overhead.
    def test_orphan_sweep_keeps_a_dispatched_model(self) -> None:
        _, turn_dir = self.make_pending(
            agent="claude", waiter_pid=dead_pid(), model="claude-sonnet-4-5"
        )
        (turn_dir / "raw.jsonl").write_text(CLAUDE_INIT_ONLY, encoding="utf-8")
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()
        row = self.row(1)
        self.assertEqual(row.status, "orphaned")
        self.assertEqual(row.model, "claude-sonnet-4-5")


class CachedInputRecording(ProjectCase):
    """The cache split reaches BOTH stores, on every path that finalizes a
    turn. `input_tokens` keeps meaning the total submitted; the cached part
    rides beside it so the operator can see that 2.8M submitted was 152k of
    fresh input, not an alarm (operator, 2026-09-04)."""

    # python.exe playing codex, reporting the split the way codex does.
    CACHED_SCRIPT = (
        "import sys, pathlib; "
        "d = pathlib.Path(sys.argv[1]); "
        "(d / 'response.md').write_text('pong', encoding='utf-8'); "
        "print('{\"type\": \"thread.started\", \"thread_id\": \"fake-thread\"}'); "
        "print('{\"type\": \"turn.completed\", \"usage\": "
        "{\"input_tokens\": 2797412, \"cached_input_tokens\": 2644864, "
        "\"cache_write_input_tokens\": 9399, \"output_tokens\": 22232}}')"
    )
    CACHED_RAW = (
        '{"type": "thread.started", "thread_id": "fake-thread"}\n'
        '{"type": "turn.completed", "usage": {"input_tokens": 2797412, '
        '"cached_input_tokens": 2644864, "output_tokens": 22232}}\n'
    )

    def assert_split(self, turn_dir: Path) -> None:
        row = self.row(1)
        self.assertEqual(row.status, "done")
        self.assertEqual(row.input_tokens, 2797412)
        self.assertEqual(row.cached_input_tokens, 2644864)
        on_disk = meta.read(turn_dir)
        self.assertEqual(on_disk.cached_input_tokens, 2644864)
        self.assertEqual(on_disk.as_dict(), row.as_dict())

    def test_a_normal_dispatch_records_the_split(self) -> None:
        _, turn_dir = self.make_pending()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter(self.CACHED_SCRIPT)}):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(waiter.run(self.project, turn_dir, 30), 0)
        self.assert_split(turn_dir)

    def test_a_dispatch_that_lost_ownership_records_the_split(self) -> None:
        """execute's other finalize path: a sweep transitioned the turn out
        from under the waiter, but the run completed anyway and the true
        result outranks the marking -- split included."""
        from xo.adapters.base import Spec

        turn, turn_dir = self.make_pending()
        moved = meta.read(turn_dir)
        moved.status = "orphaned"
        meta.write(turn_dir, moved)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, moved)
        finally:
            conn.close()

        adapter = FakeAdapter(self.CACHED_SCRIPT)
        spec = Spec(
            agent="fake", kind="note", sandbox="read-only",
            work_dir=Path(turn.work_dir), timeout=30,
            prompt_path=turn_dir / "prompt.md", turn_dir=turn_dir,
        )
        argv = adapter.build_command(spec, Path(sys.executable))
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with contextlib.ExitStack() as stack:
                stack.enter_context(
                    mock.patch.object(waiter, "_record", return_value=False)
                )
                stack.enter_context(
                    mock.patch.object(waiter.spawn, "kill_tree", return_value=False)
                )
                stack.enter_context(mock.patch.object(waiter.spawn, "KILL_GRACE", 0.5))
                stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
                returned = waiter.execute(conn, turn_dir, turn, adapter, argv, 30)
        finally:
            conn.close()
        self.assertEqual(returned.status, "done")
        self.assert_split(turn_dir)

    def test_the_sweep_recovery_carries_the_split(self) -> None:
        """liveness._recover_completed: nothing lived to finalize the run,
        so the sweep reads the completion record itself -- and it must not
        drop the cache split on the way."""
        _, turn_dir = self.make_pending(waiter_pid=dead_pid())
        (turn_dir / "raw.jsonl").write_text(self.CACHED_RAW, encoding="utf-8")
        (turn_dir / "response.md").write_text("pong", encoding="utf-8")
        orphaned = meta.read(turn_dir)
        orphaned.status = "orphaned"
        meta.write(turn_dir, orphaned)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, orphaned)
            with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
                with contextlib.redirect_stderr(io.StringIO()):
                    actions = liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()
        self.assertEqual([action for _, action in actions], ["completed"])
        self.assert_split(turn_dir)

    def test_a_run_without_a_split_records_none(self) -> None:
        """The old shape: no cached count reported, so none recorded --
        null, never a zero that would claim nothing was cached."""
        from .test_phase2 import RESPONSE_SCRIPT

        _, turn_dir = self.make_pending()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter(RESPONSE_SCRIPT)}):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(waiter.run(self.project, turn_dir, 30), 0)
        row = self.row(1)
        self.assertEqual((row.status, row.input_tokens), ("done", 5))
        self.assertIsNone(row.cached_input_tokens)
        self.assertIsNone(meta.read(turn_dir).cached_input_tokens)


class AuthorRecording(unittest.TestCase):
    def _args(self, author=None):
        return SimpleNamespace(author=author)

    def test_flag_parses_and_wins(self) -> None:
        args = build_parser().parse_args(["ask", "codex", "--from", "claude-fable-5"])
        self.assertEqual(args.author, "claude-fable-5")
        os.environ["XO_AUTHOR"] = "someone-else"
        try:
            self.assertEqual(ask_cmd._author(args), "claude-fable-5")
        finally:
            os.environ.pop("XO_AUTHOR", None)

    def test_env_fallbacks(self) -> None:
        for var in ("XO_AUTHOR", "CLAUDECODE"):
            os.environ.pop(var, None)
        self.assertIsNone(ask_cmd._author(self._args()))
        os.environ["CLAUDECODE"] = "1"
        try:
            self.assertEqual(ask_cmd._author(self._args()), "claude-code")
            os.environ["XO_AUTHOR"] = "operator"
            self.assertEqual(ask_cmd._author(self._args()), "operator")
        finally:
            os.environ.pop("CLAUDECODE", None)
            os.environ.pop("XO_AUTHOR", None)

    def test_meta_roundtrip_and_backcompat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            turn_dir = Path(tmp) / "0001-codex-note"
            turn = meta.Turn(
                id=1, ts=meta.utc_now(), agent="codex", kind="note",
                status="done", sandbox="read-only",
                turn_dir="turns/0001-codex-note", author="claude-fable-5",
            )
            meta.write(turn_dir, turn)
            self.assertEqual(meta.read(turn_dir).author, "claude-fable-5")

            # A meta.json written before the field existed still reads.
            import json
            payload = json.loads((turn_dir / meta.META_FILENAME).read_text(encoding="utf-8"))
            del payload["author"]
            (turn_dir / meta.META_FILENAME).write_text(
                json.dumps(payload), encoding="utf-8"
            )
            self.assertIsNone(meta.read(turn_dir).author)


if __name__ == "__main__":
    unittest.main()
