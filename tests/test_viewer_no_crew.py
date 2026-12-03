"""The viewer in a tree without alpha/room (the public release): the ledger
works, the vendor logos still load, and every crew route answers as absent
instead of erroring. No crew code is imported."""

from __future__ import annotations

import json
import os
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


class ViewerWithoutCrew(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.patches = [
            mock.patch.dict(os.environ, {"XO_HOME": str(self.home)}),
            mock.patch.object(crew, "HERE", self.home / "no-such-room-dir"),
            mock.patch.object(crew, "_modules", side_effect=AssertionError("crew code imported")),
        ]
        for patch in self.patches:
            patch.start()
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"

    def tearDown(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join(timeout=2)
        for patch in reversed(self.patches):
            patch.stop()
        for attempt in range(11):
            try:
                self.tmp.cleanup()
                break
            except PermissionError:
                if attempt == 10:
                    raise
                time.sleep(0.1)

    def request(self, path, body=None, headers=None):
        payload = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self.base + path, data=payload, headers=headers or {})
        try:
            with urllib.request.urlopen(req, timeout=3) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read()

    def test_crew_reports_unavailable(self):
        self.assertFalse(crew.available())
        code, body = self.request("/api/crew")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"rooms": [], "available": False})

    def test_crew_routes_are_absent_not_errors(self):
        for path in ("/api/crew/navigation", "/api/crew/sample/snapshot",
                     "/crew/sample/chat", "/crew/sample/logos/claude.svg"):
            with self.subTest(path=path):
                code, body = self.request(path)
                self.assertEqual(code, 404)
                self.assertIn(b"crew not installed", body)
        headers = {"Origin": self.base, "X-XO-Crew-Token": crew.TOKEN,
                   "Content-Type": "application/json"}
        code, body = self.request("/api/crew/create", {"name": "x"}, headers)
        self.assertEqual(code, 404)
        self.assertIn(b"crew not installed", body)

    def test_ledger_page_and_logos_still_serve(self):
        code, body = self.request("/")
        self.assertEqual(code, 200)
        self.assertIn(b"xo viewer", body)
        for vendor in ("claude", "openai", "gemini"):
            with self.subTest(vendor=vendor):
                code, body = self.request(f"/logos/{vendor}.svg")
                self.assertEqual(code, 200)
                self.assertIn(b"<svg", body)

    def test_page_hides_rooms_when_unavailable(self):
        page = (Path(server.__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
        self.assertIn("crewAvailable = data.available !== false", page)
        self.assertIn("if (!crewAvailable) return;", page)


if __name__ == "__main__":
    unittest.main()
