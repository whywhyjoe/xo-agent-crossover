"""The viewer's `fix` link: POST /api/fix (operator decision, 2026-09-04;
PLAN-viewer-fix-link.md). No claude.exe is ever run by this suite -- the
launcher is mocked at `fix.launch` for the HTTP tests and at
`subprocess.Popen` for the launcher's own test."""

from __future__ import annotations

import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "viewer"))

import fix  # noqa: E402  (viewer/fix.py)
import server as viewer  # noqa: E402  (viewer/server.py)
from tests.test_viewer import DEAD_PID, ViewerHttp, write_turn  # noqa: E402


class FixBase(ViewerHttp):
    def setUp(self) -> None:
        super().setUp()
        # A fresh limiter per test: the module-level one remembers launches.
        self._limiter = fix.LIMITER
        fix.LIMITER = fix.RateLimiter()
        self.launched: list[tuple[Path, Path]] = []

        def fake_launch(clone, prompt_file, binary=None):
            self.launched.append((Path(clone), Path(prompt_file)))
            return 4242

        self._patch = mock.patch.object(fix, "launch", fake_launch)
        self._patch.start()
        # Prompt files land in the test's own tempdir, not the real %TEMP%.
        scratch = self.home.parent / "fixtmp"
        scratch.mkdir()
        self._patch_tmp = mock.patch.object(
            fix, "prompt_path", lambda key, item: scratch / f"xo-fix-{key}-{item}.md"
        )
        self._patch_tmp.start()

    def tearDown(self) -> None:
        self._patch_tmp.stop()
        self._patch.stop()
        fix.LIMITER = self._limiter
        super().tearDown()

    def post(self, body, *, origin=None, token=None, ctype="application/json", raw=None):
        data = raw if raw is not None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + "/api/fix", data=data, method="POST")
        if ctype:
            req.add_header("Content-Type", ctype)
        if origin is not None:
            req.add_header("Origin", origin)
        if token is not None:
            req.add_header(fix.TOKEN_HEADER, token)
        try:
            with urllib.request.urlopen(req) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def ok(self, body, **kw):
        kw.setdefault("origin", self.base)
        kw.setdefault("token", fix.TOKEN)
        return self.post(body, **kw)

    def prompt_text(self) -> str:
        self.assertEqual(len(self.launched), 1)
        return self.launched[0][1].read_text(encoding="utf-8")


class Token(FixBase):
    def test_the_served_page_carries_the_token_and_api_me_does_not(self) -> None:
        _, page = self.get("/")
        self.assertIn(f'<meta name="{fix.TOKEN_META}" content="{fix.TOKEN}">'.encode(), page)
        self.assertNotIn(fix.TOKEN_PLACEHOLDER.encode(), page)
        _, me = self.get("/api/me")
        self.assertNotIn(fix.TOKEN.encode(), me)
        self.assertNotIn(b"token", me)

    def test_no_cors_header_ever(self) -> None:
        for path in ("/", "/api/me", "/api/projects"):
            with urllib.request.urlopen(self.base + path) as res:
                for name in res.headers:
                    self.assertFalse(name.lower().startswith("access-control"), (path, name))


