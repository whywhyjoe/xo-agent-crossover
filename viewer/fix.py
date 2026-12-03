"""The viewer's one action: hand an error to an interactive Claude Code.

Operator decision 2026-09-04 (`PLAN-viewer-fix-link.md`). A `fix` link
beside an error the page shows POSTs identifiers to `/api/fix`; this
module composes a prompt from what is on disk, writes it to a temp file
OUTSIDE the project, and opens a console window running `claude`
interactively in the xo clone, seeded with one line that points at the
file. No turn, no recipient, nothing recorded, nothing written under
`~/.xo` by the serving path. The window that appears is the confirmation;
closing it is the undo.

What the launched session is told (operator, 2026-09-04): triage first --
say whether the error is a real problem at all; fix STATE freely (a
turn's files, meta.json, the ledger, then `xo reindex`), asking before
deleting a turn directory; never edit SOURCE -- if the fault is in xo or
the viewer code, write a plan into `.scratch/` (gitignored) and print the one-line
prompt for a real Claude Code session to run; never `xo ask`.

The HTTP checks (Origin, token, body shape, rate limit) live in
server.py next to the other routes; this module is the part that does
not need a socket to test.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from xo import meta, spawn
from xo.adapters import claude as claude_adapter

# Minted once per server process, never written to disk, never on
# /api/me. The served page carries it; a page from anywhere else cannot
# read the served page (the server sends no CORS header, ever), so it
# cannot learn the token.
TOKEN = secrets.token_urlsafe(32)
TOKEN_HEADER = "X-XO-Fix-Token"
TOKEN_META = "xo-fix-token"
TOKEN_PLACEHOLDER = "__XO_FIX_TOKEN__"

BODY_CAP = 1024  # two identifier fields never need more

# One launch per (project, item) per minute, and one per ten seconds
# server-wide: a stuck poll or a double-click cannot pop terminals in a
# loop.
ITEM_WINDOW_S = 60.0
GLOBAL_WINDOW_S = 10.0


class RateLimiter:
    def __init__(self, item_window: float = ITEM_WINDOW_S, global_window: float = GLOBAL_WINDOW_S):
        self._item_window = item_window
        self._global_window = global_window
        self._items: dict[tuple, float] = {}
        self._last: float | None = None
        self._lock = threading.Lock()

    def allow(self, key: tuple, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            if self._last is not None and now - self._last < self._global_window:
                return False
            seen = self._items.get(key)
            if seen is not None and now - seen < self._item_window:
                return False
            self._items[key] = now
            self._last = now
            return True


LIMITER = RateLimiter()

SIDE_TURN = "turn error"
SIDE_PROBLEM = "viewer problems"
SIDE_STALE = "stale turn"
SIDE_SERVER = "viewer server error"

# The survivor wording the waiter writes (tests/test_kill_truthfulness.py
# and index.html's errTone key on it too).
_SURVIVOR = "may still be running"


def compose(
    *,
    clone: Path,
    project: Path | None,
    side: str,
    error: str,
    turn: meta.Turn | None = None,
    turn_dir: Path | None = None,
    problem_dir: str | None = None,
    state_root: Path | None = None,
) -> str:
    """The self-contained prompt for one error. Pure: reads nothing.
    `project` is None for a server-side error, which belongs to no
    project; `state_root` then names `~/.xo` so the session knows where
    the state lives."""
    key = project.name if project is not None else None
    lines = [
        "# xo fix session",
        "",
        "You were opened by the xo viewer's `fix` link. The operator is",
        "sitting at this terminal. Read this whole file before acting.",
        "",
        "## What was shown",
        "",
        f"- xo clone (your cwd): `{clone}`",
    ]
    if project is not None:
        lines += [
            f"- project key: `{key}`",
            f"- project state dir: `{project}`",
        ]
    elif state_root is not None:
        lines += [f"- xo state root: `{state_root}`"]
    if turn is not None and turn_dir is not None:
        lines += [
            f"- turn: #{turn.id} ({turn.agent}, {turn.kind}, status `{turn.status}`)",
            f"- turn directory (absolute): `{turn_dir}`",
        ]
    if problem_dir and project is not None:
        lines += [f"- turn directory (absolute): `{project / 'turns' / problem_dir}`"]
    lines += [
        f"- reported by: {side}",
        "- exact error text:",
        "",
        "```",
        error.strip(),
        "```",
        "",
    ]
    if side == SIDE_PROBLEM:
        lines += [
            "A `viewer problems` entry means the viewer could not read that",
            "turn's `meta.json` (or refused it). That is usually xo or viewer",
            "code -- a schema skew, a field the reader does not know, a",
            "record left half-written -- not the dispatched agent.",
            "",
        ]
    elif side == SIDE_SERVER:
        lines += [
            "The viewer SERVER (`viewer/server.py`) raised while answering a",
            "request; the page showed `error: ...` in its header. The text",
            "above is the exception and its traceback, verbatim. This is",
            "viewer or xo code meeting something on this machine's disk it did",
            "not expect -- a record it cannot read, a path it cannot stat, a",
            "configuration it did not foresee. Find which; if the cure is in",
            "the state, fix it; if it is in the code, step 4 below.",
            "",
        ]
    elif side == SIDE_STALE:
        lines += [
            "A `stale` turn is `pending` whose waiter process is provably dead.",
            "`xo status` is the reconciler (it marks such turns `orphaned` and",
            "kills a surviving agent it can identify). Run it first and see",
            "what it says.",
            "",
        ]
    else:
        lines += [
            "A turn's recorded `error` is why it ended non-`done`. That is",
            "usually the dispatched agent run (the vendor CLI, its sandbox,",
            "a timeout), sometimes xo's dispatch machinery.",
            "",
        ]
    if _SURVIVOR in error or (turn is not None and turn.agent_pid and side == SIDE_STALE):
        pid = turn.agent_pid if turn is not None else None
        lines += [
            "## Before anything else: a process may still be running",
            "",
            f"The record names agent pid {pid if pid else '(see the error text)'}"
            + (f" with creation time {turn.agent_start}" if turn is not None and turn.agent_start else "")
            + ". Check whether it is still alive by IDENTITY (pid and",
            "creation time together -- Windows recycles pids; `xo status` does",
            "this check for you). Never kill it without the operator's say-so;",
            "if it is alive, say so and ask.",
            "",
        ]
    lines += [
        "## What to do",
        "",
        "1. **Triage first.** Read `DESIGN.md` and `CLAUDE.md` in the clone,",
        "   then the turn's files: `meta.json`, `stderr.log`, `xo.log`,",
        "   `waiter.log`, `raw.jsonl` (and `xo show <id> --meta`). Decide",
        "   whether this error is a real problem, a transient one that",
        "   already resolved, or expected (a timeout the operator chose, an",
        "   agent that refused). Say which, plainly. If it is nothing, stop.",
        "2. **Decide where the fault is:** xo's code, the viewer's code, or",
        "   the dispatched agent / its vendor CLI / this machine's",
        "   configuration.",
        "3. **State is yours to fix.** You may edit what is under the xo",
        "   state root -- this turn's files, its `meta.json`, the ledger --",
        "   to clear the problem. `meta.json` is the record of truth and the",
        "   ledger is a rebuildable index: after touching any `meta.json`, run",
        "   `xo reindex` in the project. Ask before DELETING a turn directory;",
        "   turns are the record. Machine configuration (PATH, a vendor CLI",
        "   install, a Store alias) is also yours, with the operator watching.",
        "4. **Source is not.** If the only real fix is a change to xo or",
        "   viewer code, do NOT edit it here. Write a plan to",
        f"   `.scratch/FIX-{datetime.now(timezone.utc).strftime('%Y-%m-%d')}-{key or 'viewer'}"
        + (f"-{turn.id}" if turn is not None else "")
        + ".md` in the clone (what is wrong, where, the fix, how to test",
        "   it, which rule in DESIGN.md it touches), then print exactly one",
        "   line the operator can paste into a real Claude Code session in",
        "   the clone: `Read .scratch/FIX-....md and do what it says.` Then",
        "   stop.",
        "5. **Never dispatch.** Do not run `xo ask` -- this session is a",
        "   repair, not a round. Do not pass `--no-viewer` or set",
        "   `XO_NO_VIEWER` on any xo command; those switches are the",
        "   operator's.",
        "",
        "Useful: `xo status` (the sweep; it reconciles stale turns),",
        "`xo show <id> --meta`, `xo doctor`, and the viewer API at",
        "`/api/projects/<key>/turns` on the port the viewer printed.",
        "",
    ]
    return "\n".join(lines)


def prompt_path(key: str, item: str) -> Path:
    """`%TEMP%\\xo-fix-<key>-<item>.md` -- outside the project, always."""
    return Path(tempfile.gettempdir()) / f"xo-fix-{key}-{item}.md"


def locate_claude() -> Path:
    """The claude to launch, resolved with the agent-binary discipline
    (never a bare name, never cwd). On this machine that is a native
    `.local\\bin\\claude.exe`; elsewhere the npm `.cmd` shim -- both fine
    under `start`."""
    found = spawn.resolve("claude")
    if found is None:
        raise FileNotFoundError("claude not found on PATH")
    return found


def launch(clone: Path, prompt_file: Path, binary: Path | None = None) -> int:
    """Open a console window running claude interactively in `clone`.

    `cmd /c start "xo fix" /D <clone> <claude> "<seed line>"`: `start`
    gives the session its own console (an interactive CLI needs one; the
    cmd that launches it is CREATE_NO_WINDOW so nothing flashes), `/D`
    and cwd both point at the clone so the session lands there, and the
    seed line is short -- the composed prompt is in the file, so the
    32767-char argv cap is never near. The environment is scrubbed the
    way a dispatch is (`claude.launch_env`): a nested session inheriting
    the parent's CLAUDE* variables may crash. Returns the launcher's pid;
    the claude process is the operator's from here on.
    """
    binary = binary or locate_claude()
    seed = f"Read the file {prompt_file} and do what it says."
    argv = [
        spawn.system_exe("cmd"),
        "/c",
        "start",
        "xo fix",
        "/D",
        str(clone),
        str(binary),
        seed,
    ]
    proc = subprocess.Popen(
        argv,
        cwd=str(clone),
        env=claude_adapter.launch_env(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=spawn.CREATE_NO_WINDOW,
    )
    return proc.pid


def write_prompt(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
