"""`xo wait <id>` -- block until a background dispatch finishes.

Polls the row every couple of seconds. The poll is orphan-aware: if the
waiter that owns the turn dies, `wait` runs the same sweep `xo status` uses
and reports the outcome instead of polling a dead dispatch forever. A
`--timeout` bounds the wait itself; expiry says so and leaves the turn
exactly as it was -- the dispatch keeps running, only the watching stops.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

from . import db, liveness, meta, paths

POLL_SECONDS = 2.0


def _report(project: Path, turn: meta.Turn) -> int:
    turn_dir = meta.resolve_turn_dir(project, turn)
    print(f"turn {turn.id}: {turn.status}  ({turn_dir})")
    return 0 if turn.status == "done" else 1


def run(args) -> int:
    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first", file=sys.stderr)
        return 1

    # --timeout 0 (or negative) means one check and out; None means forever.
    deadline = None
    if args.timeout is not None:
        deadline = time.monotonic() + max(args.timeout, 0)
    conn = db.connect(paths.ledger_path(project))
    try:
        while True:
            turn = db.get(conn, args.id)
            if turn is None:
                print(f"xo: no turn {args.id} in this project", file=sys.stderr)
                return 1
            if turn.status != "pending":
                return _report(project, turn)

            # Deadline before the sweep: liveness probes can take tens of
            # seconds, and a bounded wait must not start work it has no
            # time budget for.
            if deadline is not None and time.monotonic() >= deadline:
                print(
                    f"xo: still pending after {args.timeout}s; the dispatch "
                    "keeps running -- `xo wait` again or check `xo status`",
                    file=sys.stderr,
                )
                return 1

            for swept, action in liveness.sweep(conn, project, only_id=args.id):
                print(f"xo: turn {swept.id} {action} (waiter died)", file=sys.stderr)
            turn = db.get(conn, args.id)
            if turn is not None and turn.status != "pending":
                return _report(project, turn)
            # Never sleep past the deadline; the poll interval is a maximum.
            nap = POLL_SECONDS
            if deadline is not None:
                nap = min(nap, max(deadline - time.monotonic(), 0.05))
            time.sleep(nap)
    finally:
        conn.close()