class Refusals(FixBase):
    def setUp(self) -> None:
        super().setUp()
        write_turn(self.project, 1, "codex", "note", status="failed", error="boom")
        self.body = {"project": self.project.name, "turn": 1}

    def test_get_is_405(self) -> None:
        try:
            status, _ = self.get("/api/fix")
        except urllib.error.HTTPError as exc:
            status = exc.code
        self.assertEqual(status, 405)

    def test_origin_and_token_are_both_required(self) -> None:
        cases = {
            "no origin": dict(origin=None, token=fix.TOKEN),
            "foreign origin": dict(origin="http://evil.example", token=fix.TOKEN),
            "wrong port": dict(origin="http://127.0.0.1:1", token=fix.TOKEN),
            "no token": dict(origin=self.base, token=None),
            "wrong token": dict(origin=self.base, token="x" * len(fix.TOKEN)),
        }
        for label, kw in cases.items():
            status, data = self.post(self.body, **kw)
            self.assertEqual(status, 403, label)
            self.assertIn("refused", data["error"], label)
        self.assertEqual(self.launched, [])

    def test_localhost_spelling_of_our_own_origin_is_accepted(self) -> None:
        port = self.server.server_address[1]
        status, _ = self.ok(self.body, origin=f"http://localhost:{port}")
        self.assertEqual(status, 200)

    def test_body_shape_is_strict(self) -> None:
        key = self.project.name
        bad = [
            ({"project": key}, "no identifier"),
            ({"project": key, "turn": 1, "problem": 0}, "both identifiers"),
            ({"project": key, "turn": 1, "extra": 1}, "extra field"),
            ({"project": key, "turn": "1"}, "string id"),
            ({"project": key, "turn": True}, "bool id"),
            ({"project": key, "turn": -1}, "negative id"),
            ({"project": 7, "turn": 1}, "non-string project"),
            ([key, 1], "not an object"),
        ]
        for body, label in bad:
            status, _ = self.ok(body)
            self.assertEqual(status, 400, label)
        status, _ = self.ok(None, raw=b"{not json")
        self.assertEqual(status, 400, "malformed json")
        status, _ = self.ok(self.body, ctype="text/plain")
        self.assertEqual(status, 400, "wrong content type")
        status, _ = self.ok(None, raw=b"{" + b" " * fix.BODY_CAP + b"}")
        self.assertEqual(status, 400, "oversized body")
        self.assertEqual(self.launched, [])

    def test_unknown_project_turn_or_problem_is_404(self) -> None:
        for body in (
            {"project": "no-such", "turn": 1},
            {"project": "..", "turn": 1},
            {"project": self.project.name, "turn": 99},
            {"project": self.project.name, "problem": 0},
        ):
            status, _ = self.ok(body)
            self.assertEqual(status, 404, body)
        self.assertEqual(self.launched, [])

    def test_a_turn_with_nothing_wrong_is_400(self) -> None:
        write_turn(self.project, 2, "codex", "note")  # done, no error
        status, data = self.ok({"project": self.project.name, "turn": 2})
        self.assertEqual(status, 400)
        self.assertIn("no error", data["error"])

    def test_rate_limit(self) -> None:
        status, _ = self.ok(self.body)
        self.assertEqual(status, 200)
        status, data = self.ok(self.body)
        self.assertEqual(status, 429)
        self.assertEqual(len(self.launched), 1)


class Composition(FixBase):
    def test_turn_error_prompt(self) -> None:
        turn_dir, _ = write_turn(
            self.project, 3, "claude", "review_request", status="failed",
            error="result object reports an error: quota",
        )
        status, data = self.ok({"project": self.project.name, "turn": 3})
        self.assertEqual(status, 200, data)
        self.assertEqual(data["launched"], 4242)
        clone, prompt_file = self.launched[0]
        self.assertEqual(clone, viewer.REPO)
        # outside the project and the state root
        self.assertNotIn(str(self.home), str(prompt_file))
        self.assertNotIn(str(self.repo), str(prompt_file))
        text = self.prompt_text()
        for needle in (
            str(viewer.REPO), self.project.name, str(turn_dir),
            "result object reports an error: quota",
            "reported by: " + fix.SIDE_TURN,
            "Triage first", "State is yours to fix", "xo reindex",
            "Ask before DELETING", "Source is not",
            f".scratch/FIX-", f"-{self.project.name}-3.md",
            "Read .scratch/FIX-....md and do what it says",
            "Never dispatch", "Do not run `xo ask`", "--no-viewer",
        ):
            self.assertIn(needle, text, needle)
        self.assertNotIn("may still be running", text)

    def test_survivor_pid_leads_the_prompt(self) -> None:
        write_turn(
            self.project, 4, "codex", "note", status="timeout",
            agent_pid=31337, agent_start=99,
            error="agent pid 31337 may still be running: taskkill reported failure",
        )
        status, _ = self.ok({"project": self.project.name, "turn": 4})
        self.assertEqual(status, 200)
        text = self.prompt_text()
        self.assertIn("a process may still be running", text)
        self.assertIn("agent pid 31337", text)
        self.assertIn("creation time 99", text)
        self.assertIn("Never kill it without the operator's say-so", text)
        self.assertLess(text.index("may still be running"), text.index("## What to do"))

    def test_stale_turn_prompt(self) -> None:
        write_turn(
            self.project, 5, "codex", "note", status="pending",
            waiter_pid=DEAD_PID, waiter_start=1, agent_pid=DEAD_PID + 1, agent_start=2,
        )
        status, _ = self.ok({"project": self.project.name, "turn": 5})
        self.assertEqual(status, 200)
        text = self.prompt_text()
        self.assertIn("reported by: " + fix.SIDE_STALE, text)
        self.assertIn(f"waiter (pid {DEAD_PID}) is dead", text)
        self.assertIn("`xo status` is the reconciler", text)

    def test_problem_prompt(self) -> None:
        broken = self.project / "turns" / "0009-codex-note"
        broken.mkdir(parents=True)
        (broken / "meta.json").write_text("{not json", encoding="utf-8")
        status, data = self.ok({"project": self.project.name, "problem": 0})
        self.assertEqual(status, 200, data)
        text = self.prompt_text()
        self.assertIn("reported by: " + fix.SIDE_PROBLEM, text)
        self.assertIn(str(broken), text)
        self.assertIn("0009-codex-note: ", text)
        self.assertIn("could not read that", text)
        self.assertIn(f"-{self.project.name}.md", text)  # no turn id in the plan name


