"""Auto-start the companion viewer alongside any xo command.

This is a DELIBERATE, operator-chosen exception (2026-08-30) to the
original boundary that xo would not know the viewer exists. The dependency
stays one-way where it matters -- xo never reads from the viewer, never
waits on it, and works identically when it is absent or disabled -- but xo
now offers it: every command probes 127.0.0.1:<viewer_port> and, if
nothing is listening, spawns `viewer/server.py` detached and prints the
URL to stderr (stderr so `status --json` stays parseable).

Failure here must never break an xo command: everything is best-effort,
bounded, and wrapped by the caller. Off switches, any of:

- `--no-viewer` on the command line (one invocation)
- XO_NO_VIEWER=1 in the environment (one shell/session)
- `"viewer_autostart": false` in ~/.xo/config.json (permanently)

A server also outlives the code it loaded. One started 2026-08-30 was
still serving on 09-04 and rejected every turn written since with
`unknown meta fields ['error']`, because it was running the meta.py it
imported at startup -- even the lenient reader added for that case was
newer than the process. So the autostart compares builds too: the server
publishes a content hash of the sources it loaded (`/api/me`, and the
`Server` header), and a server older than the clone on disk is stopped
and respawned. Nothing is lost -- the viewer is a stateless file reader.
The "leave a foreign process alone" rule is untouched, and since review 49
it is three-deep: the port must serve the marker page, ONE /api/me
response must carry the marker and name the pid (two responses meant the
port could change hands in between), and the pid must still belong to a
python process. Any doubt leaves it running and says so.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import liveness, paths, spawn

# Windows delays a localhost refusal ~2s (SYN retries before WSAECONNREFUSED
# lands -- measured on this machine), so the connect timeout must sit above
# that or every free port would misread as a hang.
_CONNECT_TIMEOUT = 4.0
# Per socket OPERATION. Not a budget for the exchange: see `_get`.
_HTTP_TIMEOUT = 2.0
# Wall-clock ceiling on one HTTP exchange with the port, deadline enforced.
_HTTP_DEADLINE = 3.0

# The one string that says "this is the xo viewer": on the page (which is
# how `probe` classifies the port) and, since review 49 #2, on /api/me
# (which is how `ensure` knows the identity it is about to act on came
# from a viewer and not from whoever grabbed the port a moment later).
# viewer/server.py serves it from here, so there is one spelling of it.
MARKER = "xo viewer"
_MARKER = MARKER.encode("utf-8")

# A pid is only killed when the process behind it still looks like the
# viewer. Windows image names, matched case-insensitively at the end of
# whatever `liveness.image_of` reports (a name today, a path if that ever
# changes).
_PYTHON_IMAGES = ("python.exe", "pythonw.exe")
# Named in the announcement whenever no window was opened, so the operator
# (and the agent reading stderr) knows the URL alone is not a window.
OPENER = r"bin\xo-viewer.cmd"

# The viewer page's <title>, and therefore the title of the Edge app window
# showing it (verified: class Chrome_WidgetWin_1, title exactly this). A
# browser tab that has the viewer in front reads "xo viewer - <profile> -
# Microsoft Edge", so a PREFIX match finds that too. Must stay in step with
# viewer/index.html; test_viewer_launch asserts they agree.
WINDOW_TITLE = "xo viewer"

# Same contract as ask_cmd._DETACHED: the child is meant to outlive us;
# holding the Popen until interpreter exit is honest about that.
_SPAWNED: list[subprocess.Popen] = []


# Set by every ensure() -- (old build, new build) when it found a server
# older than the code, else None. maybe_start reads it to say so.
LAST_RESTART: tuple[str, str] | None = None

# Set by every ensure() -- why it could not put a current viewer on the
# port, for the "error" and (where there is one to give) "stuck" states.
# None means "no reason to report". Reset per call, like LAST_RESTART.
LAST_ERROR: str | None = None


def server_script() -> Path:
    return paths.repo_defaults() / "viewer" / "server.py"


def _code_files(root: Path) -> list[Path]:
    """Every source the viewer server loads at startup, under `root`.

    viewer/server.py imports xo (paths, meta, liveness, adapters) and
    viewer/fix.py, and serves viewer/index.html; viewer/open.py rides the
    same launcher. That is the set whose age matters, so that is the set
    that is hashed.
    """
    files = [
        root / "viewer" / "server.py",
        root / "viewer" / "fix.py",
        root / "viewer" / "index.html",
        root / "viewer" / "open.py",
        root / "viewer" / "crew.py",
    ]
    found = [path for path in files if path.is_file()]
    package = root / "xo"
    if package.is_dir():
        found.extend(path for path in package.rglob("*.py") if path.is_file())
    crew = root / "alpha" / "room"
    if crew.is_dir():
        found.extend(path for path in crew.glob("*.py")
                     if path.is_file() and not path.name.startswith("test_"))
        found.extend(path for path in crew.glob("*.html") if path.is_file())
    return found


def code_build(root: Path | None = None) -> str:
    """16 hex identifying the CONTENT of the viewer's sources.

    Not the git HEAD: the server serves whatever was on disk when it
    started, so an uncommitted edit is exactly the case that must count as
    a new build (HEAD would call an edited tree unchanged). Path and bytes
    both go in, so a rename or a deletion moves the id as surely as an
    edit does. Runs on every xo command -- a few dozen small files.
    """
    root = paths.repo_defaults() if root is None else Path(root)
    entries: list[tuple[str, Path]] = []
    for path in _code_files(root):
        try:
            name = path.relative_to(root).as_posix()
        except ValueError:  # a listing pointed outside root (tests do this)
            name = path.name
        entries.append((name, path))
    digest = hashlib.sha256()
    for name, path in sorted(entries):
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        try:
            digest.update(path.read_bytes())
        except OSError:
            # Unreadable is a state of its own, and a stable one: it must
            # not hash the same as absent or as empty.
            digest.update(b"<unreadable>")
        digest.update(b"\0")
    # sha256, 16 hex: 64 bits, far past accidental collision for a few dozen
    # files, and short enough to stay readable in the line an operator reads
    # ("server was <old>, code is <new>"). Deliberate collision search is not
    # a threat model here -- the input is this machine's own clone, inside
    # its own trust boundary, and the hash exists to notice that a running
    # server predates an edit, not to resist someone who can already write
    # the sources.
    return digest.hexdigest()[:16]


def _arm(conn: http.client.HTTPConnection, deadline: float) -> bool:
    """Re-arm the socket timeout to the time left; False once none is."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    sock = getattr(conn, "sock", None)
    if sock is not None:
        sock.settimeout(min(remaining, _HTTP_TIMEOUT))
    return True


