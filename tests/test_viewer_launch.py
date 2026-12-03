"""Viewer autostart: probe classification, build age, every off switch.

The autostart is best-effort by contract (maybe_start never raises) and
must be inert under any of its three off switches -- tests rely on that
inertness themselves (XO_NO_VIEWER rides every subprocess helper).

Nothing here kills or spawns a real process: `_stop_server`,
`_spawn_server` and `spawn.kill_tree` are mocked wherever a code path
could reach them, and the stale-server fakes are in-thread HTTP servers
with invented pids.
"""

from __future__ import annotations

import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from unittest import mock  # noqa: E402

from xo import viewer_launch  # noqa: E402


# A pid no test may ever kill: every path that could reach a kill mocks
# `_stop_server` (or `spawn.kill_tree`), and this is what it is handed.
FAKE_PID = 4242

# What `liveness.image_of` is mocked to return wherever a kill decision is
# exercised. No test ever asks the real tasklist about FAKE_PID.
PYTHON_IMAGE = r"C:\Python314\python.exe"

# `me="current"` (the default) answers /api/me the way a server running
# THIS clone would; a dict is served verbatim; None serves 404 there, the
# way every server built before /api/me existed does.
CURRENT = "current"


def _free_port() -> int:
    """A port nothing is listening on, so `probe` reads it as 'free'."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _me(**extra) -> dict:
    """An /api/me payload from a viewer: marker, pid, and whatever else."""
    return {"server": viewer_launch.MARKER, "pid": FAKE_PID, **extra}


class _Server:
    """A throwaway localhost HTTP server answering with a fixed body.

    Serves `body` at every path except `/api/me`, which carries the
    identity the launcher reads to judge a server's age. `me_hits` counts
    the /api/me requests it received, so a test can assert that a port
    which is NOT ours was never asked who it is.

    `redirect` turns every response into a 302 to that URL, for the "a 3xx
    is never followed" rule.
    """

    def __init__(
        self,
        body: bytes,
        me: dict | str | None = CURRENT,
        redirect: str | None = None,
    ):
        if me == CURRENT:
            me = _me(code_build=viewer_launch.code_build())
        identity = None if me is None else json.dumps(me).encode("utf-8")
        counts = {"me": 0}
        self.counts = counts

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if redirect is not None:
                    self.send_response(302)
                    self.send_header("Location", redirect)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/api/me":
                    counts["me"] += 1
                    if identity is None:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    payload, ctype = identity, "application/json"
                else:
                    payload, ctype = body, "text/html"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def me_hits(self) -> int:
        return self.counts["me"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _Drip:
    """A listener that sends headers, then one byte every `interval`.

    The exact shape of review 49 #1: every read succeeds, so a
    per-socket-operation timeout is re-armed forever and never fires. The
    body is announced as far longer than anything the launcher will read,
    so only a wall-clock deadline can end the exchange.
    """

    def __init__(self, interval: float = 0.5):
        self.interval = interval
        self.stop = threading.Event()
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._drip, args=(conn,), daemon=True).start()

    def _drip(self, conn):
        try:
            conn.settimeout(2.0)
            try:
                conn.recv(4096)
            except OSError:
                pass
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Content-Length: 1000000\r\n\r\n"
            )
            while not self.stop.is_set():
                conn.sendall(b" ")
                time.sleep(self.interval)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def close(self):
        self.stop.set()
        self.sock.close()
        self.thread.join(timeout=5)


class NoViewerFlagPosition(unittest.TestCase):
    """`--no-viewer` parses on either side of the subcommand (review 44 #8),
    and the subparser copy must not clobber the pre-subcommand form."""

    def test_both_positions_and_absence(self) -> None:
        from xo.__main__ import build_parser

        parser = build_parser()
        self.assertTrue(parser.parse_args(["--no-viewer", "status"]).no_viewer)
        self.assertTrue(parser.parse_args(["status", "--no-viewer"]).no_viewer)
        self.assertFalse(parser.parse_args(["status"]).no_viewer)
        self.assertTrue(
            parser.parse_args(["ask", "codex", "--no-viewer"]).no_viewer
        )


class Probe(unittest.TestCase):
    def test_viewer_other_free(self) -> None:
        ours = _Server(b"<title>xo viewer</title>")
        try:
            self.assertEqual(viewer_launch.probe(ours.port), "viewer")
        finally:
            ours.close()

        foreign = _Server(b"<h1>something else</h1>")
        try:
            self.assertEqual(viewer_launch.probe(foreign.port), "other")
        finally:
            foreign.close()

        # A port nothing ever listened on refuses -- that is 'free'. (A
        # JUST-closed listener may linger in the accept queue on Windows,
        # so the freed port above is deliberately not what is probed.)
        import socket

        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            fresh_port = sock.getsockname()[1]
        self.assertEqual(viewer_launch.probe(fresh_port), "free")

    def test_a_dripping_server_cannot_hold_the_launcher(self) -> None:
        """Review 49 #1: `urlopen(timeout=2)` bounds each socket read, not
        the exchange, so a server dripping bytes slower than the launcher
        reads them held `ensure()` -- and every post-kill `probe` poll in
        `_stop_server` -- for as long as it cared to. Both readers must
        now come back on a wall-clock deadline with what they have."""
        drip = _Drip(interval=0.5)
        try:
            start = time.monotonic()
            self.assertEqual(viewer_launch.probe(drip.port, deadline_s=1.0), "other")
            probe_took = time.monotonic() - start

            start = time.monotonic()
            self.assertIsNone(
                viewer_launch._server_identity(drip.port, deadline_s=1.0)
            )
            identity_took = time.monotonic() - start
        finally:
            drip.close()
        # Generous: the point is "returns", not "returns in exactly 1s".
        # Before the fix each of these ran for hours (1M bytes at 2/s).
        self.assertLess(probe_took, 3.0)
        self.assertLess(identity_took, 3.0)

    def test_a_redirect_is_never_followed(self) -> None:
        """A 3xx is somebody else's server. Following it would let any
        process on the port point the launcher at a real viewer elsewhere
        and inherit its verdict."""
        real = _Server(b"<title>xo viewer</title>")
        try:
            bait = _Server(b"", redirect=f"http://127.0.0.1:{real.port}/")
            try:
                self.assertEqual(viewer_launch.probe(bait.port), "other")
                self.assertIsNone(viewer_launch._server_identity(bait.port))
            finally:
                bait.close()
        finally:
            real.close()


class CodeBuild(unittest.TestCase):
    """The build id is a hash of CONTENT, so an uncommitted edit -- the
    live case, since the server serves whatever was on disk when it
    started -- moves it."""

    def _tree(self, root: Path) -> None:
        (root / "viewer").mkdir()
        (root / "xo" / "adapters").mkdir(parents=True)
        (root / "viewer" / "server.py").write_text("pass\n", encoding="utf-8")
        (root / "viewer" / "index.html").write_text("<h1>x</h1>", encoding="utf-8")
        (root / "viewer" / "open.py").write_text("pass\n", encoding="utf-8")
        (root / "xo" / "meta.py").write_text("FIELDS = ()\n", encoding="utf-8")
        (root / "xo" / "adapters" / "codex.py").write_text("pass\n", encoding="utf-8")

    def test_stable_across_calls_and_moved_by_an_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            first = viewer_launch.code_build(root)
            self.assertRegex(first, r"^[0-9a-f]{16}$")
            self.assertEqual(first, viewer_launch.code_build(root))

            # The exact live failure: a field added to xo/meta.py while a
            # server was already running.
            (root / "xo" / "meta.py").write_text(
                "FIELDS = ('error',)\n", encoding="utf-8"
            )
            second = viewer_launch.code_build(root)
            self.assertNotEqual(first, second)

            # A deletion counts too -- paths are hashed, not just bytes.
            (root / "viewer" / "index.html").unlink()
            self.assertNotEqual(second, viewer_launch.code_build(root))

    def test_the_listing_is_patchable_and_covers_what_the_server_loads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._tree(root)
            with mock.patch.object(
                viewer_launch, "_code_files", return_value=[root / "xo" / "meta.py"]
            ):
                one = viewer_launch.code_build()
                (root / "xo" / "meta.py").write_text("FIELDS = (1,)\n", encoding="utf-8")
                self.assertNotEqual(one, viewer_launch.code_build())

        listed = {p.name for p in viewer_launch._code_files(REPO)}
        for name in ("server.py", "index.html", "open.py", "meta.py", "codex.py"):
            self.assertIn(name, listed)
        self.assertRegex(viewer_launch.code_build(), r"^[0-9a-f]{16}$")


class EnsureAgainstBuildAge(unittest.TestCase):
    """A server older than the code is stopped and respawned; a current
    one, an unidentifiable one, one whose pid is not a python process, and
    a foreign one are all left alone."""

    def setUp(self) -> None:
        # ensure() preflights ~/.xo before it stops anything, so no test in
        # here may be pointed at the operator's real home.
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_home = os.environ.get("XO_HOME")
        os.environ["XO_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._prev_home is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev_home
        self._tmp.cleanup()

    def _ensure(self, server, stopped: bool = True, image: str | None = PYTHON_IMAGE):
        with (
            mock.patch.object(
                viewer_launch, "_stop_server", return_value=stopped
            ) as stop,
            mock.patch.object(viewer_launch, "_spawn_server") as spawned,
            mock.patch.object(
                viewer_launch.liveness, "image_of", return_value=image
            ),
        ):
            state = viewer_launch.ensure(server.port)
        return state, stop, spawned

    def test_a_current_server_is_left_exactly_alone(self) -> None:
        ours = _Server(b"xo viewer")  # default identity: this clone's build
        try:
            state, stop, spawned = self._ensure(ours)
        finally:
            ours.close()
        self.assertEqual(state, "viewer")
        stop.assert_not_called()
        spawned.assert_not_called()
        self.assertIsNone(viewer_launch.LAST_RESTART)
        self.assertIsNone(viewer_launch.LAST_ERROR)

    def test_a_stale_server_is_stopped_and_respawned(self) -> None:
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        try:
            state, stop, spawned = self._ensure(ours)
            self.assertEqual(state, "restarted")
            self.assertEqual(stop.call_args[0][0], FAKE_PID)  # the pid /api/me gave
            self.assertEqual(stop.call_args[0][1], ours.port)
            spawned.assert_called_once_with(ours.port)
            self.assertEqual(
                viewer_launch.LAST_RESTART, ("deadbeef", viewer_launch.code_build())
            )
        finally:
            ours.close()

    def test_a_pid_that_is_not_python_is_never_killed(self) -> None:
        """Review 49 #2b: the marker proves the ANSWER came from a viewer,
        not that the pid it named is still that viewer -- the process could
        have exited and something foreign taken both port and pid. The
        image name is the second, independent guard."""
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                state, stop, spawned = self._ensure(ours, image=r"C:\foo\node.exe")
        finally:
            ours.close()
        self.assertEqual(state, "stuck")
        stop.assert_not_called()
        spawned.assert_not_called()
        self.assertIn("does not look like the viewer", err.getvalue())
        self.assertIn("does not look like the viewer", viewer_launch.LAST_ERROR)

    def test_a_pid_no_image_can_be_found_for_is_never_killed(self) -> None:
        # `image_of` returning None (or raising) proves nothing, and
        # proving nothing is not permission to kill.
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        err = io.StringIO()
        try:
            with redirect_stderr(err):
                state, stop, spawned = self._ensure(ours, image=None)
        finally:
            ours.close()
        self.assertEqual(state, "stuck")
        stop.assert_not_called()
        spawned.assert_not_called()

    def test_api_me_answered_by_something_else_is_never_killed(self) -> None:
        """The page said viewer; /api/me says otherwise. Two connections,
        two chances for the port to change hands -- so the kill follows the
        SECOND answer, which is the one naming the pid (review 49 #2a)."""
        ours = _Server(b"xo viewer", me={"server": "nginx", "pid": FAKE_PID})
        try:
            state, stop, spawned = self._ensure(ours)
        finally:
            ours.close()
        self.assertEqual(state, "stuck")
        stop.assert_not_called()
        spawned.assert_not_called()
        self.assertIn("nginx", viewer_launch.LAST_ERROR)

    def test_a_server_with_no_build_at_all_is_older_by_definition(self) -> None:
        # Every server started before this change -- the 08-30 one. It has
        # no marker on /api/me either (the key did not exist yet), which is
        # accepted: these are precisely the servers to be replaced, and the
        # image check is their guard.
        ours = _Server(b"xo viewer", me={"pid": FAKE_PID})
        try:
            state, stop, spawned = self._ensure(ours)
            self.assertEqual(state, "restarted")
            self.assertEqual(stop.call_args[0][0], FAKE_PID)
            spawned.assert_called_once_with(ours.port)
            self.assertEqual(
                viewer_launch.LAST_RESTART, ("unknown", viewer_launch.code_build())
            )
        finally:
            ours.close()

    def test_no_answer_from_api_me_means_stuck_never_killed(self) -> None:
        # The marker says it is ours, but nothing names a pid: there is
        # nothing safe to kill, so it is left running and reported.
        ours = _Server(b"xo viewer", me=None)
        try:
            state, stop, spawned = self._ensure(ours)
        finally:
            ours.close()
        self.assertEqual(state, "stuck")
        stop.assert_not_called()
        spawned.assert_not_called()

    def test_a_foreign_server_is_never_killed_however_old(self) -> None:
        foreign = _Server(b"not the droid", me=_me(code_build="old"))
        try:
            state, stop, spawned = self._ensure(foreign)
            # Not merely unkilled: never even asked who it is. A foreign
            # port is classified and dropped, so nothing it could answer
            # can influence anything.
            self.assertEqual(foreign.me_hits, 0)
        finally:
            foreign.close()
        self.assertEqual(state, "other")
        stop.assert_not_called()
        spawned.assert_not_called()

    def test_a_kill_that_did_not_free_the_port_starts_nothing(self) -> None:
        # A second server on a port the first still holds would just fail
        # to bind; better to say so and leave one running viewer.
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        try:
            state, stop, spawned = self._ensure(ours, stopped=False)
        finally:
            ours.close()
        self.assertEqual(state, "stuck")
        stop.assert_called_once()
        spawned.assert_not_called()


class EnsureNeverRaises(unittest.TestCase):
    """Review 49 #3: `ensure` used to let a socket error, an unreadable
    tree or an unwritable ~/.xo out -- swallowed silently by `maybe_start`
    and printed as a traceback by `viewer/open.py`, in the worst case
    AFTER the old server had already been killed."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_home = os.environ.get("XO_HOME")
        os.environ["XO_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._prev_home is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev_home
        self._tmp.cleanup()

    def test_a_probe_that_raises_becomes_error(self) -> None:
        with (
            mock.patch.object(
                viewer_launch, "probe", side_effect=OSError("winsock said no")
            ),
            mock.patch.object(viewer_launch, "_stop_server") as stop,
            mock.patch.object(viewer_launch, "_spawn_server") as spawned,
        ):
            self.assertEqual(viewer_launch.ensure(12111), "error")
        self.assertIn("winsock said no", viewer_launch.LAST_ERROR)
        self.assertIn("OSError", viewer_launch.LAST_ERROR)
        stop.assert_not_called()
        spawned.assert_not_called()

    def test_a_code_build_that_raises_becomes_error(self) -> None:
        ours = _Server(b"xo viewer")
        try:
            with (
                mock.patch.object(
                    viewer_launch, "code_build", side_effect=OSError("tree is gone")
                ),
                mock.patch.object(viewer_launch, "_stop_server") as stop,
                mock.patch.object(viewer_launch, "_spawn_server") as spawned,
            ):
                self.assertEqual(viewer_launch.ensure(ours.port), "error")
        finally:
            ours.close()
        self.assertIn("tree is gone", viewer_launch.LAST_ERROR)
        stop.assert_not_called()
        spawned.assert_not_called()

    def test_a_spawn_that_raises_becomes_error_not_a_traceback(self) -> None:
        free = _free_port()
        with (
            mock.patch.object(
                viewer_launch,
                "_spawn_server",
                side_effect=PermissionError("viewer.log is not writable"),
            ),
            mock.patch.object(viewer_launch, "_stop_server") as stop,
        ):
            self.assertEqual(viewer_launch.ensure(free), "error")
        self.assertIn("PermissionError", viewer_launch.LAST_ERROR)
        self.assertIn("viewer.log", viewer_launch.LAST_ERROR)
        stop.assert_not_called()

    def test_preflight_refuses_before_anything_is_killed(self) -> None:
        """The ordering is the whole point: a spawn that cannot work must
        be discovered BEFORE the running server is stopped, or the
        operator is left with no viewer at all."""
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        missing = Path(self._tmp.name) / "no-such" / "server.py"
        try:
            with (
                mock.patch.object(
                    viewer_launch, "server_script", return_value=missing
                ),
                mock.patch.object(viewer_launch, "_stop_server") as stop,
                mock.patch.object(viewer_launch, "_spawn_server") as spawned,
                mock.patch.object(
                    viewer_launch.liveness, "image_of", return_value=PYTHON_IMAGE
                ),
            ):
                state = viewer_launch.ensure(ours.port)
        finally:
            ours.close()
        self.assertEqual(state, "stuck")
        self.assertIn("is missing", viewer_launch.LAST_ERROR)
        stop.assert_not_called()
        spawned.assert_not_called()

    def test_an_unusable_xo_home_is_a_reason_not_a_crash(self) -> None:
        # XO_HOME pointing at a FILE: ~/.xo/viewer.log can never be opened,
        # so a stale server must be left exactly where it is.
        as_file = Path(self._tmp.name) / "not-a-dir"
        as_file.write_text("x", encoding="utf-8")
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        prev = os.environ["XO_HOME"]
        os.environ["XO_HOME"] = str(as_file)
        try:
            with (
                mock.patch.object(viewer_launch, "_stop_server") as stop,
                mock.patch.object(viewer_launch, "_spawn_server") as spawned,
                mock.patch.object(
                    viewer_launch.liveness, "image_of", return_value=PYTHON_IMAGE
                ),
            ):
                state = viewer_launch.ensure(ours.port)
        finally:
            os.environ["XO_HOME"] = prev
            ours.close()
        self.assertEqual(state, "stuck")
        self.assertIn("not a directory", viewer_launch.LAST_ERROR)
        stop.assert_not_called()
        spawned.assert_not_called()


class StopServer(unittest.TestCase):
    """Bounded, by absolute taskkill, and honest about failing."""

    def test_kills_the_tree_and_confirms_by_probe(self) -> None:
        with (
            mock.patch.object(
                viewer_launch.spawn, "kill_tree", return_value=True
            ) as kill,
            mock.patch.object(viewer_launch, "probe", return_value="free"),
        ):
            self.assertIs(viewer_launch._stop_server(FAKE_PID, 12111), True)
        kill.assert_called_once_with(FAKE_PID)

    def test_a_port_that_never_frees_is_reported_not_waited_on(self) -> None:
        with (
            mock.patch.object(
                viewer_launch.spawn, "kill_tree", return_value=False
            ) as kill,
            mock.patch.object(viewer_launch, "probe", return_value="viewer"),
        ):
            self.assertIs(
                viewer_launch._stop_server(FAKE_PID, 12111, grace=0.05), False
            )
        kill.assert_called_once_with(FAKE_PID)


class OffSwitches(unittest.TestCase):
    """Each switch alone must make maybe_start do nothing at all."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_home = os.environ.get("XO_HOME")
        self._prev_no = os.environ.get("XO_NO_VIEWER")
        os.environ["XO_HOME"] = self._tmp.name
        os.environ.pop("XO_NO_VIEWER", None)

    def tearDown(self) -> None:
        if self._prev_home is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev_home
        if self._prev_no is None:
            os.environ.pop("XO_NO_VIEWER", None)
        else:
            os.environ["XO_NO_VIEWER"] = self._prev_no
        self._tmp.cleanup()

    def _run_silently(self, args) -> str:
        err = io.StringIO()
        with redirect_stderr(err):
            viewer_launch.maybe_start(args)
        return err.getvalue()

    def test_flag_wins(self) -> None:
        out = self._run_silently(SimpleNamespace(no_viewer=True))
        self.assertEqual(out, "")

    def test_env_wins(self) -> None:
        os.environ["XO_NO_VIEWER"] = "1"
        out = self._run_silently(SimpleNamespace(no_viewer=False))
        self.assertEqual(out, "")

    def test_config_wins(self) -> None:
        config_path = Path(self._tmp.name) / "config.json"
        config_path.write_text('{"viewer_autostart": false}', encoding="utf-8")
        out = self._run_silently(SimpleNamespace(no_viewer=False))
        self.assertEqual(out, "")

    def test_running_viewer_is_announced_not_respawned(self) -> None:
        ours = _Server(b"xo viewer")
        config_path = Path(self._tmp.name) / "config.json"
        config_path.write_text(
            '{"viewer_port": %d}' % ours.port, encoding="utf-8"
        )
        try:
            before = len(viewer_launch._SPAWNED)
            out = self._run_silently(SimpleNamespace(no_viewer=False))
            self.assertIn(f"viewer at http://127.0.0.1:{ours.port}/", out)
            self.assertEqual(len(viewer_launch._SPAWNED), before)
        finally:
            ours.close()

    def test_a_window_already_open_is_announced_as_such(self) -> None:
        ours = _Server(b"xo viewer")
        config_path = Path(self._tmp.name) / "config.json"
        config_path.write_text('{"viewer_port": %d}' % ours.port, encoding="utf-8")
        try:
            with mock.patch.object(viewer_launch, "viewer_windows", return_value=[1]):
                out = self._run_silently(SimpleNamespace(no_viewer=False))
            self.assertIn("(window open)", out)
            self.assertNotIn(viewer_launch.OPENER, out)
            with mock.patch.object(viewer_launch, "viewer_windows", return_value=[]):
                out = self._run_silently(SimpleNamespace(no_viewer=False))
            self.assertIn("no window opened", out)
            self.assertIn(viewer_launch.OPENER, out)
        finally:
            ours.close()

    def _configure(self, port: int) -> None:
        (Path(self._tmp.name) / "config.json").write_text(
            '{"viewer_port": %d}' % port, encoding="utf-8"
        )

    def test_a_stale_server_is_restarted_and_said_so(self) -> None:
        ours = _Server(b"xo viewer", me=_me(code_build="deadbeef"))
        self._configure(ours.port)
        try:
            with (
                mock.patch.object(viewer_launch, "_stop_server", return_value=True),
                mock.patch.object(viewer_launch, "_spawn_server") as spawned,
                mock.patch.object(
                    viewer_launch.liveness, "image_of", return_value=PYTHON_IMAGE
                ),
                mock.patch.object(viewer_launch, "_wait_ready", return_value=True),
                mock.patch.object(viewer_launch, "viewer_windows", return_value=[7]),
                mock.patch.object(viewer_launch, "focus_window", return_value=True),
            ):
                out = self._run_silently(SimpleNamespace(no_viewer=False))
            spawned.assert_called_once_with(ours.port)
        finally:
            ours.close()
        build = viewer_launch.code_build()
        self.assertIn(
            f"viewer restarted: server was deadbeef, code is {build}", out
        )

    def test_a_stale_server_that_cannot_be_identified_is_reported(self) -> None:
        ours = _Server(b"xo viewer", me=None)
        self._configure(ours.port)
        try:
            with (
                mock.patch.object(viewer_launch, "_stop_server") as stop,
                mock.patch.object(viewer_launch, "_spawn_server") as spawned,
            ):
                out = self._run_silently(SimpleNamespace(no_viewer=False))
            stop.assert_not_called()
            spawned.assert_not_called()
        finally:
            ours.close()
        self.assertIn("older than the code", out)
        self.assertIn("stop it by hand and rerun", out)

    def test_foreign_port_is_left_alone(self) -> None:
        foreign = _Server(b"not the droid")
        config_path = Path(self._tmp.name) / "config.json"
        config_path.write_text(
            '{"viewer_port": %d}' % foreign.port, encoding="utf-8"
        )
        try:
            before = len(viewer_launch._SPAWNED)
            out = self._run_silently(SimpleNamespace(no_viewer=False))
            self.assertIn("serving something else", out)
            self.assertEqual(len(viewer_launch._SPAWNED), before)
        finally:
            foreign.close()

    def test_an_ensure_that_failed_is_announced_and_returns_normally(self) -> None:
        """`maybe_start` used to swallow the failure whole -- no server, no
        word about why. It rides on every xo command, so it still must not
        raise; it must simply say so."""

        def failed(port):
            viewer_launch.LAST_ERROR = "PermissionError: viewer.log is read-only"
            return "error"

        self._configure(_free_port())
        with (
            mock.patch.object(viewer_launch, "ensure", side_effect=failed),
            mock.patch.object(viewer_launch, "_spawn_server") as spawned,
            mock.patch.object(viewer_launch, "open_window") as opened,
        ):
            out = self._run_silently(SimpleNamespace(no_viewer=False))
        self.assertIn(
            "xo: viewer not started: PermissionError: viewer.log is read-only", out
        )
        spawned.assert_not_called()
        opened.assert_not_called()


class OneWindowOnly(unittest.TestCase):
    """`msedge --app=` always makes a NEW window, so opening twice piled
    them up (operator, 2026-09-04). A window that already exists is
    focused instead."""

    def setUp(self) -> None:
        # Placement is read from and written to ~/.xo: keep it out of the
        # real one, and start each test with no saved placement.
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_home = os.environ.get("XO_HOME")
        os.environ["XO_HOME"] = self._tmp.name

    def tearDown(self) -> None:
        if self._prev_home is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev_home
        self._tmp.cleanup()

    def test_the_title_matches_the_page(self) -> None:
        # The window is found by its title, which IS the page's <title>.
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        self.assertIn(f"<title>{viewer_launch.WINDOW_TITLE}</title>", index)

    def test_every_route_keeps_the_title_recognisable(self) -> None:
        # The app window is found by title on whatever page it sits on,
        # and each of the page's five routes (projects, project, turn,
        # Rooms, a room tab) sets one.
        index = (REPO / "viewer" / "index.html").read_text(encoding="utf-8")
        titles = re.findall(r'document\.title = (.+);', index)
        self.assertEqual(len(titles), 5, titles)
        for expr in titles:
            self.assertTrue(expr.rstrip().endswith('"xo viewer"') or expr.endswith('xo viewer"'), expr)
        self.assertTrue(viewer_launch.is_viewer_title("xo viewer"))
        self.assertTrue(viewer_launch.is_viewer_title("xo-0fb413c6 \u00b7 xo viewer"))
        self.assertTrue(viewer_launch.is_viewer_title("#20 \u00b7 xo-0fb413c6 \u00b7 xo viewer"))
        self.assertTrue(viewer_launch.is_viewer_title("Rooms \u00b7 xo viewer"))
        self.assertTrue(viewer_launch.is_viewer_title("Team Crew \u00b7 xo viewer"))
        self.assertFalse(viewer_launch.is_viewer_title("xo viewer - Microsoft Edge"))
        self.assertFalse(viewer_launch.is_viewer_title("xo viewer notes.txt"))

    def test_an_existing_window_is_focused_never_duplicated(self) -> None:
        focused: list[int] = []
        with (
            mock.patch.object(viewer_launch, "viewer_windows", return_value=[42, 43]),
            mock.patch.object(viewer_launch, "focus_window", side_effect=focused.append),
            mock.patch.object(viewer_launch, "edge_exe") as edge,
        ):
            self.assertEqual(viewer_launch.open_window("http://x/"), "focused")
        self.assertEqual(focused, [42])  # the first one, once
        edge.assert_not_called()

    def test_no_window_opens_one(self) -> None:
        with (
            mock.patch.object(viewer_launch, "viewer_windows", return_value=[]),
            mock.patch.object(viewer_launch, "edge_exe", return_value=r"C:\edge.exe"),
            mock.patch.object(viewer_launch.subprocess, "Popen") as popen,
            mock.patch.object(viewer_launch, "_wait_for_window", return_value=None),
        ):
            self.assertEqual(viewer_launch.open_window("http://x/"), "edge")
        argv = popen.call_args[0][0]
        self.assertEqual(argv[1], "--app=http://x/")

    def test_a_fresh_window_is_docked_as_a_sidebar(self) -> None:
        # Edge's own size/position switches are dropped whenever Edge is
        # already running, so the window is placed after it appears.
        docked: list[tuple[int, int]] = []
        with (
            mock.patch.object(viewer_launch, "viewer_windows", return_value=[]),
            mock.patch.object(viewer_launch, "edge_exe", return_value=r"C:\edge.exe"),
            mock.patch.object(viewer_launch.subprocess, "Popen"),
            mock.patch.object(viewer_launch, "_wait_for_window", return_value=99),
            mock.patch.object(
                viewer_launch, "dock_window", side_effect=lambda h, w: docked.append((h, w))
            ),
        ):
            self.assertEqual(viewer_launch.open_window("http://x/", width=500), "edge")
            self.assertEqual(docked, [(99, 500)])
            # 0 = leave placement to Edge: no waiting, no docking.
            with mock.patch.object(viewer_launch, "_wait_for_window") as waited:
                viewer_launch.open_window("http://x/", width=0)
            waited.assert_not_called()
        self.assertEqual(docked, [(99, 500)])

    def test_a_saved_placement_wins_over_the_dock(self) -> None:
        placed: list[tuple] = []
        with (
            mock.patch.object(viewer_launch, "viewer_windows", return_value=[]),
            mock.patch.object(viewer_launch, "edge_exe", return_value=r"C:\edge.exe"),
            mock.patch.object(viewer_launch.subprocess, "Popen"),
            mock.patch.object(viewer_launch, "_wait_for_window", return_value=7),
            mock.patch.object(viewer_launch, "dock_window") as dock,
            mock.patch.object(viewer_launch, "on_screen", return_value=True),
            mock.patch.object(
                viewer_launch, "place_window", side_effect=lambda h, r: placed.append((h, r))
            ),
        ):
            viewer_launch.remember_window([100, 20, 500, 800])
            viewer_launch.open_window("http://x/", width=480)
            self.assertEqual(placed, [(7, [100, 20, 500, 800])])
            dock.assert_not_called()
            # Off every monitor (unplugged one): dock instead.
            with mock.patch.object(viewer_launch, "on_screen", return_value=False):
                viewer_launch.open_window("http://x/", width=480)
            dock.assert_called_once_with(7, 480)
        self.assertEqual(len(placed), 1)

    def test_the_placement_is_written_from_api_me_and_only_when_sane(self) -> None:
        state = Path(self._tmp.name) / viewer_launch.WINDOW_STATE
        for bad in (None, "x", [1, 2], [1, 2, 0, 4], [1, 2, 3, True], [1.5, 2, 3, 4]):
            viewer_launch.remember_window(bad)
        self.assertFalse(state.exists())
        self.assertIsNone(viewer_launch.saved_window())
        ours = _Server(b"xo viewer", me=_me(window=[10, 0, 480, 900]))
        try:
            viewer_launch._server_identity(ours.port)
        finally:
            ours.close()
        self.assertEqual(viewer_launch.saved_window(), [10, 0, 480, 900])
        state.write_text("garbage", encoding="utf-8")
        self.assertIsNone(viewer_launch.saved_window())

    def test_the_default_width_comes_from_config(self) -> None:
        with (
            mock.patch.object(viewer_launch, "viewer_windows", return_value=[]),
            mock.patch.object(viewer_launch, "edge_exe", return_value=r"C:\edge.exe"),
            mock.patch.object(viewer_launch.subprocess, "Popen"),
            mock.patch.object(viewer_launch, "_wait_for_window", return_value=5),
            mock.patch.object(viewer_launch, "dock_window") as dock,
        ):
            viewer_launch.open_window("http://x/")
        dock.assert_called_once_with(5, 480)

    def test_waiting_gives_up_when_windows_cannot_be_listed(self) -> None:
        with mock.patch.object(viewer_launch, "viewer_windows", return_value=None):
            self.assertIsNone(viewer_launch._wait_for_window(10.0))
        with mock.patch.object(viewer_launch, "viewer_windows", return_value=[3]):
            self.assertEqual(viewer_launch._wait_for_window(10.0), 3)
        with mock.patch.object(viewer_launch, "viewer_windows", return_value=[]):
            self.assertIsNone(viewer_launch._wait_for_window(0.0))

    def test_when_windows_cannot_be_listed_it_opens_as_before(self) -> None:
        # None means "could not look", which must not become "none open"
        # forever -- the old behaviour (open one) is the safe fallback.
        with (
            mock.patch.object(viewer_launch, "viewer_windows", return_value=None),
            mock.patch.object(viewer_launch, "edge_exe", return_value=r"C:\edge.exe"),
            mock.patch.object(viewer_launch.subprocess, "Popen"),
            mock.patch.object(viewer_launch, "dock_window") as dock,
        ):
            self.assertEqual(viewer_launch.open_window("http://x/"), "edge")
        dock.assert_not_called()  # nothing to dock when nothing can be seen

    def test_listing_windows_never_raises(self) -> None:
        # Runs against the real user32 on this machine: a list or None,
        # never an exception, whatever is on screen.
        result = viewer_launch.viewer_windows()
        self.assertTrue(result is None or isinstance(result, list))
        self.assertIs(viewer_launch.focus_window(0), False)


class RealServerReportsItsBuild(unittest.TestCase):
    """The real viewer, in a thread: it publishes the build it is running,
    and the launcher leaves it alone. That negative is the one that
    matters -- a restart on every command would be worse than the stale
    server this whole check exists to catch."""

    def setUp(self) -> None:
        sys.path.insert(0, str(REPO / "viewer"))
        import server as viewer_server  # noqa: E402  (viewer/server.py)

        self.viewer_server = viewer_server
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), viewer_server.Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    def test_build_is_published_and_a_current_server_is_never_restarted(self) -> None:
        build = viewer_launch.code_build()
        self.assertEqual(self.viewer_server.CODE_BUILD, build)

        with urllib.request.urlopen(
            f"http://127.0.0.1:{self.port}/api/me", timeout=5
        ) as response:
            identity = json.loads(response.read())
            self.assertIn(f"build {build}", response.headers["Server"])
        self.assertEqual(identity["code_build"], build)
        self.assertEqual(identity["pid"], os.getpid())
        # One response, carrying all three: marker, pid, build. The kill
        # decision reads nothing else (review 49 #2a).
        self.assertEqual(identity["server"], viewer_launch.MARKER)

        self.assertEqual(viewer_launch.probe(self.port), "viewer")
        with (
            mock.patch.object(viewer_launch, "_stop_server") as stop,
            mock.patch.object(viewer_launch, "_spawn_server") as spawned,
        ):
            self.assertEqual(viewer_launch.ensure(self.port), "viewer")
        stop.assert_not_called()
        spawned.assert_not_called()
        self.assertIsNone(viewer_launch.LAST_RESTART)

    def test_the_build_it_reports_is_the_one_it_started_with(self) -> None:
        """The build on /api/me is the SERVING process's, read once at
        import -- not re-read per request. That is the whole premise: a
        server that recomputed the hash from the sources on disk would
        always look current, and the stale 08-30 server would never have
        been caught."""
        started_with = self.viewer_server.CODE_BUILD
        with mock.patch.object(
            viewer_launch, "code_build", return_value="0" * 16
        ) as moved:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{self.port}/api/me", timeout=5
            ) as response:
                identity = json.loads(response.read())
        self.assertEqual(identity["code_build"], started_with)
        self.assertNotEqual(identity["code_build"], "0" * 16)
        moved.assert_not_called()  # nothing rehashes anything per request


if __name__ == "__main__":
    unittest.main()