class ServerError(FixBase):
    """The header tick's `error: ...` -- the server's own last exception."""

    def setUp(self) -> None:
        super().setUp()
        self._prev = viewer.LAST_ERROR
        viewer.LAST_ERROR = None

    def tearDown(self) -> None:
        viewer.LAST_ERROR = self._prev
        super().tearDown()

    def test_nothing_recorded_is_404(self) -> None:
        status, data = self.ok({"server_error": True})
        self.assertEqual(status, 404)
        self.assertIn("no error", data["error"])
        self.assertEqual(self.launched, [])

    def test_shape_is_exactly_the_flag(self) -> None:
        viewer.LAST_ERROR = {"ts": "t", "path": "/p", "type": "X", "message": "m", "traceback": "tb"}
        for body in ({"server_error": False}, {"server_error": 1},
                     {"server_error": True, "project": self.project.name}):
            status, _ = self.ok(body)
            self.assertEqual(status, 400, body)
        self.assertEqual(self.launched, [])

    def test_a_request_that_raises_is_remembered_and_handed_over(self) -> None:
        with mock.patch.object(viewer, "project_summary", side_effect=RuntimeError("disk on fire")):
            try:
                self.get("/api/projects")
                status = 200
            except urllib.error.HTTPError as exc:
                status = exc.code
        self.assertEqual(status, 500)
        self.assertEqual(viewer.LAST_ERROR["type"], "RuntimeError")
        self.assertEqual(viewer.LAST_ERROR["path"], "/api/projects")
        status, data = self.ok({"server_error": True})
        self.assertEqual(status, 200, data)
        text = self.prompt_text()
        for needle in (
            "reported by: " + fix.SIDE_SERVER,
            "RuntimeError: disk on fire", "while serving /api/projects",
            "Traceback (most recent call last)", "disk on fire",
            "xo state root: `" + str(self.home),
            ".scratch/FIX-", "-viewer.md",
            "Never dispatch",
        ):
            self.assertIn(needle, text, needle)
        self.assertNotIn("project key", text)
        self.assertTrue(self.launched[0][1].name.endswith("xo-fix-viewer-server.md"))


class Launcher(unittest.TestCase):
    def test_argv_cwd_and_scrubbed_env(self) -> None:
        calls = []

        class FakeProc:
            pid = 777

        def fake_popen(argv, **kw):
            calls.append((argv, kw))
            return FakeProc()

        clone = Path(r"C:\clone")
        prompt = Path(r"C:\Temp\xo-fix-k-1.md")
        binary = Path(r"C:\Users\x y\.local\bin\claude.exe")
        env = dict(os.environ, CLAUDECODE="1", CLAUDE_CODE_SSE_PORT="5", CLAUDE_CONFIG_DIR="C:\\cfg")
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch("subprocess.Popen", fake_popen), \
                mock.patch.object(fix.spawn, "system_exe", lambda n: rf"C:\Windows\System32\{n}.exe"):
            pid = fix.launch(clone, prompt, binary)
        self.assertEqual(pid, 777)
        argv, kw = calls[0]
        self.assertEqual(argv[0], r"C:\Windows\System32\cmd.exe")
        self.assertEqual(argv[1:6], ["/c", "start", "xo fix", "/D", str(clone)])
        self.assertEqual(argv[6], str(binary))  # the resolved path, never a bare name
        self.assertIn(str(prompt), argv[7])
        self.assertEqual(kw["cwd"], str(clone))
        self.assertEqual(kw["creationflags"], fix.spawn.CREATE_NO_WINDOW)
        scrubbed = kw["env"]
        self.assertNotIn("CLAUDECODE", scrubbed)
        self.assertNotIn("CLAUDE_CODE_SSE_PORT", scrubbed)
        self.assertEqual(scrubbed.get("CLAUDE_CONFIG_DIR"), "C:\\cfg")  # preserved set

    def test_binary_is_resolved_never_bare(self) -> None:
        with mock.patch.object(fix.spawn, "resolve", lambda n: None):
            with self.assertRaises(FileNotFoundError):
                fix.locate_claude()

    def test_rate_limiter_windows(self) -> None:
        lim = fix.RateLimiter(item_window=60, global_window=10)
        self.assertTrue(lim.allow(("p", "1"), now=0))
        self.assertFalse(lim.allow(("p", "1"), now=5))    # same item, inside both windows
        self.assertFalse(lim.allow(("p", "2"), now=5))    # other item, inside the global window
        self.assertTrue(lim.allow(("p", "2"), now=11))    # other item, global window passed
        self.assertFalse(lim.allow(("p", "1"), now=30))   # same item, inside its own window
        self.assertTrue(lim.allow(("p", "1"), now=61))