def _get(
    port: int, path: str, cap: int, deadline_s: float | None = None
) -> tuple[int, bytes] | None:
    """One bounded, non-redirecting GET at 127.0.0.1:<port>. Or None.

    Returns (status, body-so-far); None means the exchange could not be
    had at all (refused, reset, protocol junk).

    `urlopen(timeout=N)` is a PER-SOCKET-OPERATION timeout, not a deadline
    (review 49 #1). A server that sends its headers and then drips one
    byte every 1.9s resets that clock on every read, so `read(4096)` loops
    for the better part of an hour -- holding `ensure()`, and every
    post-kill `probe` poll inside `_stop_server`, with it. So the body is
    read in `read1` chunks with the socket timeout re-armed to what is
    LEFT of a monotonic deadline, and whatever arrived by then is what
    comes back. (The header phase keeps the per-operation bound: http.client
    offers no hook inside `getresponse`, and a server that drips its
    HEADERS is not a case any real one produces.)

    `http.client`, not `urllib.request`, so a redirect is never followed:
    the viewer issues none, so a 3xx is somebody else's server and its
    `Location` is not an address this code should go and fetch.
    """
    deadline = time.monotonic() + (
        _HTTP_DEADLINE if deadline_s is None else deadline_s
    )
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=_HTTP_TIMEOUT)
    try:
        conn.request("GET", path)
        _arm(conn, deadline)
        response = conn.getresponse()
        chunks: list[bytes] = []
        size = 0
        while size < cap:
            if not _arm(conn, deadline):
                break
            try:
                chunk = response.read1(cap - size)
            except (OSError, http.client.HTTPException):
                break  # the deadline landed mid-read; keep what arrived
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return response.status, b"".join(chunks)
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        conn.close()


