"""Phase 5 tests: the antigravity adapter. Spend nothing.

Fixtures reproduce event shapes captured from real agy 1.1.22 runs during
the Phase 5 verification probes. Live acceptance (real agy quota) is run
by hand.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import spawn  # noqa: E402
from xo.adapters import REGISTRY, antigravity  # noqa: E402
from xo.adapters.base import DispatchRefused, Spec  # noqa: E402

INIT_EVENT = {
    "event": "init",
    "conversation_id": "830063a5-79e8-4484-a89f-08377679ab58",
    "init": {"cwd": "C:\\probe", "tools": ["read_file"], "permission_mode": "request-review"},
}
STEP_DONE = {
    "event": "step_update",
    "step_update": {
        "conversation_id": "830063a5-79e8-4484-a89f-08377679ab58",
        "step_index": 1,
        "state": "DONE",
        "step_type": "agent_response",
        "text_delta": "pong\n",
        "usage": {"input_tokens": 14707, "output_tokens": 37},
    },
}
STEP_ACTIVE = {
    "event": "step_update",
    "step_update": {"step_index": 1, "state": "ACTIVE", "step_type": "agent_response", "text_delta": "po"},
}
RESULT_OK = {
    "event": "result",
    "result": {
        "conversation_id": "830063a5-79e8-4484-a89f-08377679ab58",
        "status": "SUCCESS",
        "response": "pong\n",
        "duration_seconds": 3.74,
        "num_turns": 1,
        "usage": {
            "input_tokens": 14707,
            "output_tokens": 37,
            "thinking_tokens": 36,
            "cache_read_tokens": 0,
            "total_tokens": 14744,
        },
    },
}
RESULT_ERROR = {
    "event": "result",
    "result": {
        "conversation_id": "",
        "status": "ERROR",
        "response": "",
        "error": "invalid model selection (--model \"bogus\"): not recognized",
    },
}


class BuildCommand(unittest.TestCase):
    def spec(self, **over) -> Spec:
        base = dict(
            agent="antigravity",
            kind="note",
            sandbox="read-only",
            work_dir=Path(r"C:\work"),
            timeout=900,
            prompt_path=Path(r"C:\t\prompt.md"),
            turn_dir=Path(r"C:\t"),
        )
        base.update(over)
        return Spec(**base)

    def test_read_only_is_the_bare_invocation(self) -> None:
        argv = antigravity.build_command(self.spec(), Path(r"C:\bin\agy.exe"))
        self.assertEqual(
            argv,
            [
                r"C:\bin\agy.exe",
                "--input-format", "stream-json",
                "--output-format", "stream-json",
                "--print-timeout", "900s",
                "--disable-slash-commands",
            ],
        )
        # Probed guarantee: without --add-dir, agy cannot touch the tree.
        self.assertNotIn("--add-dir", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_write_sandboxes_grant_the_work_dir(self) -> None:
        for sandbox in ("workspace-write", "danger-full-access"):
            argv = antigravity.build_command(
                self.spec(sandbox=sandbox), Path(r"C:\bin\agy.exe")
            )
            self.assertIn("--add-dir", argv)
            self.assertEqual(argv[argv.index("--add-dir") + 1], r"C:\work")
            self.assertIn("--dangerously-skip-permissions", argv)

    def test_print_timeout_is_a_go_duration_from_the_spec(self) -> None:
        argv = antigravity.build_command(self.spec(timeout=42), Path(r"C:\a.exe"))
        self.assertEqual(argv[argv.index("--print-timeout") + 1], "42s")

    def test_profile_is_refused(self) -> None:
        with self.assertRaises(DispatchRefused):
            antigravity.build_command(self.spec(profile="fast"), Path(r"C:\a.exe"))

    def test_slash_commands_are_always_disabled(self) -> None:
        for sandbox in ("read-only", "workspace-write"):
            argv = antigravity.build_command(
                self.spec(sandbox=sandbox), Path(r"C:\a.exe")
            )
            self.assertIn("--disable-slash-commands", argv)


class PrepareStdin(unittest.TestCase):
    def test_wraps_prompt_as_one_ndjson_user_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            turn_dir = Path(tmp)
            prompt = "Review this.\n/compact would be a slash command.\n"
            (turn_dir / "prompt.md").write_text(prompt, encoding="utf-8")
            stdin_path = antigravity.prepare_stdin(turn_dir)
            self.assertEqual(stdin_path, turn_dir / "stdin.jsonl")
            raw = stdin_path.read_text(encoding="utf-8")
            self.assertTrue(raw.endswith("\n"))
            lines = raw.splitlines()
            self.assertEqual(len(lines), 1)  # ONE message, one line
            message = json.loads(lines[0])
            self.assertEqual(message["event"], "user")
            self.assertEqual(
                message["message"]["content"][0]["text"], prompt
            )  # verbatim, newlines intact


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

    def test_success_writes_response_md_and_recovers_everything(self) -> None:
        self.raw(INIT_EVENT, STEP_ACTIVE, STEP_DONE, RESULT_OK)
        result = antigravity.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertEqual(result.session_id, "830063a5-79e8-4484-a89f-08377679ab58")
        self.assertEqual((result.input_tokens, result.output_tokens), (14707, 37))
        self.assertEqual(
            (self.turn_dir / "response.md").read_text(encoding="utf-8"), "pong\n"
        )

    def test_cached_input_tokens_stays_none(self) -> None:
        """agy's usage carries `cache_read_tokens`, but its relation to
        `input_tokens` is unverified against a live run -- so xo records no
        split rather than guessing one. None means "the vendor reports no
        split"; zero would claim nothing was cached."""
        self.raw(INIT_EVENT, STEP_ACTIVE, STEP_DONE, RESULT_OK)
        self.assertIn("cache_read_tokens", RESULT_OK["result"]["usage"])
        result = antigravity.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertIsNone(result.cached_input_tokens)

        cached = {
            "event": "result",
            "result": {
                "conversation_id": "c-1",
                "status": "SUCCESS",
                "response": "pong",
                "usage": {
                    "input_tokens": 29152,
                    "output_tokens": 296,
                    "cache_read_tokens": 24296,
                },
            },
        }
        self.raw(INIT_EVENT, cached)
        self.assertIsNone(antigravity.parse_result(self.turn_dir).cached_input_tokens)

    def test_empty_response_success_is_failed_not_done(self) -> None:
        """Observed live: tool denial makes agy return SUCCESS with an
        empty response. That must fail loudly, not record an empty done."""
        empty_ok = {
            "event": "result",
            "result": {
                "conversation_id": "c-1",
                "status": "SUCCESS",
                "response": "",
                "usage": {"input_tokens": 29152, "output_tokens": 296},
            },
        }
        self.raw(INIT_EVENT, empty_ok)
        result = antigravity.parse_result(self.turn_dir)
        self.assertIn("empty response", result.error)
        self.assertFalse((self.turn_dir / "response.md").exists())

    def test_error_result_is_reported_with_the_message(self) -> None:
        self.raw(INIT_EVENT, RESULT_ERROR)
        result = antigravity.parse_result(self.turn_dir)
        self.assertIn("invalid model selection", result.error)
        # session id from init survives the empty conversation_id in result
        self.assertEqual(result.session_id, "830063a5-79e8-4484-a89f-08377679ab58")
        self.assertFalse((self.turn_dir / "response.md").exists())

    def test_missing_result_event_is_an_error(self) -> None:
        self.raw(INIT_EVENT, STEP_DONE)
        result = antigravity.parse_result(self.turn_dir)
        self.assertIn("no result event", result.error)

    def test_malformed_token_counts_fail_instead_of_poisoning_the_record(self) -> None:
        """Review finding: a dict/bool/string token count written into the
        record splits meta.json from the ledger (SQLite rejects it after
        meta is already finalized). Validate at the boundary."""
        bad = {
            "event": "result",
            "result": {
                "conversation_id": "c-1",
                "status": "SUCCESS",
                "response": "fine",
                "usage": {"input_tokens": {"bad": 1}, "output_tokens": []},
            },
        }
        self.raw(INIT_EVENT, bad)
        result = antigravity.parse_result(self.turn_dir)
        self.assertIn("malformed completion metadata", result.error)
        self.assertIsNone(result.input_tokens)
        self.assertIsNone(result.output_tokens)
        self.assertFalse((self.turn_dir / "response.md").exists())

    def test_boolean_token_counts_are_malformed(self) -> None:
        bad = {
            "event": "result",
            "result": {
                "conversation_id": "c-1",
                "status": "SUCCESS",
                "response": "fine",
                "usage": {"input_tokens": True, "output_tokens": 3},
            },
        }
        self.raw(bad)
        self.assertIn(
            "malformed", antigravity.parse_result(self.turn_dir).error
        )

    def test_multiple_result_events_are_rejected(self) -> None:
        """Review finding: last-valid-result-wins let an ERROR followed by
        a SUCCESS become done. Exactly one completion record, or failed."""
        self.raw(INIT_EVENT, RESULT_ERROR, RESULT_OK)
        result = antigravity.parse_result(self.turn_dir)
        self.assertIn("2 result events", result.error)
        self.assertFalse((self.turn_dir / "response.md").exists())

    def test_non_object_result_payload_is_rejected(self) -> None:
        self.raw(INIT_EVENT, {"event": "result", "result": "not-a-dict"})
        result = antigravity.parse_result(self.turn_dir)
        self.assertIn("not an object", result.error)

    def test_garbage_and_unknown_events_are_tolerated(self) -> None:
        self.raw("not json", '"a string"', {"event": "future.thing"}, RESULT_OK)
        self.assertIsNone(antigravity.parse_result(self.turn_dir).error)

    def test_absent_raw_jsonl_is_an_error_not_a_crash(self) -> None:
        self.assertIsNotNone(antigravity.parse_result(self.turn_dir).error)


