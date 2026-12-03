"""Viewer tests: `xo status --json` (the core affordance) and viewer/server.py.

The viewer is a companion product; these tests hold it to its own rules:
read-only over XO_HOME, tolerant of unreadable turns, honest about pending
turns whose owner is dead.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "viewer"))

import server as viewer  # noqa: E402  (viewer/server.py)
from xo import meta, paths  # noqa: E402

# A pid Windows will not have handed out (beyond the practical pid range),
# so liveness probes report "no such process" and a pending turn with this
# owner is judged stale.
DEAD_PID = 4_000_000


def run_xo(*args: str, cwd: Path, home: Path) -> subprocess.CompletedProcess:
    env = dict(
        os.environ, XO_HOME=str(home), PYTHONPATH=str(REPO), XO_NO_VIEWER="1"
    )
    return subprocess.run(
        [sys.executable, "-m", "xo", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


def write_turn(project: Path, turn_id: int, agent: str, kind: str, **overrides):
    turn_dir = paths.turn_dir(project, turn_id, agent, kind)
    turn = meta.Turn(
        id=turn_id,
        ts=overrides.pop("ts", meta.utc_now()),
        agent=agent,
        kind=kind,
        status=overrides.pop("status", "done"),
        sandbox="read-only",
        turn_dir=f"turns/{paths.turn_dirname(turn_id, agent, kind)}",
        **overrides,
    )
    meta.write(turn_dir, turn)
    return turn_dir, turn


class ViewerBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "xo_home"
        self.repo = root / "proj"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self._prev = os.environ.get("XO_HOME")
        os.environ["XO_HOME"] = str(self.home)
        run_xo("init", cwd=self.repo, home=self.home)
        self.project = self.home / "projects" / paths.key_for(self.repo)

    def tearDown(self) -> None:
        if self._prev is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev
        self._tmp.cleanup()


class StatusJson(ViewerBase):
    def test_status_json_shape(self) -> None:
        write_turn(self.project, 1, "codex", "note", input_tokens=100, output_tokens=7)
        write_turn(self.project, 2, "codex", "review", parent_id=1)
        run_xo("reindex", cwd=self.repo, home=self.home)

        out = run_xo("status", "--json", cwd=self.repo, home=self.home)
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual(payload["project_key"], self.project.name)
        self.assertEqual(payload["pending"], [])
        self.assertEqual([t["id"] for t in payload["recent"]], [2, 1])
        self.assertEqual(payload["recent"][1]["input_tokens"], 100)
        self.assertEqual(payload["recent"][0]["parent_id"], 1)

    def test_status_json_reports_sweep(self) -> None:
        # Pending with a dead owner: the sweep orphans it and says so in JSON.
        write_turn(
            self.project, 1, "codex", "note",
            status="pending", waiter_pid=DEAD_PID, waiter_start=12345,
        )
        run_xo("reindex", cwd=self.repo, home=self.home)

        out = run_xo("status", "--json", cwd=self.repo, home=self.home)
        self.assertEqual(out.returncode, 0, out.stderr)
        payload = json.loads(out.stdout)
        self.assertEqual(payload["swept"], [{"id": 1, "action": "orphaned"}])
        self.assertEqual(payload["pending"], [])
        self.assertEqual(payload["recent"][0]["status"], "orphaned")


class ViewerFunctions(ViewerBase):
    def test_tolerant_loading_and_summary(self) -> None:
        turn_dir, _ = write_turn(
            self.project, 1, "codex", "note", input_tokens=1000, output_tokens=50
        )
        (turn_dir / "prompt.md").write_text("hello", encoding="utf-8")
        (turn_dir / "response.md").write_text("world", encoding="utf-8")
        write_turn(
            self.project, 2, "codex", "review",
            status="pending", waiter_pid=DEAD_PID, waiter_start=1, parent_id=1,
        )
        corrupt = paths.turns_root(self.project) / "0003-codex-note"
        corrupt.mkdir()
        (corrupt / meta.META_FILENAME).write_text("{not json", encoding="utf-8")

        turns, problems = viewer.load_turns_tolerant(self.project)
        self.assertEqual([t.id for t in turns], [1, 2])
        self.assertEqual(len(problems), 1)
        self.assertIn("0003-codex-note", problems[0])

        summary = viewer.project_summary(self.project)
        self.assertEqual(summary["turn_count"], 2)
        self.assertEqual(summary["counts"], {"done": 1, "pending": 1})
        self.assertEqual(summary["stale"], 1)
        self.assertEqual(summary["running"], 0)
        self.assertEqual(summary["input_tokens"], 1000)

        # The stale judgment also rides on the individual turn.
        pending = viewer.annotate(turns[1])
        self.assertTrue(pending["stale"])

    def test_unknown_meta_field_is_version_skew_not_a_problem(self) -> None:
        """A meta field this viewer's xo does not know is ignored, not refused.

        The strict unknown-field check guards the ledger; the viewer is a
        long-lived display process, so a newer xo writing a new field must
        not turn every fresh turn "unreadable" until someone restarts the
        server (which is exactly what happened when `error` landed)."""
        turn_dir, _ = write_turn(self.project, 1, "codex", "note")
        meta_path = turn_dir / meta.META_FILENAME
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        data["from_the_future"] = "a field this build has never heard of"
        meta_path.write_text(json.dumps(data), encoding="utf-8")

        turns, problems = viewer.load_turns_tolerant(self.project)
        self.assertEqual(problems, [])
        self.assertEqual([t.id for t in turns], [1])
        # Still strict where it matters: a missing required field is refused.
        del data["agent"]
        meta_path.write_text(json.dumps(data), encoding="utf-8")
        turns, problems = viewer.load_turns_tolerant(self.project)
        self.assertEqual(turns, [])
        self.assertIn("missing meta fields", problems[0])

    def test_error_reason_reaches_the_api_payload(self) -> None:
        # The recorded why of a failed turn (meta.Turn.error) must survive
        # into the JSON the views render from.
        _, turn = write_turn(
            self.project, 1, "codex", "note",
            status="failed", exit_code=2, error="agent exited 2: no response.md",
        )
        data = viewer.annotate(turn, self.project)
        self.assertEqual(data["error"], "agent exited 2: no response.md")

    def test_turn_detail_and_events(self) -> None:
        turn_dir, turn = write_turn(self.project, 1, "codex", "note")
        (turn_dir / "prompt.md").write_text("the prompt", encoding="utf-8")
        (turn_dir / "response.md").write_text("the response", encoding="utf-8")
        events = [
            {"type": "mystery.event"},
            {"not": "a recognized shape"},
        ]
        (turn_dir / "raw.jsonl").write_text(
            "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
        )

        detail = viewer.turn_detail(self.project, turn)
        self.assertEqual(detail["prompt"]["text"], "the prompt")
        self.assertEqual(detail["response"]["text"], "the response")
        self.assertIsNone(detail["diff"])

        out = viewer.events_since(self.project, turn, 0)
        self.assertEqual(out["lines"], ["[mystery.event]"])
        self.assertGreater(out["offset"], 0)
        # Incremental: nothing new means no lines, same offset.
        again = viewer.events_since(self.project, turn, out["offset"])
        self.assertEqual(again["lines"], [])
        self.assertEqual(again["offset"], out["offset"])

    def test_previews_only_on_request_and_cached(self) -> None:
        # Review 44 #6: heads ride the listing only when asked for, and a
        # second read of an unchanged file comes from the mtime cache.
        turn_dir, turn = write_turn(self.project, 1, "codex", "note")
        (turn_dir / "prompt.md").write_text("the prompt", encoding="utf-8")
        plain = viewer.annotate(turn, self.project)
        self.assertNotIn("prompt_head", plain)
        with_previews = viewer.annotate(turn, self.project, previews=True)
        self.assertEqual(with_previews["prompt_head"], "the prompt")
        key = str(turn_dir / "prompt.md")
        self.assertIn(key, viewer._head_cache)
        viewer._head_cache[key] = (viewer._head_cache[key][0], "CACHED")
        self.assertEqual(
            viewer.annotate(turn, self.project, previews=True)["prompt_head"],
            "CACHED",
        )

    def test_load_turn_direct_lookup(self) -> None:
        write_turn(self.project, 1, "codex", "note")
        write_turn(self.project, 2, "antigravity", "rebuttal", parent_id=1)
        found = viewer.load_turn(self.project, 2)
        self.assertEqual(found.agent, "antigravity")
        self.assertIsNone(viewer.load_turn(self.project, 99))

    def test_load_turn_survives_corrupt_prefix_sibling(self) -> None:
        # Re-review 48 #3: a broken directory sharing the id prefix must
        # not mask the valid turn.
        write_turn(self.project, 7, "codex", "note")
        bad = paths.turns_root(self.project) / "0007-aaa-broken"
        bad.mkdir()
        (bad / meta.META_FILENAME).write_text("{corrupt", encoding="utf-8")
        found = viewer.load_turn(self.project, 7)
        self.assertIsNotNone(found)
        self.assertEqual(found.agent, "codex")

    def test_meta_cache_misses_on_same_mtime_replacement(self) -> None:
        # Re-review 48 #2: an atomic replace that preserves the mtime must
        # not pin a stale record -- size/inode are part of the cache key.
        import os as os_mod

        turn_dir, _ = write_turn(self.project, 1, "codex", "note", status="pending")
        first = viewer._read_meta_cached(turn_dir)
        self.assertEqual(first.status, "pending")
        meta_file = turn_dir / meta.META_FILENAME
        stat = meta_file.stat()
        done = meta.read(turn_dir)
        done.status = "done"
        done.exit_code = 0
        meta.write(turn_dir, done)  # atomic replace -> new inode
        os_mod.utime(meta_file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertEqual(viewer._read_meta_cached(turn_dir).status, "done")

    def test_giant_files_read_bounded(self) -> None:
        turn_dir, turn = write_turn(self.project, 1, "codex", "note")
        (turn_dir / "response.md").write_bytes(b"x" * (viewer.TEXT_CAP + 4096))
        detail = viewer.turn_detail(self.project, turn)
        self.assertTrue(detail["response"]["truncated"])
        self.assertEqual(len(detail["response"]["text"]), viewer.TEXT_CAP)

    def test_crafted_turn_dir_is_refused(self) -> None:
        # Review 44 #2: a meta.json whose turn_dir points elsewhere must be
        # refused, never resolved -- otherwise the API serves files from
        # outside XO_HOME.
        import json as json_mod

        turn_dir, turn = write_turn(self.project, 1, "codex", "note")
        payload = json_mod.loads(
            (turn_dir / meta.META_FILENAME).read_text(encoding="utf-8")
        )
        payload["turn_dir"] = "../../../outside"
        (turn_dir / meta.META_FILENAME).write_text(
            json_mod.dumps(payload), encoding="utf-8"
        )
        turns, problems = viewer.load_turns_tolerant(self.project)
        self.assertEqual(turns, [])
        self.assertEqual(len(problems), 1)
        self.assertIn("refused", problems[0])

    def test_resolve_project_refuses_traversal(self) -> None:
        self.assertIsNone(viewer.resolve_project(".."))
        self.assertIsNone(viewer.resolve_project("nope-00000000"))
        self.assertIsNotNone(viewer.resolve_project(self.project.name))


class ViewerHttp(ViewerBase):
    def setUp(self) -> None:
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), viewer.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        super().tearDown()

    def get(self, path: str):
        with urllib.request.urlopen(self.base + path) as res:
            return res.status, res.read()

    def test_end_to_end(self) -> None:
        turn_dir, _ = write_turn(self.project, 1, "codex", "note")
        (turn_dir / "response.md").write_text("done deal", encoding="utf-8")

        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"xo viewer", body)

        status, body = self.get("/api/projects")
        self.assertEqual(status, 200)
        projects = json.loads(body)["projects"]
        self.assertEqual([p["key"] for p in projects], [self.project.name])

        key = self.project.name
        status, body = self.get(f"/api/projects/{key}/turns")
        self.assertEqual(json.loads(body)["turns"][0]["id"], 1)

        status, body = self.get(f"/api/projects/{key}/turns/1")
        self.assertEqual(json.loads(body)["response"]["text"], "done deal")

        status, body = self.get(f"/api/projects/{key}/turns/1/events?offset=0")
        self.assertEqual(json.loads(body)["lines"], [])

        # /api/me identifies the serving process (re-review 48 #1).
        status, body = self.get("/api/me")
        self.assertEqual(json.loads(body)["pid"], os.getpid())

    def test_unknown_routes_are_404(self) -> None:
        for path in (
            "/api/projects/no-such-project/turns",
            "/api/projects/%2e%2e/turns",
            f"/api/projects/{self.project.name}/turns/99",
            "/etc/passwd",
        ):
            try:
                status, _ = self.get(path)
            except urllib.error.HTTPError as exc:
                status = exc.code
            self.assertEqual(status, 404, path)


def _stamp(seconds_ago: float) -> str:
    from datetime import datetime, timedelta, timezone

    return (datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class LastActivity(ViewerBase):
    """Default order everywhere is LAST ACTIVITY, newest first (operator,
    2026-09-04): a review that started an hour ago but wrote an event a
    moment ago outranks a turn created later that finished long ago."""

    def test_a_busy_older_pending_turn_outranks_a_newer_finished_one(self) -> None:
        import time

        old_dir, old = write_turn(
            self.project, 1, "claude", "review_request",
            status="pending", ts=_stamp(3600), waiter_pid=DEAD_PID,
        )
        new_dir, new = write_turn(
            self.project, 2, "codex", "note", status="done", ts=_stamp(600)
        )
        # The finished turn finished 5 minutes ago...
        (new_dir / "response.md").write_text("done\n", encoding="utf-8")
        finished = time.time() - 300
        os.utime(new_dir / "response.md", (finished, finished))
        # ...and the old pending turn wrote an event just now.
        (old_dir / "raw.jsonl").write_text('{"type":"system","subtype":"init"}\n', encoding="utf-8")

        a_old = viewer.annotate(old, self.project)
        a_new = viewer.annotate(new, self.project)
        self.assertGreater(a_old["last_activity_ts"], a_new["last_activity_ts"])
        self.assertGreater(a_old["last_activity_ts"], old.ts)  # not creation time
        self.assertGreater(a_new["last_activity_ts"], new.ts)  # finish, not creation
        summary = viewer.project_summary(self.project)
        self.assertEqual(summary["last_activity_ts"], a_old["last_activity_ts"])
        self.assertEqual(summary["last_ts"], new.ts)  # compatibility: newest CREATED turn
        # ...and the activity summary the overview renders is the BUSY turn,
        # not merely the newest-created one: saying "1 running" while showing
        # a finished turn's status and response head is a lie about which
        # turn is running (codex review, 2026-09-04).
        self.assertEqual(summary["last_turn"]["id"], old.id)
        self.assertEqual(summary["last_turn"]["status"], "pending")
        # The API carries the field on every listed turn.
        listing = [viewer.annotate(t, self.project) for t in viewer.load_turns_tolerant(self.project)[0]]
        self.assertTrue(all("last_activity_ts" in t for t in listing))

    def test_a_turn_with_no_files_reports_its_creation_time(self) -> None:
        _, turn = write_turn(self.project, 1, "codex", "note", status="failed", ts=_stamp(50))
        a = viewer.annotate(turn, self.project)
        # meta.json was just written, so the finish time is "now"; the
        # stamp is ISO UTC and never earlier than ts.
        self.assertRegex(a["last_activity_ts"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertGreaterEqual(a["last_activity_ts"], turn.ts)


class ModelSeen(ViewerBase):
    """"Claude default" only until the answer is known: with meta.model
    null, the server reads the adapter's first init event from raw.jsonl
    (stat-cached) and the page shows the real model as "chose <model>".
    Nothing is written."""

    INIT = '{"type":"system","subtype":"init","session_id":"s","model":"claude-opus-5","tools":[]}\n'

    def test_pending_turn_with_an_init_event_reports_the_model(self) -> None:
        turn_dir, turn = write_turn(
            self.project, 1, "claude", "review_request", status="pending", waiter_pid=DEAD_PID
        )
        (turn_dir / "raw.jsonl").write_text(self.INIT, encoding="utf-8")
        a = viewer.annotate(turn, self.project)
        self.assertIsNone(a["model"])
        self.assertEqual(a["model_seen"], "claude-opus-5")
        self.assertIsNone(meta.read(turn_dir).model)  # read-only: the record is untouched

    def test_without_an_init_event_or_file_the_default_stands(self) -> None:
        turn_dir, turn = write_turn(self.project, 1, "claude", "note", status="timeout")
        self.assertIsNone(viewer.annotate(turn, self.project)["model_seen"])
        (turn_dir / "raw.jsonl").write_text('{"type":"rate_limit_event"}\n', encoding="utf-8")
        viewer._early_model_cache.clear()
        self.assertIsNone(viewer.annotate(turn, self.project)["model_seen"])

    def test_a_dispatched_model_is_never_second_guessed(self) -> None:
        turn_dir, turn = write_turn(
            self.project, 1, "claude", "note", status="pending", waiter_pid=DEAD_PID,
            model="claude-sonnet-4-5",
        )
        (turn_dir / "raw.jsonl").write_text(self.INIT, encoding="utf-8")
        a = viewer.annotate(turn, self.project)
        self.assertEqual(a["model"], "claude-sonnet-4-5")
        self.assertNotIn("model_seen", a)

    def test_the_peek_is_cached_on_the_file_stamp(self) -> None:
        turn_dir, turn = write_turn(
            self.project, 1, "claude", "note", status="pending", waiter_pid=DEAD_PID
        )
        (turn_dir / "raw.jsonl").write_text(self.INIT, encoding="utf-8")
        viewer.annotate(turn, self.project)
        with mock.patch("xo.adapters.claude.early_model", side_effect=AssertionError("re-read")):
            self.assertEqual(viewer.annotate(turn, self.project)["model_seen"], "claude-opus-5")

    def test_a_rewritten_raw_jsonl_invalidates_the_cached_peek(self) -> None:
        """The other half of the cache: a hit that can never miss is a
        stale display. A pending turn's raw.jsonl grows under the poll, so
        a changed file must re-peek (codex review, 2026-09-04)."""
        turn_dir, turn = write_turn(
            self.project, 1, "claude", "note", status="pending", waiter_pid=DEAD_PID
        )
        raw = turn_dir / "raw.jsonl"
        raw.write_text(self.INIT, encoding="utf-8")
        before = viewer._stat_key(raw.stat())
        self.assertEqual(viewer.annotate(turn, self.project)["model_seen"], "claude-opus-5")
        # A different model, a different length: the (mtime, size, inode)
        # stamp cannot be the same one the peek was cached under.
        raw.write_text(self.INIT.replace("claude-opus-5", "claude-sonnet-4-5"), encoding="utf-8")
        self.assertNotEqual(viewer._stat_key(raw.stat()), before)
        self.assertEqual(viewer.annotate(turn, self.project)["model_seen"], "claude-sonnet-4-5")


class CachedInputSplit(ViewerBase):
    """`input_tokens` is everything submitted; `cached_input_tokens` is the
    part the vendor served from its prompt cache. Fresh (input - cached) is
    computed where it is displayed and never stored, so the summary only has
    to carry the two raw figures -- and must not invent the second one."""

    def test_summary_sums_the_split_over_the_turns_that_report_one(self) -> None:
        write_turn(
            self.project, 1, "codex", "note",
            input_tokens=2_797_412, output_tokens=22_232,
            cached_input_tokens=2_644_864,
        )
        write_turn(
            self.project, 2, "codex", "review",
            input_tokens=1_000, output_tokens=50, cached_input_tokens=400,
        )
        summary = viewer.project_summary(self.project)
        self.assertEqual(summary["input_tokens"], 2_798_412)
        self.assertEqual(summary["cached_input_tokens"], 2_645_264)

    def test_a_mixed_project_reports_no_aggregate_split(self) -> None:
        """One counted turn without a split makes the aggregate None: a
        partial cached sum beside the whole project's total reads as "the
        rest was fresh" (seen live: 19.8M with an 8k fresh figure that
        belonged to a single turn). Turns with no input at all (a failed
        dispatch) do not count against it."""
        write_turn(
            self.project, 1, "codex", "note",
            input_tokens=1_000, output_tokens=10, cached_input_tokens=600,
        )
        write_turn(  # antigravity-shaped: submitted known, split not reported
            self.project, 2, "antigravity", "note",
            input_tokens=5_000, output_tokens=20,
        )
        summary = viewer.project_summary(self.project)
        self.assertEqual(summary["input_tokens"], 6_000)
        self.assertIsNone(summary["cached_input_tokens"])
        # A turn that recorded no tokens at all leaves the aggregate alone.
        write_turn(self.project, 3, "codex", "note", status="failed")
        write_turn(
            self.project, 4, "codex", "note",
            input_tokens=2_000, output_tokens=5, cached_input_tokens=1_500,
        )
        (self.project / "turns" / "0002-antigravity-note").rename(
            self.project / "turns" / "0002-antigravity-note.gone"
        )
        summary = viewer.project_summary(self.project)
        self.assertEqual(summary["cached_input_tokens"], 2_100)

    def test_no_turn_reports_a_split_and_the_summary_says_none(self) -> None:
        """None, never 0: a project of antigravity turns shows no fresh
        figure at all rather than claiming every token was fresh."""
        write_turn(
            self.project, 1, "antigravity", "note",
            input_tokens=5_000, output_tokens=20,
        )
        summary = viewer.project_summary(self.project)
        self.assertEqual(summary["input_tokens"], 5_000)
        self.assertIsNone(summary["cached_input_tokens"])


class PageContract(unittest.TestCase):
    """viewer/index.html is browser code with no JS test runner in this
    stdlib-only suite; its pure functions were exercised by hand in the
    served page when they landed (commit message, chunk 4 of the
    2026-09-04 unattended build). What CAN be pinned from Python is the
    contract between the adapter's tags and the page: a rename on either
    side must fail here, not in the browser."""

    def test_claude_thinking_tags_have_their_own_styles(self) -> None:
        from xo.adapters import claude

        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        for tag in (claude.THINKING_TAG, claude.THINKING_TOKENS_TAG):
            self.assertIn(".ev-" + tag.strip("[]") + " ", index)
        # The pulse regex the collapse keys on must match what the
        # adapter emits: the exact subagent prefix, the total, the delta.
        self.assertIn("/^(    \\| )?\\[thinking_tokens\\] (\\d+)(?: \\+(\\d+))?$/", index)
        self.assertEqual(claude.format_event(
            {"type": "system", "subtype": "thinking_tokens",
             "estimated_tokens": 42, "estimated_tokens_delta": 42}),
            claude.THINKING_TOKENS_TAG + " 42 +42")
        # The restyle itself (review B: "selectors exist" pinned nothing):
        # a summary carries agent_message prominence, the pulse is faint.
        self.assertIn(".ev-thinking > .ev-tag { color: var(--accent); }", index)
        self.assertIn(".ev-thinking { color: var(--fg); }", index)
        self.assertIn(".ev-thinking_tokens { color: var(--faint); font-style: italic; }", index)

    def test_the_collapse_is_a_pure_function_over_the_line_array(self) -> None:
        # The replay landmine: the box must be rendered FROM eventState.lines
        # by collapseEvents on every poll, never appended line by line.
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn("function collapseEvents(lines)", index)
        self.assertIn("renderEventRows(box, collapseEvents(eventState.lines))", index)
        self.assertNotIn("box.append(eventLineEl(line))", index)

    def test_every_input_token_render_site_goes_through_fmtInput(self) -> None:
        """The DOM behaviour -- what the cells actually read, and the title
        attribute -- was verified BY HAND in the served page; this
        stdlib-only suite runs no browser. What Python can pin is that the
        one helper exists and that each render site calls it, so a site
        that quietly reverts to the bare submitted total (the alarming
        number the operator asked us to stop showing alone) fails here."""
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn("function fmtInput(", index)
        self.assertIn("function freshTokens(", index)
        # turns table, "tokens in / out" cell (the one beside the token bar)
        self.assertIn(
            '              fmtInput(t) + " / " + fmtTokens(t.output_tokens)))',
            index,
        )
        # the turn view's answer footer (one per turn in the conversation)
        self.assertIn(
            'fmtInput(t) + " in · " + fmtTokens(t.output_tokens) + " out"',
            index,
        )
        # the project table row, and the project feed card
        self.assertIn('fmtInput(p) + " / " + fmtTokens(p.output_tokens)))', index)
        self.assertIn(
            'p.turn_count ? fmtInput(p) + " / " + fmtTokens(p.output_tokens) : "—"',
            index,
        )
        # the feed card head shows the input figure alone -- still split
        self.assertIn('el("span", { class: "mono faint" }, fmtInput(t))', index)
        # ...and no site is left rendering the bare submitted total as text
        self.assertNotIn("fmtTokens(t.input_tokens) +", index)
        self.assertNotIn("fmtTokens(p.input_tokens) +", index)

    def test_the_default_order_and_the_model_tooltip_are_pinned(self) -> None:
        """Behaviour verified BY HAND in the served page (the sort is a
        DOM ordering, the tooltip a title attribute, and this stdlib-only
        suite runs no browser). What Python can pin is the source of both:
        the default-sort literal, and the tooltip function plus the
        "chose <model>" wording that carries model_seen into the page.
        A rename or a quiet change of default lands here."""
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn(
            'const DEFAULT_SORT = { projects: { col: "last", dir: -1 },'
            ' turns: { col: "activity", dir: -1 } };',
            index,
        )
        self.assertIn("function modelTitle(t)", index)
        self.assertIn('"chose " + info.model', index)

    def test_archive_hides_only_until_new_activity(self) -> None:
        """Behaviour verified BY HAND in the served page (localStorage and
        DOM; no browser here): a legacy bare-array list migrates to
        {key: archivedAtISO} stamped now, a project active after its stamp
        comes back and loses its entry, and stamps compare as instants.
        Python pins the source of each, so a revert to the hide-forever
        Set -- the 2026-10-06 "review never showed up" bug -- fails here."""
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn("function archivedMap()", index)
        self.assertIn("if (Array.isArray(raw)) {", index)
        self.assertIn("for (const k of raw) if (typeof k === \"string\") map[k] = now;", index)
        self.assertIn("function stillArchived(p, archivedAt)", index)
        self.assertIn("return !(since > Date.parse(archivedAt));", index)
        self.assertIn("if (stillArchived(p, archived[p.key])) return false;", index)
        self.assertIn("delete archived[p.key];", index)
        self.assertIn("if (resurfaced) saveArchive(archived);", index)
        self.assertNotIn("archivedSet", index)


if __name__ == "__main__":
    unittest.main()