def probe(port: int, deadline_s: float | None = None) -> str:
    """What is on the port: 'viewer', 'other', or 'free'.

    Socket first, HTTP second: a refused TCP connect proves free; on a
    successful connect, a 200 page carrying the viewer's marker proves it
    is ours; anything else -- a foreign server, a hang, a redirect, a
    non-marker response -- is 'other', which must not be killed, joined,
    or claimed as the viewer.
    """
    with socket.socket() as sock:
        sock.settimeout(_CONNECT_TIMEOUT)
        rc = sock.connect_ex(("127.0.0.1", port))
    if rc in (errno.ECONNREFUSED, 10061):  # 10061 = WSAECONNREFUSED
        return "free"
    if rc != 0:
        return "other"
    result = _get(port, "/", 4096, deadline_s)
    if result is None:
        return "other"
    status, body = result
    # 200 only. A 3xx is deliberately not followed, so its empty body is
    # not the viewer's page no matter where it points.
    return "viewer" if status == 200 and _MARKER in body else "other"


def _spawn_server(port: int) -> None:
    """Launch the viewer detached, logging into ~/.xo/viewer.log.

    DETACHED_PROCESS for the same reason the waiter uses it: the server
    must survive the shell that ran this xo command. If two xo commands
    race, the loser's bind fails and it exits into the log -- harmless.
    """
    script = server_script()
    if not script.is_file():
        raise FileNotFoundError(script)
    log_path = paths.xo_home() / "viewer.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(log_path, "ab")
    stdin = open(os.devnull, "rb")
    try:
        # The viewer outlives whatever xo command started it. If that command
        # ran inside a dispatched turn, the marker must not follow: the crew
        # control path refuses every local-human command from a process
        # that carries it.
        env = {k: v for k, v in os.environ.items() if k != "XO_DISPATCHED_TURN"}
        proc = subprocess.Popen(
            [sys.executable, str(script), "--port", str(port)],
            env=env,
            stdin=stdin,
            stdout=log,
            stderr=log,
            creationflags=spawn.DETACHED_PROCESS,
        )
    finally:
        stdin.close()
        log.close()
    _SPAWNED.append(proc)


def edge_exe() -> str | None:
    # spawn.resolve, not shutil.which: `which` searches the current directory
    # on a stock Windows box, so a repo shipping an `msedge.exe` would get
    # launched by the mere act of opening the viewer from that repo.
    exe = spawn.resolve("msedge")
    if exe:
        return str(exe)
    for candidate in (
        r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe",
        r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe",
        r"%LocalAppData%\Microsoft\Edge\Application\msedge.exe",
    ):
        path = os.path.expandvars(candidate)
        if os.path.isfile(path):
            return path
    return None


def is_viewer_title(title: str) -> bool:
    """Is this window title the viewer's?

    The page keeps "xo viewer" as the LAST thing in its title on every
    route ("xo viewer", "<key> · xo viewer", "#<id> · <key> · xo viewer"),
    so an app window is recognised whatever page it is on. A tabbed Edge
    window showing the same page is titled "... - Microsoft Edge" and does
    not match, which is right: it is not the sidebar window.
    """
    return title == WINDOW_TITLE or title.endswith(" \u00b7 " + WINDOW_TITLE)