class FormatEvent(unittest.TestCase):
    def test_adversarial_usage_shape_does_not_crash_or_vanish(self) -> None:
        """Review finding: a non-dict usage crashed the formatter, and the
        tail's generic fallback keyed on codex's 'type' so the agy line
        vanished entirely."""
        from xo import tail_cmd

        weird = {
            "event": "result",
            "result": {"status": "SUCCESS", "usage": "not-an-object"},
        }
        line = antigravity.format_event(weird)  # hardened: no raise
        self.assertIn("result SUCCESS", line)
        # And even a formatter crash falls back to the agy event key.
        class Crashy:
            @staticmethod
            def format_event(event):
                raise RuntimeError("boom")

        self.assertEqual(tail_cmd._format(Crashy(), {"event": "x"}), "[x]")

    def test_shapes(self) -> None:
        self.assertEqual(
            antigravity.format_event(INIT_EVENT),
            "session 830063a5-79e8-4484-a89f-08377679ab58",
        )
        self.assertIsNone(antigravity.format_event(STEP_ACTIVE))  # fragments skipped
        self.assertEqual(
            antigravity.format_event(STEP_DONE), "[agent_response] pong"
        )
        line = antigravity.format_event(RESULT_OK)
        self.assertIn("result SUCCESS", line)
        self.assertIn("14707/37", line)
        self.assertIn("error:", antigravity.format_event(RESULT_ERROR))
        self.assertEqual(antigravity.format_event({"event": "new.kind"}), "[new.kind]")


