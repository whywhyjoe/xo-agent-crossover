"""Tests for `xo tail` -- the humanized event stream. Spend nothing.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import db, meta, paths, tail_cmd  # noqa: E402
from xo.adapters import codex  # noqa: E402

from .test_phase4 import ProjectCase, dead_pid  # noqa: E402

EVENTS = [
    {"type": "thread.started", "thread_id": "t-42"},
    {"type": "turn.started"},
    {"type": "item.completed", "item": {"type": "reasoning", "text": "thinking  hard\nabout it"}},
    {"type": "item.completed", "item": {"type": "command_execution", "command": "git diff"}},
    {"type": "some.future.event"},
    {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}},
]


class FormatEvent(unittest.TestCase):
    def test_codex_shapes(self) -> None:
        lines = [codex.format_event(e) for e in EVENTS]
        self.assertEqual(lines[0], "session t-42")
        self.assertEqual(lines[1], "turn started")
        self.assertEqual(lines[2], "[reasoning] thinking hard about it")
        self.assertEqual(lines[3], "[command_execution] git diff")
        self.assertEqual(lines[4], "[some.future.event]")
        self.assertIn("tokens in/out: 7/3", lines[5])

    def test_shell_wrapper_is_stripped(self) -> None:
        pwsh = (
            '"C:\\Program Files\\WindowsApps\\Microsoft.PowerShell_7.6.5.0'
            '_arm64__8wekyb3d8bbwe\\pwsh.exe" -Command "git status --short"'
        )
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "command_execution", "command": pwsh}}
        )
        self.assertEqual(line, "[command_execution] git status --short")
        line = codex.format_event(
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "command": "/usr/bin/bash -lc 'rg -n foo'"},
            }
        )
        self.assertEqual(line, "[command_execution] rg -n foo")

    def test_non_read_only_commands_are_marked(self) -> None:
        def line_for(command: str) -> str:
            return codex.format_event(
                {"type": "item.completed", "item": {"type": "command_execution", "command": command}}
            )

        # Chained readers, pipes, and $var assignment all stay unmarked.
        chained = "$lines = Get-Content -LiteralPath 'x.py'; $lines | Select-Object -First 9"
        self.assertEqual(line_for(chained), f"[command_execution] {chained}")
        self.assertTrue(line_for("Remove-Item foo").startswith("[command_execution]! "))
        self.assertTrue(line_for("git push origin main").startswith("[command_execution]! "))
        # A redirect makes any command suspect, and unknown means marked.
        self.assertTrue(line_for("git diff > out.txt").startswith("[command_execution]! "))
        self.assertTrue(line_for("python setup.py").startswith("[command_execution]! "))

    def test_classification_sees_what_elision_removes(self) -> None:
        # A mutation buried in the elided middle must still draw the mark,
        # even when the surviving head+tail fragments look like readers.
        buried = (
            "rg -n aaa " + "x" * 150 + "; Remove-Item victim; rg -n bbb " + "y" * 60
        )
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "command_execution", "command": buried}}
        )
        self.assertIn(" ... ", line)
        self.assertTrue(line.startswith("[command_execution]! "))
        # Control: same shape, no mutation -> elided but unmarked.
        clean = "rg -n aaa " + "x" * 150 + "; rg -n ccc; rg -n bbb " + "y" * 60
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "command_execution", "command": clean}}
        )
        self.assertIn(" ... ", line)
        self.assertTrue(line.startswith("[command_execution] "))

    def test_newlines_and_substitution_cannot_hide_mutations(self) -> None:
        def line_for(command: str) -> str:
            return codex.format_event(
                {"type": "item.completed", "item": {"type": "command_execution", "command": command}}
            )

        # A newline is a statement separator; collapsing it for display
        # must not merge segments for classification.
        line = line_for("Get-Content x\nRemove-Item victim")
        self.assertTrue(line.startswith("[command_execution]! "))
        self.assertIn("Get-Content x Remove-Item victim", line)  # display collapses
        # Evaluative syntax disqualifies even under an allowlisted head.
        self.assertTrue(line_for("Write-Output $(Remove-Item victim)").startswith("[command_execution]! "))
        self.assertTrue(line_for("echo `rm victim`").startswith("[command_execution]! "))
        self.assertTrue(line_for("cat <(delete-helper)").startswith("[command_execution]! "))
        # PowerShell scriptblocks and .NET member calls execute code too.
        self.assertTrue(
            line_for("Write-Output x | Select-Object { Remove-Item victim }").startswith("[command_execution]! ")
        )
        self.assertTrue(
            line_for("Write-Output ([System.IO.File]::Delete('victim'))").startswith("[command_execution]! ")
        )
        # git's write-capable option on a read-only subcommand.
        self.assertTrue(line_for("git diff --output=owned.txt").startswith("[command_execution]! "))

    def test_direct_shell_invocations_are_not_unwrapped(self) -> None:
        def line_for(command: str) -> str:
            return codex.format_event(
                {"type": "item.completed", "item": {"type": "command_execution", "command": command}}
            )

        # No payload flag -> not a wrapper: shown whole and marked.
        self.assertEqual(line_for("bash deploy.sh"), "[command_execution]! bash deploy.sh")
        self.assertEqual(line_for("bash git diff"), "[command_execution]! bash git diff")
        self.assertEqual(line_for("pwsh script.ps1"), "[command_execution]! pwsh script.ps1")
        # Payload flags are per shell: `/c` is cmd's, so to bash it is a
        # script path -- must not strip. To cmd it is a real wrapper.
        self.assertEqual(line_for("bash /c git diff"), "[command_execution]! bash /c git diff")
        self.assertEqual(line_for('cmd /d /s /c "git status"'), "[command_execution] git status")

    def test_boundary_lengths_and_malformed_items_do_not_raise(self) -> None:
        # The elision boundary is exact: whole at 200, elided at 201.
        for length, elided in ((199, False), (200, False), (201, True)):
            command = "rg " + "z" * (length - 3)
            line = codex.format_event(
                {"type": "item.completed", "item": {"type": "command_execution", "command": command}}
            )
            self.assertEqual(" ... " in line, elided, f"length {length}")
            self.assertLessEqual(len(line), len("[command_execution] ") + 200)
            if not elided:
                self.assertTrue(line.endswith(command))
        for weird in (
            {"type": "command_execution"},
            {"type": "command_execution", "command": None},
            {"type": "command_execution", "command": 7, "exit_code": None},
            {"type": "command_execution", "command": "git diff", "exit_code": True},
            {"type": "command_execution", "command": ["ls"], "exit_code": "2"},
        ):
            line = codex.format_event({"type": "item.completed", "item": weird})
            self.assertTrue(line.startswith("[command_execution]"))
            self.assertNotIn("exit", line)  # bool/None/str exit codes render nothing

    def test_nonzero_exit_code_is_shown(self) -> None:
        item = {"type": "command_execution", "command": "git diff", "exit_code": 2}
        line = codex.format_event({"type": "item.completed", "item": item})
        self.assertEqual(line, "[command_execution] git diff  -> exit 2")
        item["exit_code"] = 0
        line = codex.format_event({"type": "item.completed", "item": item})
        self.assertEqual(line, "[command_execution] git diff")

    def test_long_commands_lose_their_middle(self) -> None:
        command = "rg -n pattern " + " ".join(f"file{i}.py" for i in range(60)) + " lastfile.py"
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "command_execution", "command": command}}
        )
        self.assertLess(len(line), 240)
        self.assertIn(" ... ", line)
        self.assertTrue(line.startswith("[command_execution] rg -n pattern"))
        self.assertTrue(line.endswith("lastfile.py"))

    def test_long_step_text_is_truncated(self) -> None:
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "reasoning", "text": "x" * 500}}
        )
        self.assertLess(len(line), 250)
        self.assertTrue(line.endswith("..."))

    def test_agent_message_gets_a_roomier_cap(self) -> None:
        # The message is the payload the tail exists for; it survives far
        # past the 200-char step cap but still cannot flood the pane.
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "agent_message", "text": "x" * 500}}
        )
        self.assertNotIn("...", line)
        self.assertIn("x" * 500, line)
        line = codex.format_event(
            {"type": "item.completed", "item": {"type": "agent_message", "text": "x" * 3000}}
        )
        self.assertLess(len(line), 2100)
        self.assertTrue(line.endswith("..."))

    def test_failed_and_malformed_items(self) -> None:
        self.assertIn("boom", codex.format_event({"type": "turn.failed", "error": "boom"}))
        self.assertEqual(
            codex.format_event({"type": "item.completed", "item": "not-a-dict"}),
            "[item]",
        )
        self.assertIsNone(codex.format_event({"no": "type"}))


class Tail(ProjectCase):
    def tail(self, turn_id: int, follow: bool = False) -> tuple[int, str, str]:
        args = argparse.Namespace(id=turn_id, follow=follow)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with mock.patch.object(tail_cmd, "POLL_SECONDS", 0.05):
                code = tail_cmd.run(args)
        return code, out.getvalue(), err.getvalue()

    def write_events(self, turn_dir: Path, events=EVENTS) -> None:
        (turn_dir / "raw.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8"
        )

    def test_snapshot_prints_the_stream_so_far(self) -> None:
        _, turn_dir = self.make_pending(agent="codex", waiter_pid=os.getpid())
        self.write_events(turn_dir)
        code, out, _ = self.tail(1)
        self.assertEqual(code, 0)
        self.assertIn("session t-42", out)
        self.assertIn("[command_execution] git diff", out)
        self.assertIn("--follow` keeps watching", out)

    def test_snapshot_with_no_output_yet(self) -> None:
        self.make_pending(agent="codex", waiter_pid=os.getpid())
        code, out, _ = self.tail(1)
        self.assertEqual(code, 0)
        self.assertIn("turn 1: pending", out)

    def test_unknown_agent_falls_back_to_bare_types(self) -> None:
        _, turn_dir = self.make_pending(waiter_pid=os.getpid())  # agent "fake"
        self.write_events(turn_dir, [{"type": "thread.started", "thread_id": "t"}])
        code, out, _ = self.tail(1)
        self.assertEqual(code, 0)
        self.assertIn("[thread.started]", out)

    def test_unknown_turn_and_corrupt_path_are_refused(self) -> None:
        code, _, err = self.tail(99)
        self.assertEqual(code, 1)
        self.assertIn("no turn 99", err)

        turn = meta.Turn(
            id=7, ts=meta.utc_now(), agent="fake", kind="note",
            status="pending", sandbox="read-only", turn_dir="../outside",
        )
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, turn)
        finally:
            conn.close()
        code, _, err = self.tail(7)
        self.assertEqual(code, 1)
        self.assertIn("outside", err)

    def test_follow_streams_and_exits_on_completion(self) -> None:
        turn, turn_dir = self.make_pending(agent="codex", waiter_pid=os.getpid())
        raw = turn_dir / "raw.jsonl"
        raw.write_text(json.dumps(EVENTS[0]) + "\n", encoding="utf-8")

        def produce() -> None:
            time.sleep(0.2)
            with open(raw, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(EVENTS[3]) + "\n")
            time.sleep(0.2)
            with open(raw, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(EVENTS[5]) + "\n")
            turn.status = "done"
            meta.write(turn_dir, turn)

        worker = threading.Thread(target=produce)
        worker.start()
        try:
            code, out, _ = self.tail(1, follow=True)
        finally:
            worker.join()
        self.assertEqual(code, 0)
        self.assertIn("session t-42", out)
        self.assertIn("git diff", out)
        self.assertIn("tokens in/out: 7/3", out)
        self.assertIn("turn 1: done", out)

    def test_follow_handles_a_line_split_across_polls(self) -> None:
        turn, turn_dir = self.make_pending(agent="codex", waiter_pid=os.getpid())
        raw = turn_dir / "raw.jsonl"
        payload = json.dumps({"type": "thread.started", "thread_id": "t-split"})

        def produce() -> None:
            with open(raw, "w", encoding="utf-8") as fh:
                fh.write(payload[:10])
                fh.flush()
                time.sleep(0.3)
                fh.write(payload[10:] + "\n")
            time.sleep(0.2)
            turn.status = "done"
            meta.write(turn_dir, turn)

        worker = threading.Thread(target=produce)
        worker.start()
        try:
            code, out, _ = self.tail(1, follow=True)
        finally:
            worker.join()
        self.assertEqual(code, 0)
        self.assertEqual(out.count("t-split"), 1)  # once, not garbled

    def test_follow_exits_when_the_dispatch_dies(self) -> None:
        self.make_pending(agent="codex", waiter_pid=dead_pid())
        code, out, _ = self.tail(1, follow=True)
        self.assertEqual(code, 1)
        self.assertIn("dispatch died", out)


if __name__ == "__main__":
    unittest.main()