def viewer_windows() -> list[int] | None:
    """Handles of every visible window whose title is the viewer's, or None.

    `msedge --app=<url>` ALWAYS creates a new window -- it never focuses an
    existing one -- so every fresh server and every run of the opener used
    to leave another window behind, and they piled up (operator, 2026-09-04:
    "zero auto windows or 100"). Windows itself is the only thing that knows
    what is already on screen, so ask it: EnumWindows + GetWindowText through
    ctypes, no dependency, no shelling out.

    None means "could not look" (no user32, an API that failed) -- distinct
    from `[]`, "looked, nothing there". A caller that cannot look falls back
    to opening, which is exactly the old behaviour.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        callback_type = ctypes.WINFUNCTYPE(
            wintypes.BOOL, wintypes.HWND, wintypes.LPARAM
        )
        user32.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
        found: list[int] = []

        @callback_type
        def visit(hwnd, _):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length:
                buffer = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buffer, length + 1)
                if is_viewer_title(buffer.value):
                    found.append(hwnd)
            return True

        if not user32.EnumWindows(visit, 0):
            return None
        return found
    except Exception:
        return None


def focus_window(hwnd: int) -> bool:
    """Bring an existing viewer window to the front. Best effort.

    Windows only lets the FOREGROUND process steal focus, so this works
    when the operator ran the command themselves and merely flashes the
    taskbar button when an agent ran it in the background. Either way it
    beats opening a second window.
    """
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE: un-minimize, keep the size
        return bool(user32.SetForegroundWindow(hwnd))
    except Exception:
        return False


def dock_window(hwnd: int, width: int) -> bool:
    """Pin a window to the right edge of the primary work area, full height.

    Edge's own `--window-size` / `--window-position` switches are not the
    way: Chromium honours them only for a brand-new browser process (with
    startup boost there almost never is one -- `--app=` is handed to the
    running Edge over IPC and every switch is dropped), and an app window
    for a URL it has seen before comes back at its saved bounds anyway.
    Asking Windows to move the window AFTER it exists sidesteps both.

    The work area (SPI_GETWORKAREA) already excludes the taskbar. This
    process is DPI-unaware, so the rectangle and the SetWindowPos
    coordinates are in the same virtualised space and `width` lands as
    CSS pixels in the page. Best effort: False means the window is where
    Edge put it, which is where it always was before.
    """
    if width <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        area = wintypes.RECT()
        if not user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(area), 0):
            return False
        height = area.bottom - area.top
        width = min(width, area.right - area.left)
        # SWP_NOZORDER | SWP_NOACTIVATE: place it, don't fight for focus.
        return bool(
            user32.SetWindowPos(
                hwnd, 0, area.right - width, area.top, width, height, 0x0004 | 0x0010
            )
        )
    except Exception:
        return False


def _wait_for_window(timeout_s: float) -> int | None:
    """Handle of the viewer window once Edge has shown one, or None.

    The window appears a second or two after Popen returns, and its title
    only becomes the page's once the page has loaded; poll the same title
    lookup the duplicate check uses. A lookup that cannot look (None)
    gives up at once -- there is nothing to wait for.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        found = viewer_windows()
        if found is None:
            return None
        if found:
            return found[0]
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.1)


def open_window(url: str, width: int | None = None) -> str:
    """Put the viewer in front of the operator, without duplicating windows.

    Returns "focused" (one was already open), "edge" (opened a chromeless
    app window), or "browser" (no Edge; default browser), for the caller's
    announcement. A fresh Edge window goes back where it last was
    (`~/.xo/viewer-window.json`, as reported by the page -- see
    `remember_window`) if that is still on a monitor, else is docked as a
    right-hand sidebar `width` pixels wide (config `viewer_window_width`
    when None; 0 leaves placement to Edge entirely). An existing window
    is only brought forward: where the operator has dragged it is where
    it stays.
    """
    existing = viewer_windows()
    if existing:
        focus_window(existing[0])
        return "focused"
    exe = edge_exe()
    if exe:
        proc = subprocess.Popen(
            [exe, f"--app={url}"], creationflags=spawn.DETACHED_PROCESS
        )
        _SPAWNED.append(proc)
        if width is None:
            from . import config

            width = config.defaults()["viewer_window_width"]
        if width > 0:
            hwnd = _wait_for_window(8.0)
            if hwnd is not None:
                saved = saved_window()
                if saved is not None and on_screen(saved):
                    place_window(hwnd, saved)
                else:
                    dock_window(hwnd, width)
        return "edge"
    import webbrowser

    webbrowser.open(url)
    return "browser"


def _server_identity(port: int, deadline_s: float | None = None) -> dict | None:
    """The `/api/me` record of the server on `port` -- server, pid, build.

    ONE response, and the only evidence `ensure` acts on: the marker key
    says the answer came from a viewer, the pid says which process, the
    build says how old. None means the question could not be answered (no
    route, a 404 from a server older than /api/me, a hang, junk JSON),
    which is never treated as permission to kill anything.
    """
    result = _get(port, "/api/me", 1024, deadline_s)
    if result is None:
        return None
    status, body = result
    if status != 200:
        return None
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    remember_window(data.get("window"))
    return data


