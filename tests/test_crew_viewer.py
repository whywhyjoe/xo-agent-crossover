"""Shared viewer routing and local mutation boundary, with no live crew wake."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from viewer import crew, server


@unittest.skipUnless(crew.available(), "crew not installed (alpha/room absent); see test_viewer_no_crew")
class CrewRoutes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.room = self.home / "rooms" / "sample"
        self.room.mkdir(parents=True)
        (self.room / "config.json").write_text("{}", encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {"XO_HOME": str(self.home)})
        self.env.start()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)
        self.env.stop()
        for attempt in range(11):
            try:
                self.tmp.cleanup()
                break
            except PermissionError:
                if attempt == 10:
                    raise
                time.sleep(0.1)  # Windows Git/indexer handles can outlive the request briefly.

    def request(self, path, body=None, headers=None):
        payload = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=payload, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def auth(self):
        return {"Origin": self.base, "X-XO-Crew-Token": crew.TOKEN,
                "Content-Type": "application/json"}

    def test_ledger_and_fix_paths_remain_separate(self):
        self.assertEqual(self.request("/api/crew/other/snapshot")[0], 404)
        self.assertEqual(self.request("/api/crew/sample/control")[0], 405)
        self.assertEqual(self.request("/api/fix")[0], 405)
        self.assertEqual(self.request("/api/crew/sample/unknown")[0], 404)
        code, body = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn(b"xo viewer", body)
        self.assertNotIn(crew.TOKEN_PLACEHOLDER.encode(), body)

    def test_snapshot_is_read_only_and_attendance_is_explicit(self):
        with mock.patch.object(crew, "_snapshot", return_value={"lifecycle": "ready"}) as snap:
            code, body = self.request("/api/crew/sample/snapshot")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["lifecycle"], "ready")
        snap.assert_called_once()
        self.assertFalse((self.room / "watching").exists())

    @unittest.skipUnless(os.name == "nt", "Windows console behavior")
    def test_real_snapshot_polling_never_launches_console_windows(self):
        """The app-window server has no console for Git children to inherit."""
        control, room, _ = crew._modules()
        room.save(self.room / "config.json", {**room.DEFAULT_CONFIG, "blank": True})
        result = control.submit(self.room,
                                {"id": "polling-bind-001", "type": "workspace_bind",
                                 "args": {"kind": "scratch"}, "actor": "human"},
                                local_human=True)
        self.assertEqual(result["status"], "applied")
        work = room.work_dir(self.room)
        baseline = room.git(work, "rev-parse", "HEAD")
        room.git(work, "-c", "user.name=Test", "-c", "user.email=test@localhost",
                 "commit", "--allow-empty", "-m", "after review")
        (self.room / "reviews.jsonl").write_text(json.dumps(
            {"sha": baseline, "verdict": "pass", "by": "reviewer"}) + "\n", encoding="utf-8")
        with mock.patch.object(subprocess, "Popen", wraps=subprocess.Popen) as children:
            for _ in range(2):
                code, body = self.request("/api/crew/sample/snapshot")
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)["review"]["since"], 1)
        self.assertGreaterEqual(len(children.call_args_list), 6)
        for child in children.call_args_list:
            self.assertTrue(child.kwargs.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW,
                            f"polling opened a console for {child.args[0]}")
        self.assertFalse((self.room / "watching").exists())

    def test_changes_route_is_read_only_even_when_first_room_request(self):
        crew._modules()
        import snapshot
        with mock.patch.object(snapshot, "changes", return_value={"events": [], "cursor": 0}) as changes:
            code, body = self.request("/api/crew/sample/changes")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["events"], [])
        changes.assert_called_once_with(self.room, None)
        self.assertFalse((self.room / "watching").exists())

    def test_mutation_requires_origin_and_token_before_dispatch(self):
        command = {"id": "a" * 32, "type": "pause", "args": {}}
        with mock.patch.object(crew, "_modules") as modules:
            code, _ = self.request("/api/crew/sample/control", command)
            self.assertEqual(code, 403)
            code, _ = self.request("/api/crew/sample/control", command,
                                   {"Origin": "http://evil.test", "X-XO-Crew-Token": crew.TOKEN,
                                    "Content-Type": "application/json"})
            self.assertEqual(code, 403)
            code, _ = self.request("/api/crew/sample/control", command,
                                   {"Origin": self.base, "Content-Type": "application/json"})
            self.assertEqual(code, 403)
            modules.assert_not_called()

    def test_valid_control_routes_with_local_human_provenance(self):
        command = {"id": "a" * 32, "type": "pause", "args": {}}
        fake_control = mock.Mock()
        fake_control.submit.return_value = {"id": command["id"], "status": "accepted"}
        with mock.patch.object(crew, "_modules", return_value=(fake_control, mock.Mock(), mock.Mock())):
            code, body = self.request("/api/crew/sample/control", command, self.auth())
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["status"], "accepted")
        fake_control.submit.assert_called_once_with(self.room, {**command, "actor": "human"}, local_human=True)

    def test_small_rejected_posts_deliver_the_error_without_a_connection_abort(self):
        command = {"id": "a" * 32, "type": "post", "args": {"text": "retained draft"}}
        headers = {**self.auth(), "X-XO-Crew-Token": "stale-viewer-token"}
        with mock.patch.object(crew, "_modules") as modules:
            for _ in range(20):
                code, body = self.request("/api/crew/sample/control", command, headers)
                self.assertEqual(code, 403)
                self.assertEqual(json.loads(body), {"error": "token refused"})
            modules.assert_not_called()

    def test_navigation_notification_does_not_start_or_attend_room(self):
        prior = json.loads(self.request("/api/crew/navigation")[1])
        before = prior["seq"]
        code, _ = self.request("/api/crew/sample/open", {}, self.auth())
        self.assertEqual(code, 200)
        event = json.loads(self.request("/api/crew/navigation")[1])
        self.assertEqual(event, {"epoch": prior["epoch"], "seq": before + 1, "name": "sample"})
        self.assertRegex(event["epoch"], r"^[0-9a-f]{32}$")
        self.assertFalse((self.room / "watching").exists())
        self.assertFalse((self.room / "daemon.json").exists())
        self.assertEqual(self.request("/api/crew/sample/open", {})[0], 403)

    def test_utility_route_allows_only_scoped_editor_and_terminal(self):
        crew._modules()
        with mock.patch("room.utility", return_value="opened") as utility:
            code, body = self.request("/api/crew/sample/utility", {"action": "editor"}, self.auth())
            self.assertEqual((code, json.loads(body)["message"]), (200, "opened"))
            utility.assert_called_once_with(self.room, "editor")
            self.assertEqual(self.request("/api/crew/sample/utility", {"action": "shell"}, self.auth())[0], 400)

    def test_oversize_and_unexpected_command_are_rejected(self):
        code, _ = self.request("/api/crew/sample/control", {"padding": "x" * crew.BODY_CAP}, self.auth())
        self.assertEqual(code, 400)
        code, _ = self.request("/api/crew/sample/control", {"id": "a" * 32, "type": "post", "args": {}, "role": "admin"}, self.auth())
        self.assertEqual(code, 400)

    def test_document_preview_uses_attached_roots_and_survives_missing_primary(self):
        control, _, _ = crew._modules()
        reference = self.home / "reference"
        reference.mkdir()
        (reference / "plan.md").write_text("# Reference plan", encoding="utf-8")
        (self.home / "private.md").write_text("private", encoding="utf-8")
        state = {"workspace": {"path": str(self.home / "missing-primary"),
                               "references": [str(reference)]}}
        with mock.patch.object(control, "view", return_value=state):
            code, body = self.request("/crew/sample/raw?path=plan.md")
            self.assertEqual((code, body), (200, b"# Reference plan"))
            code, _ = self.request("/crew/sample/raw?path=../private.md")
            self.assertEqual(code, 404)

    def test_unc_and_drive_relative_paths_never_reach_the_filesystem(self):
        control, _, _ = crew._modules()
        state = {"workspace": {"path": str(self.home), "references": []}}
        touched = []
        original = Path.resolve

        def watch(self_path, *args, **kwargs):
            text = str(self_path)
            if "evil" in text or text.startswith("\\\\") or "foo" in text:
                touched.append(text)
            return original(self_path, *args, **kwargs)
        with mock.patch.object(control, "view", return_value=state), \
                mock.patch.object(Path, "resolve", watch):
            for path in ("%5C%5Cevil%5Cs%5Cx", "//evil/s/x", "%5C%5C%3F%5CC:%5Cx", "C:foo"):
                self.assertEqual(self.request("/crew/sample/raw?path=" + path)[0], 404, path)
        self.assertEqual(touched, [])

    def test_foreign_host_header_is_refused(self):
        rebound = {"Host": "evil.example:" + str(self.http.server_address[1])}
        self.assertEqual(self.request("/api/crew", headers=rebound)[0], 403)
        self.assertEqual(self.request("/", headers=rebound)[0], 403)
        self.assertEqual(self.request("/api/crew/sample/control", {"id": "a" * 32}, {**self.auth(), **rebound})[0], 403)
        self.assertEqual(self.request("/", headers={"Host": "localhost:" + str(self.http.server_address[1])})[0], 200)


class ViewerSpawn(unittest.TestCase):
    def test_dispatched_turn_marker_does_not_follow_the_viewer(self):
        from xo import viewer_launch
        with mock.patch.dict(os.environ, {"XO_DISPATCHED_TURN": "12"}), \
                mock.patch.object(viewer_launch.subprocess, "Popen") as popen, \
                tempfile.TemporaryDirectory() as home, \
                mock.patch.dict(os.environ, {"XO_HOME": home}):
            viewer_launch._spawn_server(8799)
            env = popen.call_args.kwargs["env"]
        self.assertNotIn("XO_DISPATCHED_TURN", env)


if __name__ == "__main__":
    unittest.main()