class Registry(unittest.TestCase):
    def test_antigravity_is_registered(self) -> None:
        self.assertIs(REGISTRY["antigravity"], antigravity)


class ExecuteHooks(unittest.TestCase):
    """The prepare_stdin and launch_cwd hooks through waiter.execute."""

    def _project_case(self):
        from .test_phase4 import ProjectCase

        case = ProjectCase()
        case.setUp()
        return case

    def test_hooks_reach_launch_and_prepare_failure_fails_the_turn(self) -> None:
        from .test_phase2 import RESPONSE_SCRIPT, FakeAdapter
        from xo import db, meta, paths, waiter

        case = self._project_case()
        try:
            turn, turn_dir = case.make_pending()

            class Hooked(FakeAdapter):
                def prepare_stdin(self, td):
                    return Path(td) / "prompt.md"

                def launch_cwd(self, td, work_dir):
                    return Path(td)  # quarantine: cwd is the turn dir

            seen = {}
            real_launch = waiter.spawn.launch

            def spy(argv, cwd, td, stdin_path, env=None):
                seen["cwd"] = Path(cwd)
                seen["stdin"] = Path(stdin_path)
                return real_launch(argv, cwd, td, stdin_path, env=env)

            adapter = Hooked(RESPONSE_SCRIPT)
            argv = adapter.build_command(
                mock.Mock(turn_dir=turn_dir), Path(sys.executable)
            )
            conn = db.connect(paths.ledger_path(case.project))
            try:
                with mock.patch.object(waiter.spawn, "launch", side_effect=spy):
                    done = waiter.execute(conn, turn_dir, turn, adapter, argv, 30)
            finally:
                conn.close()
            self.assertEqual(done.status, "done")
            self.assertEqual(seen["cwd"], turn_dir)  # launch_cwd honored
            self.assertEqual(seen["stdin"], turn_dir / "prompt.md")

            # Preparation failure: agent never launches, turn is failed.
            turn2, turn_dir2 = case.make_pending(turn_id=2)

            class BrokenPrep(FakeAdapter):
                def prepare_stdin(self, td):
                    raise OSError("cannot derive stdin")

            conn = db.connect(paths.ledger_path(case.project))
            try:
                import contextlib as _ctx
                import io as _io

                with _ctx.redirect_stderr(_io.StringIO()):
                    failed = waiter.execute(
                        conn, turn_dir2, turn2, BrokenPrep(RESPONSE_SCRIPT),
                        argv, 30,
                    )
            finally:
                conn.close()
            self.assertEqual(failed.status, "failed")
            self.assertFalse((turn_dir2 / "raw.jsonl").exists())  # never launched
        finally:
            case.tearDown()