WINDOW_STATE = "viewer-window.json"


def _is_rect(value) -> bool:
    return (
        isinstance(value, list)
        and len(value) == 4
        and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        and value[2] > 0
        and value[3] > 0
    )


def remember_window(rect) -> None:
    """Write the app window's last reported bounds to ~/.xo/viewer-window.json.

    The page reports where it is on every poll, the server keeps the
    latest in memory and repeats it on /api/me, and every launcher contact
    with the server (each xo command's autostart probe, the pre-restart
    identity check) lands here. So the file is at most one poll behind
    while the window is up, and survives the window closing, the server
    restarting, and a reboot. Best effort, never raises: a placement not
    written costs a window opened at the default dock.
    """
    if not _is_rect(rect):
        return
    try:
        path = paths.xo_home() / WINDOW_STATE
        if path.is_file() and json.loads(path.read_text(encoding="utf-8")) == rect:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rect), encoding="utf-8")
    except (OSError, ValueError):
        pass


def saved_window() -> list[int] | None:
    """[x, y, w, h] from ~/.xo/viewer-window.json, or None."""
    try:
        rect = json.loads((paths.xo_home() / WINDOW_STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return rect if _is_rect(rect) else None


def on_screen(rect: list[int]) -> bool:
    """Does any monitor show part of this rectangle?

    A placement saved on a docked second monitor must not reopen the
    window where nothing can see it; MonitorFromRect with
    MONITOR_DEFAULTTONULL answers exactly that. Unknown = False, and the
    caller docks instead.
    """
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        x, y, w, h = rect
        box = wintypes.RECT(x, y, x + w, y + h)
        user32.MonitorFromRect.restype = ctypes.c_void_p
        return bool(user32.MonitorFromRect(ctypes.byref(box), 0))
    except Exception:
        return False


def place_window(hwnd: int, rect: list[int]) -> bool:
    """Move and size a window to [x, y, w, h]. Best effort."""
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        x, y, w, h = rect
        # SWP_NOZORDER | SWP_NOACTIVATE, as dock_window.
        return bool(user32.SetWindowPos(hwnd, 0, x, y, w, h, 0x0004 | 0x0010))
    except Exception:
        return False


def _python_image(pid: int) -> str | None:
    """The image behind `pid` when it is a python process, else None.

    The second half of "never kill a stranger" (review 49 #2b). The marker
    on /api/me proves the ANSWER came from a viewer; this proves the
    process about to be taskkilled still looks like one, since the server
    could have exited and something foreign taken both the port and the
    pid in between. `image_of` failing (tasklist hung, access denied)
    proves nothing, and proving nothing is not permission to kill.
    """
    try:
        image = liveness.image_of(pid)
    except Exception:
        return None
    if image and image.lower().endswith(_PYTHON_IMAGES):
        return image
    return None


def _preflight() -> str | None:
    """Why a viewer could not be spawned here, or None if one could.

    Run BEFORE anything is stopped (review 49 #3). The worst outcome of a
    spawn that was never going to work -- no server.py, an unwritable
    ~/.xo -- is killing the running server first and then failing, leaving
    the operator with no viewer at all and a traceback where the URL was.
    """
    script = server_script()
    if not script.is_file():
        return f"{script} is missing"
    home = paths.xo_home()
    # _spawn_server creates ~/.xo if it must, so the thing to check is the
    # nearest ancestor that exists: XO_HOME pointed at a FILE is the real
    # failure this catches.
    existing = home
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    log_path = home / "viewer.log"
    if not existing.is_dir():
        return f"{existing} is not a directory, so {log_path} cannot be written"
    if not os.access(existing, os.W_OK):
        # os.access is only advisory on Windows; a permission error that
        # slips past it still becomes "error" via ensure()'s wrapper.
        return f"{existing} is not writable, so {log_path} cannot be written"
    return None


def _server_pid(port: int) -> int | None:
    """The pid of the viewer answering on `port`, or None if unknowable."""
    pid = (_server_identity(port) or {}).get("pid")
    return pid if isinstance(pid, int) else None


def _stop_server(pid: int, port: int, grace: float | None = None) -> bool:
    """End an out-of-date viewer; True once the port is actually free.

    Only ever reached for a server that proved it is ours twice over (the
    marker page AND an /api/me pid). `spawn.kill_tree` is `taskkill /T /F`
    by ABSOLUTE path -- never a bare name, which CreateProcess would look
    for in the current directory first -- and is itself bounded. The wait
    is bounded by the same KILL_GRACE: a kill that did not free the port
    is reported, never waited on forever, and the caller then leaves the
    old server alone rather than starting a second one that cannot bind.
    """
    spawn.kill_tree(pid)  # the probe below is the verdict, not the exit code
    deadline = time.monotonic() + (spawn.KILL_GRACE if grace is None else grace)
    while True:
        if probe(port) == "free":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def _wait_ready(port: int, seconds: float) -> bool:
    """Poll until the port answers as the viewer, or give up."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if probe(port) == "viewer":
            return True
        time.sleep(0.2)
    return probe(port) == "viewer"


def _ensure(port: int) -> str:
    """The body of `ensure`; may raise, which `ensure` turns into "error"."""
    global LAST_RESTART, LAST_ERROR
    state = probe(port)
    if state == "free":
        reason = _preflight()
        if reason is not None:
            LAST_ERROR = reason
            return "stuck"
        _spawn_server(port)
        return "started"
    if state != "viewer":
        return "other"

    build = code_build()
    # ONE response decides the kill (review 49 #2a). The marker page and
    # the pid used to come from two separate connections, so a viewer that
    # exited in between and a foreign process that took the port could,
    # together, get that foreign process taskkilled by pid.
    identity = _server_identity(port) or {}
    old = identity.get("code_build")
    if isinstance(old, str) and old == build:
        return "viewer"
    # A server with no `code_build` at all predates this check, so it is
    # by definition older than the code that looks for one.
    LAST_RESTART = (old if isinstance(old, str) and old else "unknown", build)

    marker = identity.get("server")
    if marker is not None and marker != MARKER:
        # Something answered /api/me that is not a viewer: the port changed
        # hands since the page was fetched.
        LAST_ERROR = (
            f"/api/me on port {port} answered with server={marker!r}, "
            f"not {MARKER!r}"
        )
        return "stuck"
    # A response carrying no marker key at all is a server from before this
    # change -- exactly the servers this feature exists to replace -- so it
    # is accepted, with the image check below as its only guard.
    pid = identity.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return "stuck"
    if _python_image(pid) is None:
        LAST_ERROR = (
            f"pid {pid} on port {port} does not look like the viewer "
            "(not a python process), so it was not stopped"
        )
        print(f"xo: viewer: {LAST_ERROR}", file=sys.stderr)
        return "stuck"
    reason = _preflight()
    if reason is not None:
        # Nothing has been killed yet, and nothing will be: a stale viewer
        # still serving beats no viewer at all.
        LAST_ERROR = reason
        return "stuck"
    if not _stop_server(pid, port):
        return "stuck"
    _spawn_server(port)
    return "restarted"


def ensure(port: int) -> str:
    """Have a CURRENT viewer serving on `port`, if the port allows it.

    NEVER raises: this rides on every xo command and on `viewer/open.py`,
    and a socket error, an unreadable source tree or an unwritable
    ~/.xo/viewer.log must not become a traceback -- least of all one
    printed after the old server was already stopped (review 49 #3).

    Returns one of:

    - "started"   -- the port was free; a server was spawned.
    - "viewer"    -- ours, running the code on disk. Untouched.
    - "restarted" -- ours, older than the code: stopped and respawned.
      `LAST_RESTART` holds (old build, new build) for the announcement.
    - "stuck"     -- ours and older than the code, but it could not be
      ended: no pid to kill, a pid that is not a python process, a spawn
      that would fail anyway, or a kill that did not free the port. Left
      exactly as it was; the operator is told to end it by hand, and
      `LAST_ERROR` carries the reason when there is one to give.
    - "other"     -- something foreign. Never probed further, never killed.
    - "error"     -- the attempt itself failed; `LAST_ERROR` has the
      message. Nothing is known about the port and nothing was started.

    `LAST_RESTART` and `LAST_ERROR` are reset by every call.
    """
    global LAST_RESTART, LAST_ERROR
    LAST_RESTART = None
    LAST_ERROR = None
    try:
        return _ensure(port)
    except Exception as exc:
        LAST_ERROR = f"{type(exc).__name__}: {exc}"
        return "error"


def maybe_start(args) -> None:
    """Probe/start/announce, honoring every off switch. Never raises."""
    try:
        if getattr(args, "no_viewer", False):
            return
        if os.environ.get("XO_NO_VIEWER"):
            return
        from . import config

        defaults = config.defaults()
        if not defaults["viewer_autostart"]:
            return
        port = defaults["viewer_port"]
        url = f"http://127.0.0.1:{port}/"

        state = ensure(port)
        if state == "error":
            # ensure() swallowed something; saying so beats the silence
            # that used to follow, or the traceback open.py used to print.
            print(f"xo: viewer not started: {LAST_ERROR}", file=sys.stderr)
            return
        if state == "viewer":
            # Say what is true. A server is up; whether the operator can
            # SEE anything depends on whether a window is open, which
            # Windows can tell us. Autostart still opens nothing here --
            # reopening a window the operator deliberately closed, on
            # every command, is its own annoyance -- but it no longer
            # claims a window is missing when one is right there.
            if viewer_windows():
                print(f"xo: viewer at {url}  (window open)", file=sys.stderr)
            else:
                print(
                    f"xo: viewer at {url}  (server already running; no window "
                    f"opened -- {OPENER} opens one)",
                    file=sys.stderr,
                )
        elif state == "other":
            print(
                f"xo: viewer not started: port {port} is serving something "
                "else (set viewer_port in ~/.xo/config.json)",
                file=sys.stderr,
            )
        elif state == "stuck":
            # Ours, and stale, but not endable from here. Say so plainly:
            # a silent stale server is what caused this whole change.
            if LAST_ERROR:
                who = LAST_ERROR
            else:
                pid = _server_pid(port)
                who = f"pid {pid} would not stop" if pid else "its pid is unknown"
            print(
                f"xo: viewer at {url} is older than the code but {who} "
                "-- stop it by hand and rerun",
                file=sys.stderr,
            )
        else:
            if state == "restarted" and LAST_RESTART:
                old, new = LAST_RESTART
                print(
                    f"xo: viewer restarted: server was {old}, code is {new}",
                    file=sys.stderr,
                )
            # Fresh server -> also open the app window, once per server
            # lifetime: opening on every command would multiply windows.
            # (`viewer_open: false` keeps autostart server-only.) Guards
            # from review 44 #4 / re-review 48 #1: never open a window onto
            # a port that did not become ready, and open one only when the
            # answering server IS our spawned child (by pid, via /api/me) --
            # readiness alone cannot tell the bind-race winner from the
            # loser, whose child may still be alive.
            ready = _wait_ready(port, 3.0)
            child = _SPAWNED[-1] if _SPAWNED else None
            if not ready:
                print(
                    f"xo: viewer starting at {url}  (not answering yet; "
                    "see ~/.xo/viewer.log)",
                    file=sys.stderr,
                )
            else:
                ours = child is not None and _server_pid(port) == child.pid
                if ours and defaults["viewer_open"]:
                    how = open_window(url)
                    where = {
                        "edge": "Edge app window",
                        "browser": "browser",
                        "focused": "window already open, brought to the front",
                    }[how]
                    print(f"xo: viewer starting at {url}  ({where})", file=sys.stderr)
                else:
                    # A racing autostart's server won the port (it owns the
                    # window), the pid is unknowable, or windows are off.
                    print(
                        f"xo: viewer at {url}  (no window opened -- "
                        f"{OPENER} opens one)",
                        file=sys.stderr,
                    )
    except Exception:
        # The viewer is a convenience; the command it rides on is not.
        pass
