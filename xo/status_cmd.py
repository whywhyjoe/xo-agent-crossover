"""`xo status` -- pending turns plus the last ten, for this project.

Pending rows print first and unconditionally: the skill's first rule is
"xo status -- if anything is pending, report it and stop", so a pending turn
must be impossible to scroll past.
"""

from __future__ import annotations

import json
import sys
import textwrap

from . import db, liveness, paths


def _fmt(turn) -> str:
    tokens = ""
    if turn.input_tokens is not None or turn.output_tokens is not None:
        submitted = turn.input_tokens or 0
        out = turn.output_tokens or 0
        cached = turn.cached_input_tokens
        # A big submitted total reads as an alarm when most of it came back
        # from the vendor's prompt cache (a codex review: 2.8M in, 2.64M
        # cached, ~150k actually fresh), so print the fresh figure beside
        # it. Fresh is computed here, never stored. None means no split was
        # reported (antigravity, or a record older than the field), and a
        # cached value outside [0, input] is a corrupt record -- both print
        # the old form rather than a guess or a negative.
        if cached is not None and 0 <= cached <= submitted:
            tokens = f"{submitted} ({submitted - cached} fresh)/{out}"
        else:
            tokens = f"{submitted}/{out}"
    line = (
        f"{turn.id:>4}  {turn.status:<8}  {turn.agent:<6}  "
        f"{turn.kind:<14}  {turn.ts:<20}  {tokens}"
    )
    # A row that cannot say why it failed sends the operator hunting through
    # the turn directory. One shortened line here answers it in place; the
    # full text is in meta.json and in --json.
    if turn.error:
        line += "\n" + textwrap.shorten(f"      {turn.error}", width=100)
    return line


def run(args) -> int:
    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first", file=sys.stderr)
        return 1

    conn = db.connect(paths.ledger_path(project))
    try:
        # Reconcile before reporting: a pending row whose waiter is dead is
        # either finished-but-unindexed (recover it from meta.json) or truly
        # abandoned (kill the agent tree, mark it orphaned). Either way the
        # table below shows what is actually true.
        swept = [
            {"id": turn.id, "action": action}
            for turn, action in liveness.sweep(conn, project)
        ]
        for entry in swept:
            print(
                f"xo: turn {entry['id']} {entry['action']} (waiter died)",
                file=sys.stderr,
            )
        pending = db.by_status(conn, "pending")
        latest = db.recent(conn, 10)
    finally:
        conn.close()

    if getattr(args, "json", False):
        payload = {
            "project_key": project.name,
            "project_dir": str(project),
            "swept": swept,
            "pending": [t.as_dict() for t in pending],
            "recent": [t.as_dict() for t in latest],
        }
        print(json.dumps(payload, indent=2))
        return 0

    if not pending and not latest:
        print("no turns yet")
        return 0

    header = f"{'id':>4}  {'status':<8}  {'agent':<6}  {'kind':<14}  {'ts':<20}  in (fresh)/out"
    print(header)
    seen = set()
    for turn in pending:
        print(_fmt(turn))
        seen.add(turn.id)
    for turn in latest:
        if turn.id not in seen:
            print(_fmt(turn))
    return 0