class Locate(unittest.TestCase):
    def test_probes_candidates_and_skips_broken(self) -> None:
        broken, working = Path(r"C:\a\agy.exe"), Path(r"C:\b\agy.exe")

        def probe(argv, **kw):
            ok = argv[0] == str(working)
            return mock.Mock(
                returncode=0 if ok else 1,
                stdout="1.1.22" if ok else "",
                stderr="" if ok else "corrupt install",
            )

        with mock.patch.object(spawn, "candidates", return_value=[broken, working]):
            with mock.patch.object(antigravity.subprocess, "run", side_effect=probe):
                path, version = antigravity.locate()
        self.assertEqual((path, version), (working, "1.1.22"))

    def test_nothing_on_path_is_refused(self) -> None:
        with mock.patch.object(spawn, "candidates", return_value=[]):
            with self.assertRaises(DispatchRefused):
                antigravity.locate()


class EffortConflict(unittest.TestCase):
    """agy encodes reasoning effort in the model id and rejects a separate
    --effort whenever a model is named. Both shapes were observed live at
    zero tokens, each costing a recorded `failed` turn."""

    def test_contradicting_suffix_names_the_variant_to_use(self) -> None:
        message = antigravity.effort_conflict("gemini-3.7-flash-high", "low")
        self.assertIn("already encodes", message)
        self.assertIn("gemini-3.7-flash-low", message)

    def test_agreeing_suffix_is_still_refused_as_redundant(self) -> None:
        """agy rejects the pair even when the two agree, so xo cannot let it
        through just because the intent is unambiguous."""
        message = antigravity.effort_conflict("gemini-3.7-flash-high", "high")
        self.assertIn("redundant", message)

    def test_model_without_a_suffix_still_refuses_effort(self) -> None:
        """Observed: `--model claude-sonnet-4-6 --effort low` -> "--effort is
        not supported for model claude-sonnet-4-6". The clash is not limited
        to ids that carry a suffix."""
        message = antigravity.effort_conflict("claude-sonnet-4-6", "low")
        self.assertIn("does not accept --effort", message)

    def test_underscore_and_case_variants_are_recognized(self) -> None:
        self.assertIn("redundant", antigravity.effort_conflict("m_HIGH", "high"))

    def test_no_effort_or_no_model_is_not_a_conflict(self) -> None:
        self.assertIsNone(antigravity.effort_conflict("gemini-3.7-flash-high", None))
        self.assertIsNone(antigravity.effort_conflict(None, "low"))

    def test_build_command_is_the_backstop(self) -> None:
        """Preflight refuses first; build_command must still refuse if a
        caller ever reaches it directly."""
        spec = BuildCommand.spec(
            BuildCommand(), model="gemini-3.7-flash-high", effort="low"
        )
        with self.assertRaises(DispatchRefused):
            antigravity.build_command(spec, Path(r"C:ingy.exe"))

    def test_a_compatible_pair_still_builds(self) -> None:
        spec = BuildCommand.spec(BuildCommand(), model="gemini-3.7-flash-high")
        argv = antigravity.build_command(spec, Path(r"C:ingy.exe"))
        self.assertIn("gemini-3.7-flash-high", argv)
        self.assertNotIn("--effort", argv)


if __name__ == "__main__":
    unittest.main()