class PageContract(unittest.TestCase):
    """index.html is browser code with no test runner here; what Python
    can pin is the contract with the server (the token meta and header
    names) and that every error surface goes through fixControls."""

    def test_token_and_header_names_agree(self) -> None:
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn(f'<meta name="{fix.TOKEN_META}" content="{fix.TOKEN_PLACEHOLDER}">', index)
        self.assertIn(f'const FIX_TOKEN_HEADER = "{fix.TOKEN_HEADER}";', index)
        self.assertIn('fetch("/api/fix"', index)

    def test_every_error_surface_has_the_controls(self) -> None:
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn("function fixControls(key, ident, dismissKey)", index)
        self.assertIn("function problemsBlock(entries)", index)
        # turns table subrow, feed card, thread card, stale status cell
        self.assertEqual(index.count("fixControls(key, { turn: t.id }, errKey(t))"), 2)
        self.assertIn("fixControls(t._key, { turn: t.id }, errKey(t))", index)
        self.assertIn("fixControls(turn._key, { turn: turn.id }, null)", index)
        self.assertIn("fixControls(x.key, { problem: x.index }, problemKey(x.key, x.text))", index)
        # the header tick's failed-poll error: the server's own exception
        self.assertIn("fixControls(null, { server_error: true }, null)", index)
        # dismissal is client-side only
        self.assertIn('const DISMISS_KEY = "xo-dismissed-errors";', index)
        self.assertEqual(index.count("!isDismissed(errKey(t))"), 3)


class Reveal(FixBase):
    """POST /api/reveal opens one turn's folder: identifiers in, the server
    resolves the folder, the same Origin + token gate as /api/fix."""

    def setUp(self) -> None:
        super().setUp()
        self.turn_dir, _ = write_turn(self.project, 3, "codex", "note")
        self.opened: list[Path] = []
        self._patch_reveal = mock.patch.object(viewer, "REVEAL", self.opened.append)
        self._patch_reveal.start()

    def tearDown(self) -> None:
        self._patch_reveal.stop()
        super().tearDown()

    def reveal(self, body, origin="self", token=None):
        req = urllib.request.Request(self.base + "/api/reveal", data=json.dumps(body).encode(), method="POST")
        req.add_header("Content-Type", "application/json")
        if origin:
            req.add_header("Origin", self.base if origin == "self" else origin)
        req.add_header(fix.TOKEN_HEADER, fix.TOKEN if token is None else token)
        try:
            with urllib.request.urlopen(req) as res:
                return res.status, json.loads(res.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_opens_the_resolved_turn_folder(self) -> None:
        status, body = self.reveal({"project": self.project.name, "turn": 3})
        self.assertEqual(status, 200, body)
        self.assertEqual([p.resolve() for p in self.opened], [self.turn_dir.resolve()])

    def test_refusals_open_nothing(self) -> None:
        cases = [
            ({"project": self.project.name, "turn": 3}, dict(origin="http://evil.example")),
            ({"project": self.project.name, "turn": 3}, dict(origin=None)),
            ({"project": self.project.name, "turn": 3}, dict(token="x" * len(fix.TOKEN))),
            ({"project": self.project.name, "turn": 99}, {}),
            ({"project": "nope", "turn": 3}, {}),
            ({"project": self.project.name, "turn": "3"}, {}),
            ({"project": self.project.name, "turn": 3, "path": "C:\\"}, {}),
        ]
        for body, kw in cases:
            status, _ = self.reveal(body, **kw)
            self.assertIn(status, (400, 403, 404), (body, kw))
        self.assertEqual(self.opened, [])

    def test_turn_detail_lists_files_and_logos_are_served(self) -> None:
        (self.turn_dir / "response.md").write_text("hello", encoding="utf-8")
        with urllib.request.urlopen(f"{self.base}/api/projects/{self.project.name}/turns/3") as res:
            detail = json.loads(res.read())
        names = {f["name"]: f["bytes"] for f in detail["files"]}
        self.assertEqual(names["response.md"], 5)
        with urllib.request.urlopen(self.base + "/logos/claude.svg") as res:
            self.assertEqual(res.headers["Content-Type"], "image/svg+xml")
        with self.assertRaises(urllib.error.HTTPError):
            urllib.request.urlopen(self.base + "/logos/..%2Fsecret.svg")


if __name__ == "__main__":
    unittest.main()
