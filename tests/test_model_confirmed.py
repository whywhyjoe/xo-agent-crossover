"""`model_confirmed`: did the vendor's own record name the model that ran?

Evidence is what each vendor writes for itself -- claude's and
antigravity's init event, codex's session log under `$CODEX_HOME/sessions`
-- never the model's answer about itself. `waiter.reconcile_model` is the
one rule every way out of a dispatch uses. Fixtures copy real shapes
(codex-cli 0.156.1, agy 1.1.x); no CLI runs and nothing is spent.

Run: python -m unittest tests.test_model_confirmed -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import db, liveness, meta, paths, waiter  # noqa: E402
from xo.adapters import REGISTRY, antigravity, codex  # noqa: E402
from xo.adapters.base import PASSED_FLAGS  # noqa: E402

from .test_phase2 import RESPONSE_SCRIPT, FakeAdapter  # noqa: E402
from .test_phase4 import ProjectCase, dead_pid  # noqa: E402

THREAD = "01a1234a-f9c0-7412-aa39-e26ec05abee7"


def session_meta(thread_id=THREAD, originator="codex_exec") -> str:
    return json.dumps({"type": "session_meta", "payload": {
        "id": thread_id, "originator": originator, "cli_version": "0.156.1",
        "base_instructions": {"text": "x" * 5000}}})


def turn_context(model="gpt-6-sol", effort="low") -> str:
    return json.dumps({"type": "turn_context", "payload": {"model": model, "effort": effort}})


class CodexSessionRecord(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "codex_home"
        self.turn_dir = root / "turn"
        self.turn_dir.mkdir()
        (self.turn_dir / "raw.jsonl").write_text(
            json.dumps({"type": "thread.started", "thread_id": THREAD}) + "\n"
            + json.dumps({"type": "turn.started"}) + "\n", encoding="utf-8")
        self._env = mock.patch.dict(os.environ, {"CODEX_HOME": str(self.home)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def rollout(self, *lines: str, day: str = "09", thread_id: str = THREAD) -> None:
        folder = self.home / "sessions" / "2026" / "10" / day
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"rollout-2026-10-{day}T20-51-18-{thread_id}.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")

    def test_reads_the_model_that_ran(self) -> None:
        self.rollout(session_meta(), turn_context())
        self.assertEqual(codex.early_model(self.turn_dir), "gpt-6-sol")

    def test_an_older_day_folder_is_found(self) -> None:
        self.rollout(session_meta(), turn_context(), day="08")
        (self.home / "sessions" / "2026" / "10" / "09").mkdir(parents=True)
        self.assertEqual(codex.early_model(self.turn_dir), "gpt-6-sol")

    def test_a_turn_recovered_weeks_later_still_finds_its_record(self) -> None:
        """Codex review, turn 72: the newest-7-days walk alone missed it."""
        (self.turn_dir / "meta.json").write_text(
            json.dumps({"ts": "2026-08-01T23:30:00Z"}), encoding="utf-8")
        folder = self.home / "sessions" / "2026" / "08" / "02"  # local date: next day
        folder.mkdir(parents=True)
        (folder / f"rollout-2026-08-02T00-30-00-{THREAD}.jsonl").write_text(
            session_meta() + "\n" + turn_context() + "\n", encoding="utf-8")
        for day in range(1, 10):
            (self.home / "sessions" / "2026" / "10" / f"{day:02d}").mkdir(parents=True)
        self.assertEqual(codex.early_model(self.turn_dir), "gpt-6-sol")

    def test_a_record_for_another_thread_is_not_evidence(self) -> None:
        self.rollout(session_meta(thread_id="someone-else"), turn_context())
        self.assertIsNone(codex.early_model(self.turn_dir))

    def test_a_desktop_session_is_not_evidence(self) -> None:
        self.rollout(session_meta(originator="Codex Desktop"), turn_context())
        self.assertIsNone(codex.early_model(self.turn_dir))

    def test_turn_context_before_session_meta_is_not_evidence(self) -> None:
        self.rollout(turn_context(), session_meta())
        self.assertIsNone(codex.early_model(self.turn_dir))

    def test_no_record_no_stream_no_answer(self) -> None:
        self.assertIsNone(codex.early_model(self.turn_dir))
        (self.turn_dir / "raw.jsonl").unlink()
        self.assertIsNone(codex.early_model(self.turn_dir))


class AntigravityInit(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.turn_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reads_the_nested_init_model(self) -> None:
        (self.turn_dir / "raw.jsonl").write_text(json.dumps({
            "event": "init", "conversation_id": "c-1",
            "init": {"model": "gemini-3.8-flash-high", "cwd": "C:\\x"}}) + "\n",
            encoding="utf-8")
        self.assertEqual(antigravity.early_model(self.turn_dir), "gemini-3.8-flash-high")

    def test_junk_is_not_a_name(self) -> None:
        for init in (None, "gemini", {}, {"model": ""}, {"model": 7}):
            (self.turn_dir / "raw.jsonl").write_text(
                json.dumps({"event": "init", "init": init}) + "\n", encoding="utf-8")
            self.assertIsNone(antigravity.early_model(self.turn_dir), init)


class Says:
    """An adapter whose vendor record names `model` (or nothing)."""

    def __init__(self, model=None):
        self.model = model

    def early_model(self, turn_dir):
        return self.model


class Reconcile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.turn_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def turn(self, agent="codex", **over) -> meta.Turn:
        fields = dict(id=1, ts=meta.utc_now(), agent=agent, kind="note",
                      status="done", sandbox="read-only", turn_dir="turns/0001-x")
        fields.update(over)
        return meta.Turn(**fields)

    def passed(self, model) -> None:
        (self.turn_dir / PASSED_FLAGS).write_text(
            json.dumps({"model": model, "effort": None}), encoding="utf-8")

    def reconcile(self, turn, adapter, result=None) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            waiter.reconcile_model(turn, adapter, self.turn_dir, result)

    def log(self) -> str:
        path = self.turn_dir / "xo.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_an_empty_record_takes_the_evidence_confirmed(self) -> None:
        turn = self.turn()
        self.reconcile(turn, Says("gpt-6-sol"))
        self.assertEqual((turn.model, turn.model_confirmed), ("gpt-6-sol", True))

    def test_a_completion_record_name_fills_but_never_confirms(self) -> None:
        turn = self.turn(agent="claude")
        self.reconcile(turn, Says(None), SimpleNamespace(model="claude-haiku-5"))
        self.assertEqual((turn.model, turn.model_confirmed), ("claude-haiku-5", None))

    def test_a_match_confirms(self) -> None:
        turn = self.turn(model="GPT-6-sol")
        self.passed("GPT-6-sol")
        self.reconcile(turn, Says("gpt-6-sol"))
        self.assertIs(turn.model_confirmed, True)

    def test_a_variant_tag_is_the_same_model(self) -> None:
        turn = self.turn(agent="claude", model="claude-opus-5-5")
        self.passed("claude-opus-5-5")
        self.reconcile(turn, Says("claude-opus-5-5[1m]"))
        self.assertIs(turn.model_confirmed, True)

    def test_a_requested_variant_must_be_reported_as_that_variant(self) -> None:
        """Codex review, turn 72: stripping the tag on both sides confirmed a
        `[1m]` request answered by the plain model."""
        for reported in ("claude-opus-5-5", "claude-opus-5-5[200k]"):
            with self.subTest(reported=reported):
                turn = self.turn(agent="claude", model="claude-opus-5-5[1m]")
                self.passed("claude-opus-5-5[1m]")
                self.reconcile(turn, Says(reported))
                self.assertIs(turn.model_confirmed, False)

    def test_a_prefix_is_not_a_match(self) -> None:
        turn = self.turn(agent="claude", model="claude-opus")
        self.passed("claude-opus")
        self.reconcile(turn, Says("claude-opus-5-5"))
        self.assertIs(turn.model_confirmed, False)

    def test_a_requested_model_is_kept_when_something_else_ran(self) -> None:
        turn = self.turn(model="gpt-6-sol")
        self.passed("gpt-6-sol")
        self.reconcile(turn, Says("gpt-6-astra"))
        self.assertEqual((turn.model, turn.model_confirmed), ("gpt-6-sol", False))
        self.assertIn("asked for 'gpt-6-sol'", self.log())
        self.assertIn("'gpt-6-astra' ran", self.log())

    def test_a_config_guess_is_replaced_by_what_ran(self) -> None:
        """The Codex Desktop case: config.toml said one model, the session
        record says another. The record is what ran."""
        turn = self.turn(model="gpt-6-astra")  # read from config.toml, not passed
        self.reconcile(turn, Says("gpt-6.1-sol"))
        self.assertEqual((turn.model, turn.model_confirmed), ("gpt-6.1-sol", True))
        self.assertIn("config files suggested 'gpt-6-astra'", self.log())

    def test_an_older_claude_turn_counts_as_requested(self) -> None:
        turn = self.turn(agent="claude", model="claude-opus-5-5")  # no flags file
        self.reconcile(turn, Says("claude-sonnet-5-5"))
        self.assertEqual((turn.model, turn.model_confirmed), ("claude-opus-5-5", False))

    def test_no_evidence_makes_no_claim(self) -> None:
        turn = self.turn(model="gpt-6-sol")
        self.reconcile(turn, Says(None))
        self.assertEqual((turn.model, turn.model_confirmed), ("gpt-6-sol", None))

    def test_a_broken_hook_makes_no_claim(self) -> None:
        class Broken:
            def early_model(self, turn_dir):
                raise RuntimeError("boom")

        turn = self.turn(model="gpt-6-sol")
        self.reconcile(turn, Broken())
        self.assertEqual((turn.model, turn.model_confirmed), ("gpt-6-sol", None))


class Reports(FakeAdapter):
    def __init__(self, says, script=RESPONSE_SCRIPT):
        super().__init__(script)
        self.says = says

    def early_model(self, turn_dir):
        return self.says


class EveryWayOut(ProjectCase):
    """Finalize, failure and the sweep all record the same verdict, and the
    ledger row agrees with meta.json."""

    def check(self, status: str, model: str, confirmed: bool | None) -> None:
        row = self.row(1)
        self.assertEqual((row.status, row.model), (status, model))
        self.assertEqual(None if row.model_confirmed is None else bool(row.model_confirmed),
                         confirmed)
        on_disk = meta.read(meta.resolve_turn_dir(self.project, row))
        self.assertEqual(on_disk.model_confirmed, confirmed)

    def run_waiter(self, adapter) -> None:
        _, turn_dir = self.make_pending()
        (turn_dir / "prompt.md").write_text("pong?", encoding="utf-8")
        with mock.patch.dict(REGISTRY, {"fake": adapter}):
            with contextlib.redirect_stderr(io.StringIO()):
                waiter.run(self.project, turn_dir, 30)

    def test_a_finished_run(self) -> None:
        self.run_waiter(Reports("vend-m"))
        self.check("done", "vend-m", True)

    def test_a_failed_run(self) -> None:
        self.run_waiter(Reports("vend-m", "import sys; sys.exit(1)"))
        self.check("failed", "vend-m", True)

    def test_an_orphan(self) -> None:
        _, turn_dir = self.make_pending(waiter_pid=dead_pid())
        (turn_dir / "raw.jsonl").write_text("", encoding="utf-8")
        conn = db.connect(paths.ledger_path(self.project))
        try:
            with mock.patch.dict(REGISTRY, {"fake": Reports("vend-m")}):
                with contextlib.redirect_stderr(io.StringIO()):
                    actions = liveness.sweep(conn, self.project, only_id=1)
        finally:
            conn.close()
        self.assertEqual([a for _, a in actions], ["orphaned"])
        self.check("orphaned", "vend-m", True)

    def test_meta_json_from_before_the_field_reads_as_none(self) -> None:
        _, turn_dir = self.make_pending()
        data = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
        data.pop("model_confirmed", None)
        (turn_dir / "meta.json").write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(meta.read(turn_dir).model_confirmed)


if __name__ == "__main__":
    unittest.main()
