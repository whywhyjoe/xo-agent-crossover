"""Phase 2 tests that spend nothing.

The codex adapter's parser and command builder are tested against synthetic
data; the full `xo ask` flow is exercised through a fake adapter whose
"agent" is python.exe, so spawn, timeout handling, and the write ordering are
all real -- only the API spend is not. The acceptance tests that require a
live codex run are run by hand.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, db, init_cmd, meta, paths, spawn  # noqa: E402
from xo.adapters import REGISTRY, codex  # noqa: E402
from xo.adapters.base import DispatchRefused, Result, Spec  # noqa: E402

PY = sys.executable

RESPONSE_SCRIPT = (
    "import sys, pathlib; "
    "d = pathlib.Path(sys.argv[1]); "
    "(d / 'response.md').write_text('pong', encoding='utf-8'); "
    "print('{\"type\": \"thread.started\", \"thread_id\": \"fake-thread\"}'); "
    "print('{\"type\": \"turn.completed\", "
    "\"usage\": {\"input_tokens\": 5, \"output_tokens\": 2}}')"
)
SLEEP_SCRIPT = "import time; time.sleep(60)"
EXIT_3_SCRIPT = "import sys; sys.exit(3)"


class FakeAdapter:
    """An adapter whose agent is python.exe running a canned script."""

    def __init__(self, script: str = RESPONSE_SCRIPT):
        self.script = script

    def locate(self):
        return Path(PY), "9.9.9"

    def build_command(self, spec: Spec, binary: Path) -> list[str]:
        return [str(binary), "-c", self.script, str(spec.turn_dir)]

    # The fake writes codex-shaped JSONL, so the real parser parses it --
    # which also keeps the fake honest about the interface.
    parse_result = staticmethod(codex.parse_result)


def make_args(**over) -> argparse.Namespace:
    base = dict(
        agent="fake",
        kind="note",
        parent=None,
        profile=None,
        sandbox="read-only",
        write=False,
        work_dir=None,
        timeout=30,
        prompt_file=None,
        sync=True,
        role=None,
        model=None,
        effort=None,
        template=False,
        pin=None,
    )
    base.update(over)
    return argparse.Namespace(**base)


class ParseResult(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.turn_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def raw(self, *events) -> None:
        lines = [json.dumps(e) if isinstance(e, dict) else e for e in events]
        (self.turn_dir / "raw.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    def test_happy_path(self) -> None:
        self.raw(
            {"type": "thread.started", "thread_id": "t-123"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message"}},
            {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}},
        )
        result = codex.parse_result(self.turn_dir)
        self.assertEqual(result.session_id, "t-123")
        self.assertEqual(result.input_tokens, 7)
        self.assertEqual(result.output_tokens, 3)
        self.assertIsNone(result.error)

    def test_cached_input_tokens_is_recorded_when_reported(self) -> None:
        """The number that made this field exist: 2.8M input tokens of which
        2.64M were cache reads. `input_tokens` still means the total
        submitted; the cached part is recorded beside it so ~150k fresh can
        be read off the record instead of being mistaken for an alarm."""
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.completed", "usage": {
                "input_tokens": 2797412, "cached_input_tokens": 2644864,
                "cache_write_input_tokens": 9399, "output_tokens": 22232,
            }},
        )
        result = codex.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertEqual(result.input_tokens, 2797412)
        self.assertEqual(result.cached_input_tokens, 2644864)
        # cache WRITES are not cached input -- they were read fresh and
        # billed as such, so nothing here reads that key
        self.assertEqual(result.input_tokens - result.cached_input_tokens, 152548)

    def test_absent_cached_input_tokens_is_none_not_zero(self) -> None:
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}},
        )
        result = codex.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertIsNone(result.cached_input_tokens)

    def test_malformed_cached_input_tokens_fails_the_turn(self) -> None:
        """Same discipline as the other counts: a value SQLite would reject
        must not reach meta.json, or the record and the index split."""
        for bad in ({"x": 1}, "2644864", -1, True, 2**63):
            with self.subTest(bad=bad):
                self.raw(
                    {"type": "thread.started", "thread_id": "t-1"},
                    {"type": "turn.completed", "usage": {
                        "input_tokens": 2797412, "cached_input_tokens": bad,
                        "output_tokens": 3}},
                )
                result = codex.parse_result(self.turn_dir)
                self.assertEqual(
                    result.error, "malformed usage in turn.completed event"
                )
                self.assertIsNone(result.cached_input_tokens)

    def test_cached_greater_than_input_is_malformed(self) -> None:
        """A part cannot exceed its whole: fresh would come out negative."""
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.completed", "usage": {
                "input_tokens": 100, "cached_input_tokens": 101, "output_tokens": 3}},
        )
        result = codex.parse_result(self.turn_dir)
        self.assertEqual(result.error, "malformed usage in turn.completed event")
        self.assertIsNone(result.cached_input_tokens)
        # equal is fine (a fully cached prompt), and so is a bare zero
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.completed", "usage": {
                "input_tokens": 100, "cached_input_tokens": 100, "output_tokens": 3}},
        )
        self.assertEqual(codex.parse_result(self.turn_dir).cached_input_tokens, 100)

    def test_cached_without_a_total_is_malformed(self) -> None:
        """Nothing to be a part OF -- and fresh would be uncomputable."""
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.completed", "usage": {
                "cached_input_tokens": 5, "output_tokens": 3}},
        )
        result = codex.parse_result(self.turn_dir)
        self.assertEqual(result.error, "malformed usage in turn.completed event")
        self.assertIsNone(result.cached_input_tokens)

    def test_format_event_shows_fresh_only_when_the_split_is_known(self) -> None:
        self.assertEqual(
            codex.format_event({"type": "turn.completed", "usage": {
                "input_tokens": 2797412, "cached_input_tokens": 2644864,
                "output_tokens": 22232}}),
            "turn completed  (tokens in/out: 2797412 (152548 fresh)/22232)",
        )
        # unknown split: exactly the line it always was
        self.assertEqual(
            codex.format_event({"type": "turn.completed", "usage": {
                "input_tokens": 7, "output_tokens": 3}}),
            "turn completed  (tokens in/out: 7/3)",
        )
        for junk in ("2644864", True, -1, {"n": 1}, None):
            with self.subTest(junk=junk):
                self.assertEqual(
                    codex.format_event({"type": "turn.completed", "usage": {
                        "input_tokens": 7, "cached_input_tokens": junk,
                        "output_tokens": 3}}),
                    "turn completed  (tokens in/out: 7/3)",
                )

    def test_item_error_on_a_successful_run_is_not_fatal(self) -> None:
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "item.completed", "item": {"type": "error", "message": "transient"}},
            {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
        )
        self.assertIsNone(codex.parse_result(self.turn_dir).error)

    def test_missing_completion_is_an_error(self) -> None:
        self.raw({"type": "thread.started", "thread_id": "t-1"})
        result = codex.parse_result(self.turn_dir)
        self.assertEqual(result.session_id, "t-1")
        self.assertIsNotNone(result.error)

    def test_turn_failed_is_reported(self) -> None:
        self.raw(
            {"type": "thread.started", "thread_id": "t-1"},
            {"type": "turn.failed", "error": {"message": "model exploded"}},
        )
        self.assertIn("model exploded", codex.parse_result(self.turn_dir).error)

    def test_garbage_lines_are_tolerated(self) -> None:
        self.raw(
            "this is not json",
            '"a bare string"',
            {"type": "some.future.event"},
            {"type": "turn.completed", "usage": {}},
        )
        result = codex.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertIsNone(result.input_tokens)

    def test_absent_raw_jsonl_is_an_error_not_a_crash(self) -> None:
        self.assertIsNotNone(codex.parse_result(self.turn_dir).error)


class BuildCommand(unittest.TestCase):
    def spec(self, **over) -> Spec:
        base = dict(
            agent="codex",
            kind="note",
            sandbox="read-only",
            work_dir=Path(r"C:\work"),
            timeout=900,
            prompt_path=Path(r"C:\t\prompt.md"),
            turn_dir=Path(r"C:\t"),
        )
        base.update(over)
        return Spec(**base)

    def test_shape(self) -> None:
        argv = codex.build_command(self.spec(), Path(r"C:\bin\codex.CMD"))
        self.assertEqual(
            argv,
            [
                r"C:\bin\codex.CMD", "exec", "--json",
                "-s", "read-only",
                "-C", r"C:\work",
                "-o", str(Path(r"C:\t") / "response.md"),
            ],
        )

    def test_output_path_is_absolute(self) -> None:
        # -o resolves relative to the child cwd; a relative path here would
        # scatter response.md into the operator's project.
        argv = codex.build_command(self.spec(), Path(r"C:\bin\codex.CMD"))
        self.assertTrue(Path(argv[argv.index("-o") + 1]).is_absolute())

    def test_missing_profile_refused_even_past_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
                with self.assertRaises(DispatchRefused):
                    codex.build_command(
                        self.spec(profile="ghost"), Path(r"C:\bin\codex.CMD")
                    )

    def test_present_profile_is_passed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "fast.config.toml").write_text("x", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
                argv = codex.build_command(
                    self.spec(profile="fast"), Path(r"C:\bin\codex.CMD")
                )
        self.assertEqual(argv[-2:], ["-p", "fast"])


class Locate(unittest.TestCase):
    def test_broken_first_candidate_is_skipped(self) -> None:
        """The lesson of the shadowed-install incident: first on PATH is not
        the same as working."""
        broken, working = Path(r"C:\a\codex.CMD"), Path(r"C:\b\codex.CMD")

        def probe(argv, **kw):
            ok = argv[0] == str(working)
            return mock.Mock(
                returncode=0 if ok else 1,
                stdout="codex-cli 0.151.0" if ok else "",
                stderr="" if ok else "Missing optional dependency",
            )

        with mock.patch.object(spawn, "candidates", return_value=[broken, working]):
            with mock.patch.object(codex.subprocess, "run", side_effect=probe):
                path, version = codex.locate()
        self.assertEqual(path, working)
        self.assertEqual(version, "0.151.0")

    def test_no_working_install_is_refused_with_the_evidence(self) -> None:
        broken = Path(r"C:\a\codex.CMD")

        def probe(argv, **kw):
            return mock.Mock(returncode=1, stdout="", stderr="arch mismatch")

        with mock.patch.object(spawn, "candidates", return_value=[broken]):
            with mock.patch.object(codex.subprocess, "run", side_effect=probe):
                with self.assertRaises(DispatchRefused) as ctx:
                    codex.locate()
        self.assertIn("arch mismatch", str(ctx.exception))

    def test_nothing_on_path_is_refused(self) -> None:
        with mock.patch.object(spawn, "candidates", return_value=[]):
            with self.assertRaises(DispatchRefused):
                codex.locate()


class AskFlow(unittest.TestCase):
    """The full dispatch flow with python.exe standing in for the agent."""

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

    def test_done_run_records_everything(self) -> None:
        code, out = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("turn 1: done", out)

        [row] = self.rows()
        self.assertEqual(
            (row.id, row.status, row.agent, row.kind), (1, "done", "fake", "note")
        )
        self.assertEqual(row.session_id, "fake-thread")
        self.assertEqual((row.input_tokens, row.output_tokens), (5, 2))
        self.assertEqual(row.exit_code, 0)
        self.assertEqual(row.agent_version, "9.9.9")

        turn_dir = meta.resolve_turn_dir(self.project, row)
        self.assertEqual(
            (turn_dir / "response.md").read_text(encoding="utf-8"), "pong"
        )
        self.assertEqual(
            (turn_dir / "prompt.md").read_text(encoding="utf-8"),
            "Say only the word pong.",
        )
        self.assertTrue((turn_dir / "raw.jsonl").is_file())
        self.assertTrue((turn_dir / "stderr.log").is_file())
        # meta.json agrees with the row it indexed.
        self.assertEqual(meta.read(turn_dir).as_dict(), row.as_dict())

    def test_timeout_kills_and_marks(self) -> None:
        code, out = self.dispatch(adapter=FakeAdapter(SLEEP_SCRIPT), timeout=2)
        self.assertEqual(code, 1)
        self.assertIn("timeout", out)
        [row] = self.rows()
        self.assertEqual(row.status, "timeout")
        self.assertIsNone(row.exit_code)

    def test_nonzero_exit_is_failed_with_exit_code(self) -> None:
        code, _ = self.dispatch(adapter=FakeAdapter(EXIT_3_SCRIPT))
        self.assertEqual(code, 1)
        [row] = self.rows()
        self.assertEqual((row.status, row.exit_code), ("failed", 3))

    def test_parent_links_and_inherits_parent_sha(self) -> None:
        self.dispatch()
        [parent_row] = self.rows()
        code, _ = self.dispatch(kind="rebuttal", parent=1)
        self.assertEqual(code, 0)
        child = next(r for r in self.rows() if r.id == 2)
        self.assertEqual(child.parent_id, 1)
        self.assertEqual(child.parent_sha, parent_row.sha)

    def test_trail_beta(self) -> None:
        self.assert_refused("--trail needs --parent", trail=True)
        self.dispatch()
        code, _ = self.dispatch(kind="followup", parent=1, trail=True)
        self.assertEqual(code, 0)
        child = next(r for r in self.rows() if r.id == 2)
        prompt = (meta.resolve_turn_dir(self.project, child) / "prompt.md").read_text(
            encoding="utf-8"
        )
        self.assertTrue(prompt.startswith("## Earlier turns"))
        self.assertIn("0001-fake-note", prompt)
        self.assertTrue(prompt.endswith("Say only the word pong."))
        with self.assertRaises(DispatchRefused):
            self.dispatch(parent=1, trail=True, write=True)

    def test_write_flag_selects_workspace_write(self) -> None:
        self.dispatch(write=True)
        [row] = self.rows()
        self.assertEqual(row.sandbox, "workspace-write")

    def test_reindex_reproduces_the_rows_exactly(self) -> None:
        self.dispatch()
        self.dispatch(adapter=FakeAdapter(EXIT_3_SCRIPT))
        before = [r.as_dict() for r in self.rows()]
        paths.ledger_path(self.project).unlink()
        self.assertEqual(db.reindex(self.project), 2)
        self.assertEqual([r.as_dict() for r in self.rows()], before)

    # ---- Preflight refusals. Each must leave zero state behind.

    def assert_refused(self, message_part: str, adapter=None, **arg_over) -> None:
        with self.assertRaises(DispatchRefused) as ctx:
            self.dispatch(adapter=adapter, **arg_over)
        self.assertIn(message_part, str(ctx.exception))
        self.assertEqual(self.rows(), [], "a refusal must not write a row")
        self.assertEqual(self.turn_dirs(), [], "a refusal must not create a dir")

    def test_unknown_agent(self) -> None:
        args = make_args(agent="nonesuch", prompt_file=None)
        with self.assertRaises(DispatchRefused) as ctx:
            with mock.patch.object(sys.stdin, "isatty", return_value=False), \
                 mock.patch.object(sys.stdin, "read", return_value="hi"):
                ask_cmd.run(args)
        self.assertIn("unknown agent", str(ctx.exception))
        self.assertEqual(self.turn_dirs(), [])

    def test_unknown_kind(self) -> None:
        self.assert_refused("unknown kind", kind="sonnet")

    def test_empty_prompt(self) -> None:
        self.assert_refused("empty", prompt="   \n")

    def test_untouched_template(self) -> None:
        template = (paths.templates_dir() / "review_request.md").read_text(
            encoding="utf-8"
        )
        self.assert_refused(
            "byte-identical", kind="review_request", prompt=template
        )

    def test_edited_template_passes_the_tripwire(self) -> None:
        template = (paths.templates_dir() / "review_request.md").read_text(
            encoding="utf-8"
        )
        code, _ = self.dispatch(
            kind="review_request", prompt=template + "\nGoal: review the branch.\n"
        )
        self.assertEqual(code, 0)

    def test_missing_work_dir(self) -> None:
        self.assert_refused(
            "not a directory", work_dir=str(Path(self._tmp.name) / "nope")
        )

    def test_unknown_parent(self) -> None:
        self.assert_refused("no such turn", parent=41)

    def test_missing_prompt_file(self) -> None:
        args = make_args(prompt_file=str(Path(self._tmp.name) / "ghost.md"))
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
            with self.assertRaises(DispatchRefused):
                ask_cmd.run(args)
        self.assertEqual(self.turn_dirs(), [])

    def test_profile_without_adapter_support(self) -> None:
        self.assert_refused("does not support --profile", profile="fast")

    def test_refused_dispatch_consumes_no_id(self) -> None:
        self.dispatch()
        with self.assertRaises(DispatchRefused):
            self.dispatch(kind="sonnet")
        code, out = self.dispatch()
        self.assertEqual(code, 0)
        self.assertIn("turn 2: done", out, "the refusal must not burn id 2")

    def test_uninitialized_project_is_refused(self) -> None:
        import shutil

        shutil.rmtree(self.project)
        with self.assertRaises(DispatchRefused) as ctx:
            self.dispatch()
        self.assertIn("xo init", str(ctx.exception))


class CliSurface(unittest.TestCase):
    def test_ask_defaults(self) -> None:
        from xo.__main__ import build_parser

        args = build_parser().parse_args(["ask", "codex"])
        self.assertEqual(args.kind, "note")
        # None means "resolve at dispatch: role, then config default"
        # (Phase 6); the effective default is still read-only.
        self.assertIsNone(args.sandbox)
        self.assertFalse(args.write)
        self.assertIsNone(args.parent)

    def test_sandbox_and_write_are_exclusive(self) -> None:
        from xo.__main__ import build_parser

        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                build_parser().parse_args(
                    ["ask", "codex", "--write", "--sandbox", "read-only"]
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
