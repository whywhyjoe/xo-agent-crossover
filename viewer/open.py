"""Open the xo viewer in a chromeless Edge app-mode window.

The sidebar way in: `bin\\xo-viewer.cmd` runs this. It makes sure the
server is up on the configured port (same probe/spawn as xo's own
autostart -- a foreign server on the port is reported, never touched),
waits for it to answer, then opens Edge with `--app=<url>`: no tabs, no
address bar, and none of the tabbed-window minimum-width limits, so the
window docks beside an editor at feed width. No Edge on the machine
falls back to the default browser (chrome and all).

Read-only over ~/.xo like everything here; the one thing it launches is
a browser window on the operator's own desktop.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import config, viewer_launch  # noqa: E402

_WAIT_SECONDS = 6.0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--print-url",
        action="store_true",
        help="print the viewer URL for the configured port and exit",
    )
    args = parser.parse_args(argv)

    port = config.defaults()["viewer_port"]
    url = f"http://127.0.0.1:{port}/"
    if args.print_url:
        print(url)
        return 0

    state = viewer_launch.ensure(port)
    if state == "other":
        print(
            f"xo viewer: port {port} is serving something else; "
            "set viewer_port in ~/.xo/config.json",
            file=sys.stderr,
        )
        return 1
    if state == "error":
        # ensure() never raises any more (review 49 #3): what used to reach
        # here as a traceback -- an unwritable ~/.xo/viewer.log, a missing
        # server.py, a socket that failed -- is one line and a exit code.
        print(
            f"xo viewer: not started: {viewer_launch.LAST_ERROR}", file=sys.stderr
        )
        return 1
    if state == "stuck":
        # Older than the code and not stoppable from here. Opening a window
        # onto it would show the operator a page the code no longer agrees
        # with, so say what is wrong and stop.
        reason = viewer_launch.LAST_ERROR or "it could not be stopped"
        print(
            f"xo viewer: the server on {url} is older than the code and was "
            f"left alone ({reason}) -- stop it by hand and rerun",
            file=sys.stderr,
        )
        return 1
    if state == "restarted":
        old, new = viewer_launch.LAST_RESTART or ("unknown", "?")
        print(f"xo viewer: restarted: server was {old}, code is {new}", file=sys.stderr)
    if state in ("started", "restarted"):
        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if viewer_launch.probe(port) == "viewer":
                break
            time.sleep(0.2)
        else:
            print(
                f"xo viewer: server did not answer on {url} within "
                f"{_WAIT_SECONDS:.0f}s; see ~/.xo/viewer.log",
                file=sys.stderr,
            )
            return 1

    how = viewer_launch.open_window(url)
    if how == "focused":
        # Edge always makes a NEW window, so opening again would pile them
        # up; the existing one is brought forward instead.
        print(f"xo viewer: {url}  (already open; brought to the front)")
    elif how == "edge":
        print(f"xo viewer: {url}  (Edge app window)")
    else:
        print(f"xo viewer: {url}  (no Edge found; opened the default browser)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
