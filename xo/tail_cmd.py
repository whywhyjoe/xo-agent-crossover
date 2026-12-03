"""`xo tail <id>` -- a turn's agent event stream, humanized.

The agent's stdout is redirected into `raw.jsonl` as it runs, and Windows
file sharing permits reading while the agent writes, so the stream is
observable mid-flight. Default is a snapshot: everything so far, then the
turn's status. `--follow` keeps printing new events as they land and exits
on its own when the turn leaves `pending` -- or when the dispatch's waiter
is positively dead, so a tail can never outlive what it watches.

Every line is flushed as it is printed: the main consumer is a background
task pane or a `tail`-style terminal, where block buffering would clump
minutes of progress into one late burst.

Formatting is the adapter's job (`format_event`) -- vendor event shapes
stay with the vendor; an agent without a formatter gets bare event types,
which is still progress.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from . import db, liveness, meta, paths
from .adapters import REGISTRY

POLL_SECONDS = 2.0


def _format(adapter, event: dict) -> str | None:
    formatter = getattr(adapter, "format_event", None) if adapter else None
    if formatter is not None:
        try:
            return formatter(event)
        except Exception:
            pass
    # Generic fallback: codex keys events by "type", agy by "event" -- a
    # formatter crash must still leave a visible line, whichever vendor.
    kind = event.get("type") or event.get("event")
    return f"[{kind}]" if kind else None


def _emit(line: str, follow: bool) -> None:
    if follow:
        line = f"{time.strftime('%H:%M:%S')}  {line}"
    print(line, flush=True)


def _checked_turn_dir(project: Path, turn: meta.Turn) -> Path | None:
    """The same containment + identity rule `show` applies: the ledger's
    path is not trusted until it resolves inside `turns/` and the meta.json
    there agrees it is this turn."""
    turn_dir = meta.resolve_turn_dir(project, turn)
    if paths.turns_root(project).resolve() not in turn_dir.parents:
        print(
            f"xo: turn {turn.id} has a turn_dir outside the project's turns "
            f"directory ({turn.turn_dir!r}); the ledger may be corrupt. "
            "Run `xo reindex`.",
            file=sys.stderr,
        )
        return None
    meta_file = turn_dir / meta.META_FILENAME
    if meta_file.is_file():
        on_disk = meta.read(turn_dir)
        if on_disk.id != turn.id or on_disk.turn_dir != turn.turn_dir:
            print(
                f"xo: turn {turn.id} disagrees with the meta.json at {turn_dir} "
                f"(found id {on_disk.id}); the ledger is stale. Run `xo reindex`.",
                file=sys.stderr,
            )
            return None
    return turn_dir


class _Pump:
    """Incremental reader of raw.jsonl: complete lines only, no re-emits.

    The agent appends; a poll can catch a line mid-write, so bytes after
    the last newline stay buffered until their newline arrives.
    """

    def __init__(self, raw: Path, adapter, follow: bool):
        self.raw = raw
        self.adapter = adapter
        self.follow = follow
        self.consumed = 0
        self.fragment = b""
        # Every raw line already shown. When the file SHRINKS -- the waiter
        # prunes heartbeat events out of raw.jsonl the moment the agent
        # exits (waiter._prune_raw) -- a byte cursor would sit past the new
        # end and go silent, losing the result line (codex review of turn
        # 9, 2026-09-04). So a shrink replays the file from the top and
        # emits only lines not seen before: the pruned file is a subset of
        # what streamed, so what comes out is exactly the missing tail.
        self.seen: set[bytes] = set()
        self.replaying = False

    def pump(self) -> None:
        try:
            data = self.raw.read_bytes()
        except OSError:
            return
        if len(data) < self.consumed:
            self.consumed = 0
            self.fragment = b""
            self.replaying = True
        new = data[self.consumed:]
        if not new:
            self.replaying = False
            return
        self.consumed = len(data)
        self.fragment += new
        while b"\n" in self.fragment:
            line, self.fragment = self.fragment.split(b"\n", 1)
            if self.replaying and line in self.seen:
                continue
            self.seen.add(line)
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                event = json.loads(text)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            out = _format(self.adapter, event)
            if out:
                _emit(out, self.follow)
        self.replaying = False


def run(args) -> int:
    # The pane and redirected files may not be UTF-8; agent text (smart
    # quotes and the like) must degrade to '?' rather than crash the tail.
    try:
        sys.stdout.reconfigure(errors="replace")
    except (AttributeError, OSError):
        pass

    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first", file=sys.stderr)
        return 1

    conn = db.connect(paths.ledger_path(project))
    try:
        turn = db.get(conn, args.id)
    finally:
        conn.close()
    if turn is None:
        print(f"xo: no turn {args.id} in this project", file=sys.stderr)
        return 1

    turn_dir = _checked_turn_dir(project, turn)
    if turn_dir is None:
        return 1

    adapter = REGISTRY.get(turn.agent)
    pump = _Pump(turn_dir / "raw.jsonl", adapter, args.follow)
    _emit(f"turn {turn.id}: {turn.status}  {turn.agent} {turn.kind}", args.follow)
    pump.pump()

    if not args.follow:
        if turn.status == "pending":
            print(
                f"turn {turn.id}: pending  (`xo tail {turn.id} --follow` keeps watching)",
                flush=True,
            )
        else:
            print(f"turn {turn.id}: {turn.status}", flush=True)
        return 0

    while True:
        try:
            current = meta.read(turn_dir)
        except (OSError, ValueError):
            current = None  # transient lock or mid-replace; keep watching
        if current is not None and current.status != "pending":
            pump.pump()  # drain whatever landed with the finalize
            _emit(
                f"turn {current.id}: {current.status}  (`xo show {current.id}` "
                "prints the response)",
                True,
            )
            return 0 if current.status == "done" else 1
        if current is not None and not liveness.waiter_is_alive(current):
            _emit(
                f"turn {current.id}: its dispatch died; `xo status` will "
                "reconcile it",
                True,
            )
            return 1
        time.sleep(POLL_SECONDS)
        pump.pump()
