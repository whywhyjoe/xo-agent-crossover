"""xo viewer -- ledger reader and optional scoped crew companion.

Companion product, not an xo feature. The dependency arrow points one way:
this file imports xo (paths, meta, liveness, adapters) and reads the files
xo writes; xo does not know the viewer exists and never will. Ledger routes
do not write into XO_HOME -- meta.json is read tolerantly, the ledger is not
opened at all (meta.json is the truth and needs no index at viewer scale),
and liveness is used only for its read-only judgment (`waiter_is_alive`),
never `sweep`. Crew commands are isolated in viewer/crew.py. A pending turn
whose owner is dead renders as "stale" with a
pointer to `xo status`, which is the reconciler.

Run: python viewer/server.py [--port 8700]
Binds 127.0.0.1 only. Ctrl-C to stop; it holds no state worth keeping.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import liveness, meta, paths, viewer_launch  # noqa: E402
from xo.adapters import REGISTRY  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fix  # noqa: E402  (viewer/fix.py -- the one action endpoint's guts)
from viewer import crew  # noqa: E402  (viewer/crew.py -- scoped optional crew companion)

INDEX_HTML = Path(__file__).resolve().parent / "index.html"

# The build this process is RUNNING -- hashed once, at import, from the
# sources actually loaded. A server outlives its code (one from 08-30 was
# still refusing 09-04's turns over a meta field added in between), and a
# process cannot notice that about itself; publishing the id it started
# with is what lets the launcher notice for it. Import-time on purpose:
# recomputing per request would report the code on disk, not the code
# running, which is the exact lie this exists to prevent.
CODE_BUILD = viewer_launch.code_build()

# A response.md from a big review can be hundreds of KB; a runaway file
# should not take the page down with it. Truncation is flagged, not silent.
TEXT_CAP = 2 * 1024 * 1024
EVENTS_CAP = 512 * 1024


def projects_root() -> Path:
    return paths.xo_home() / paths.PROJECTS_DIRNAME


def resolve_project(key: str) -> Path | None:
    """The project directory for `key`, or None if invalid or absent.

    The key came from a URL, so it is treated exactly like the operator
    input in xo.paths: validated as a single safe component, then required
    to resolve inside the projects root.
    """
    try:
        paths.safe_component(key, "project key")
    except ValueError:
        return None
    root = projects_root().resolve()
    candidate = (root / key).resolve()
    if candidate.parent != root or not candidate.is_dir():
        return None
    return candidate


# Finished turns never change, but the 2s poll re-parses every meta.json
# without this: a stat-keyed cache makes each poll cost one stat per turn
# plus a parse only for turns that actually changed (review 44 #6). The
# key is (mtime_ns, size, ino), not mtime alone -- an atomic replace that
# happens to preserve the timestamp (coarse filesystem, mtime-preserving
# copy) still changes the file id and almost always the size, so it
# cannot pin a stale record forever (re-review 48 #2).
_meta_cache: dict[str, tuple[tuple[int, int, int], meta.Turn]] = {}


def _stat_key(stat: os.stat_result) -> tuple[int, int, int]:
    return (stat.st_mtime_ns, stat.st_size, stat.st_ino)


def _read_meta_lenient(child: Path) -> meta.Turn:
    """meta.read, minus the unknown-field refusal.

    Core xo rejects fields it cannot name because additions only come from
    newer xo versions and the ledger must not index what it cannot store.
    A viewer is the other side of that bargain: a long-lived display
    process, so a field written after it started (the `error` field landed
    while a morning's server was still serving) is version skew, not
    corruption. Ignore what we cannot name, show the rest. Missing fields
    and validate() stay exactly as strict as meta.read.
    """
    data = json.loads((child / meta.META_FILENAME).read_text(encoding="utf-8"))
    known = set(meta.FIELDS)
    data = {k: v for k, v in data.items() if k in known}
    missing = known - set(data) - meta.ADDED_FIELDS
    if missing:
        raise ValueError(f"{child}: missing meta fields {sorted(missing)}")
    for name in meta.ADDED_FIELDS - set(data):
        data[name] = None
    turn = meta.Turn(**data)
    turn.validate()
    return turn


def _read_meta_cached(child: Path) -> meta.Turn:
    stamp = _stat_key((child / meta.META_FILENAME).stat())
    key = str(child)
    hit = _meta_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    turn = _read_meta_lenient(child)
    _meta_cache[key] = (stamp, turn)
    return turn


def load_turns_tolerant(project: Path) -> tuple[list[meta.Turn], list[str]]:
    """Every readable turn under `project`, plus notes about unreadable ones.

    Deliberately weaker than db.load_turns: the ledger refuses a corrupt set
    because it must not index it, but a viewer's job is to show whatever is
    actually there and say what it could not read.
    """
    turns: list[meta.Turn] = []
    problems: list[str] = []
    root = paths.turns_root(project)
    if not root.is_dir():
        return turns, problems
    for child in sorted(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            turn = _read_meta_cached(child)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            problems.append(f"{child.name}: {exc}")
            continue
        # Same rule as xo core (db.load_turns), applied tolerantly: a
        # turn_dir that does not name the directory it sits in is refused,
        # never resolved -- otherwise a crafted meta.json makes every later
        # file read (prompt, response, raw.jsonl) follow an arbitrary path
        # out of XO_HOME (review 44 #2).
        actual = meta.relative_turn_dir(project, child)
        if turn.turn_dir != actual:
            problems.append(
                f"{child.name}: turn_dir says {turn.turn_dir!r}; refused"
            )
            continue
        turns.append(turn)
    turns.sort(key=lambda t: t.id)
    return turns, problems


def annotate(
    turn: meta.Turn, project: Path | None = None, previews: bool = False
) -> dict:
    """Turn -> JSON dict, plus derived facts meta.json cannot hold:
    whether a pending turn's dispatch is actually still alive, and how long
    the turn ran (finish time approximated by the mtime of response.md,
    falling back to meta.json's last write; live elapsed for pending).
    `previews` adds prompt/response heads -- requested only by views that
    render them (review 44 #6: the wide table never did, yet paid for
    them on every poll)."""
    data = turn.as_dict()
    if turn.status == "pending":
        try:
            data["stale"] = not liveness.waiter_is_alive(turn)
        except Exception:
            data["stale"] = False  # a failed probe proves nothing
    if project is not None:
        data["duration_s"] = _duration_seconds(project, turn)
        data["last_activity_ts"] = _last_activity_ts(project, turn)
        if turn.model is None:
            # "Claude default" is honest at dispatch and wrong the moment
            # the answer is known: the adapter's first init event names the
            # model that is actually working (operator, 2026-09-04). Read
            # it from the head of raw.jsonl, stat-cached, so a pending turn
            # shows its real model on the next poll without waiting for
            # the waiter to finalize -- and a finished turn whose record
            # never got it (old timeouts) shows it too. Nothing is written.
            data["model_seen"] = _early_model_cached(project, turn)
        if turn.status == "pending":
            data["last_event"] = _last_event_line(project, turn)
        if previews:
            turn_dir = meta.resolve_turn_dir(project, turn)
            data["prompt_head"] = _head_cached(
                turn_dir / "prompt.md", skip_preamble=bool(turn.role)
            )
            data["response_head"] = _head_cached(turn_dir / "response.md")
    return data


# The sidebar feed shows one-line previews of every turn without opening it,
# so the turn list carries the head of prompt.md/response.md. Reads stay
# bounded (8KB) because this runs per turn on every 2s poll.
_HEAD_BYTES = 8192
_HEAD_CHARS = 400

# Heads are re-read only when the file changes (same key as _meta_cache).
_head_cache: dict[str, tuple[tuple[int, int, int], str | None]] = {}


def _head_cached(path: Path, skip_preamble: bool = False) -> str | None:
    try:
        stamp = _stat_key(path.stat())
    except OSError:
        return None
    key = str(path)
    hit = _head_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    value = _head(path, skip_preamble)
    _head_cache[key] = (stamp, value)
    return value


def _head(path: Path, skip_preamble: bool = False) -> str | None:
    try:
        with path.open("rb") as handle:
            raw = handle.read(_HEAD_BYTES)
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    if skip_preamble:
        # A role dispatch prepends the role preamble, then "---", then the
        # request; the preview should show the request. CRLF-aware.
        for sep in ("\r\n---\r\n", "\n---\n"):
            cut = text.find(sep)
            if cut >= 0:
                text = text[cut + len(sep):]
                break
    text = text.strip()
    return text[:_HEAD_CHARS] if text else None


def _last_event_line(project: Path, turn: meta.Turn) -> str | None:
    """The most recent humanized event of a running turn, for inline display.

    Reads only the tail of raw.jsonl -- this runs per pending turn on every
    2s poll of the turn list, so it must stay cheap.
    """
    raw = meta.resolve_turn_dir(project, turn) / "raw.jsonl"
    try:
        size = raw.stat().st_size
        with raw.open("rb") as handle:
            handle.seek(max(0, size - 8192))
            tail = handle.read()
    except OSError:
        return None
    adapter = REGISTRY.get(turn.agent)
    for line in reversed(tail.splitlines()):
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        out = _render(adapter, event)
        if out:
            return out
    return None


def _render(adapter, event: dict) -> str | None:
    """One line for an event, on the same contract as `xo tail`.

    An adapter's `format_event` returning None means "skip this one" (the
    claude adapter skips periodic rate_limit_events, for instance), and the
    viewer honours it. Only an adapter WITHOUT a formatter, or one whose
    formatter raises, falls back to the bare event type -- unknown is still
    progress worth showing, but a deliberate skip is not unknown.
    """
    formatter = getattr(adapter, "format_event", None) if adapter else None
    if formatter is not None:
        try:
            return formatter(event)
        except Exception:
            pass
    kind = event.get("type") or event.get("event")
    return f"[{kind}]" if kind else None


def _finish_mtime(turn_dir: Path) -> float | None:
    """When a finished turn finished, approximated by the mtime of
    response.md, falling back to meta.json's last write."""
    for name in ("response.md", meta.META_FILENAME):
        try:
            return (turn_dir / name).stat().st_mtime
        except OSError:
            continue
    return None


def _duration_seconds(project: Path, turn: meta.Turn) -> int | None:
    from datetime import datetime, timezone

    try:
        start = datetime.fromisoformat(turn.ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return None
    if turn.status == "pending":
        end = datetime.now(timezone.utc).timestamp()
    else:
        end = _finish_mtime(meta.resolve_turn_dir(project, turn))
        if end is None:
            return None
    return max(0, int(end - start))


def _iso_utc(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _last_activity_ts(project: Path, turn: meta.Turn) -> str | None:
    """When this turn last did anything, as an ISO UTC stamp.

    `ts` is creation time. A long review that started an hour ago and
    wrote an event a moment ago is the most active turn there is, and the
    default sort must say so (operator, 2026-09-04): so this is the max of
    `ts`, the last event's time while pending (raw.jsonl's mtime), and the
    finish time once done (`_finish_mtime`). Stats only, no parse.
    """
    from datetime import datetime

    try:
        start = datetime.fromisoformat(turn.ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return turn.ts
    turn_dir = meta.resolve_turn_dir(project, turn)
    latest = start
    if turn.status == "pending":
        try:
            latest = max(latest, (turn_dir / "raw.jsonl").stat().st_mtime)
        except OSError:
            pass
    else:
        end = _finish_mtime(turn_dir)
        if end is not None:
            latest = max(latest, end)
    return _iso_utc(latest) if latest > start else turn.ts


# The model named by the adapter's first init event, cached on raw.jsonl's
# (mtime, size, inode) so a poll costs a stat per model-less turn.
_early_model_cache: dict[str, tuple[tuple[int, int, int], str | None]] = {}


def _early_model_cached(project: Path, turn: meta.Turn) -> str | None:
    adapter = REGISTRY.get(turn.agent)
    peek = getattr(adapter, "early_model", None) if adapter else None
    if peek is None:
        return None
    raw = meta.resolve_turn_dir(project, turn) / "raw.jsonl"
    try:
        stamp = _stat_key(raw.stat())
    except OSError:
        return None
    key = str(raw)
    hit = _early_model_cache.get(key)
    if hit is not None and hit[0] == stamp:
        return hit[1]
    try:
        value = peek(raw.parent)
    except Exception:
        value = None
    value = value if isinstance(value, str) and value else None
    _early_model_cache[key] = (stamp, value)
    return value


def load_turn(project: Path, turn_id: int) -> meta.Turn | None:
    """One turn by id, without loading the whole project (review 44 #6).

    Turn directories are named NNNN-agent-kind, so the id prefix finds the
    directory directly; the same containment rule as load_turns_tolerant
    applies before anything resolves through the record.
    """
    root = paths.turns_root(project)
    if not root.is_dir():
        return None
    prefix = f"{turn_id:04d}-"
    for child in root.iterdir():
        if not child.is_dir() or not child.name.startswith(prefix):
            continue
        # A corrupt or mismatched candidate is skipped, not fatal: a broken
        # directory sharing the id prefix must not mask the valid turn
        # (re-review 48 #3).
        try:
            turn = _read_meta_cached(child)
        except (OSError, ValueError, json.JSONDecodeError):
            continue
        if turn.id != turn_id or turn.turn_dir != meta.relative_turn_dir(project, child):
            continue
        return turn
    return None


def project_summary(project: Path) -> dict:
    turns, problems = load_turns_tolerant(project)
    counts: dict[str, int] = {}
    running = stale = 0
    running_s = None  # elapsed of the longest-running live dispatch
    for turn in turns:
        counts[turn.status] = counts.get(turn.status, 0) + 1
        if turn.status == "pending":
            if annotate(turn).get("stale"):
                stale += 1
            else:
                running += 1
                elapsed = _duration_seconds(project, turn)
                if elapsed is not None:
                    running_s = max(running_s or 0, elapsed)
    tokens_in = sum(t.input_tokens or 0 for t in turns)
    tokens_out = sum(t.output_tokens or 0 for t in turns)
    # The cache split is summed only over the turns that actually report
    # one, and is None when no turn does -- a project of antigravity turns
    # (which reports no split at all) must show no fresh figure rather than
    # claim every submitted token was fresh. Fresh itself is never stored:
    # the page computes input - cached at display time.
    # ...and it is None as soon as ONE counted turn lacks a split: a
    # partial sum would be shown against the whole project's total and
    # read as "everything else was fresh", which is the alarm this field
    # exists to silence (caught live on the first render: 19.8M with an
    # 8k fresh figure that belonged to a single turn).
    with_input = [t for t in turns if t.input_tokens is not None]
    cached = [t.cached_input_tokens for t in with_input]
    if any(c is None for c in cached):
        cached = []
    # A project's last activity is the max over its turns (see
    # _last_activity_ts) -- a stat per turn per poll, no parse.
    stamps = [(a, t) for t in turns if (a := _last_activity_ts(project, t))]
    activity = [a for a, _ in stamps]
    # ...and the turn the overview summarises is the one that was last
    # BUSY, not the last CREATED. With turn #1 still running and a later
    # #2 already done, turns[-1] made the card say "1 running" above #2's
    # done status and response head -- true counts, wrong turn (codex
    # review, 2026-09-04). Ties go to the higher id. Same per-turn stamps
    # the max above already cost; no extra stat.
    busiest = (
        max(stamps, key=lambda pair: (pair[0], pair[1].id))[1]
        if stamps
        else (turns[-1] if turns else None)
    )

    # Turns per day for the last 14 days (oldest first), for the overview's
    # activity strip. UTC dates, matching meta.ts.
    from datetime import datetime, timedelta, timezone

    today = datetime.now(timezone.utc).date()
    days = [0] * 14
    for turn in turns:
        try:
            stamp = datetime.fromisoformat(turn.ts.replace("Z", "+00:00")).date()
        except (ValueError, TypeError):
            continue
        offset = (today - stamp).days
        if 0 <= offset < 14:
            days[13 - offset] += 1

    return {
        "key": project.name,
        "days": days,
        "turn_count": len(turns),
        "counts": counts,
        "running": running,
        "running_s": running_s,
        "stale": stale,
        "last_ts": turns[-1].ts if turns else None,  # newest turn's creation; kept for compatibility
        "last_activity_ts": max(activity) if activity else None,
        "input_tokens": tokens_in,
        "cached_input_tokens": sum(cached) if cached else None,
        "output_tokens": tokens_out,
        "problems": problems,
        # The overview shows what a live project is doing: the most
        # recently ACTIVE turn's kind/status plus its live event or
        # response head. Head reads are stat-cached, so this is one cached
        # peek per project per poll.
        "last_turn": (
            annotate(busiest, project, previews=True) if busiest is not None else None
        ),
    }


def read_text_capped(path: Path) -> dict | None:
    """{"text", "truncated"} or None if the file is absent/unreadable.

    Reads at most TEXT_CAP+1 bytes -- a runaway multi-GB response.md must
    cost one page, not one allocation of the whole file (review 44 #1).
    """
    try:
        with path.open("rb") as handle:
            data = handle.read(TEXT_CAP + 1)
    except OSError:
        return None
    truncated = len(data) > TEXT_CAP
    text = data[:TEXT_CAP].decode("utf-8", errors="replace")
    return {"text": text, "truncated": truncated}


def turn_detail(project: Path, turn: meta.Turn) -> dict:
    turn_dir = meta.resolve_turn_dir(project, turn)
    detail = annotate(turn, project)
    detail["prompt"] = read_text_capped(turn_dir / "prompt.md")
    detail["response"] = read_text_capped(turn_dir / "response.md")
    detail["diff"] = read_text_capped(turn_dir / "diff.patch")
    # Names and sizes only, for the turn record pane; nothing is read.
    files = []
    try:
        for child in sorted(turn_dir.iterdir()):
            if child.is_file():
                files.append({"name": child.name, "bytes": child.stat().st_size})
    except OSError:
        pass
    detail["files"] = files[:40]
    return detail


def events_since(project: Path, turn: meta.Turn, offset: int) -> dict:
    """Humanized raw.jsonl lines from byte `offset`, adapter-formatted.

    Same incremental contract as `xo tail`'s pump: complete lines only; the
    next offset points at the byte after the last newline consumed, so a
    line caught mid-write is re-read whole on the next poll.
    """
    raw = meta.resolve_turn_dir(project, turn) / "raw.jsonl"
    adapter = REGISTRY.get(turn.agent)
    lines: list[str] = []
    truncated = False
    try:
        size = raw.stat().st_size
    except OSError:
        return {"offset": offset, "lines": lines, "status": turn.status}
    if offset > size:
        offset = 0  # the file was replaced; start over rather than hang
    if size - offset > EVENTS_CAP:
        offset = size - EVENTS_CAP
        truncated = True
    with raw.open("rb") as handle:
        handle.seek(offset)
        data = handle.read(size - offset)
    consumed = data.rfind(b"\n")
    if consumed < 0:
        return {"offset": offset, "lines": lines, "status": turn.status}
    for line in data[: consumed + 1].splitlines():
        text = line.decode("utf-8", errors="replace").strip()
        if not text:
            continue
        try:
            event = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        out = _render(adapter, event)
        if out:
            lines.append(out)
    return {
        "offset": offset + consumed + 1,
        "lines": lines,
        "truncated": truncated,
        "status": turn.status,
    }


# Where the app window last said it was: [x, y, w, h] from the page's
# X-XO-Window header, or None. Memory only -- this server never writes
# into ~/.xo; the launcher reads it off /api/me and persists it.
LAST_WINDOW: list[int] | None = None


def parse_window(header: str | None) -> list[int] | None:
    """`"x,y,w,h"` -> [x, y, w, h], or None for anything else."""
    if not header:
        return None
    try:
        rect = [int(part) for part in header.split(",")]
    except ValueError:
        return None
    if len(rect) != 4 or rect[2] <= 0 or rect[3] <= 0:
        return None
    return rect


# The last exception a request raised, kept in memory only, so the `fix`
# link beside the page's `error: ...` header tick can hand it -- the
# traceback the page never saw -- to a fix session. One slot: the page
# shows one error at a time, and the newest is the one on screen.
LAST_ERROR: dict | None = None


def _remember_error(path: str, exc: BaseException) -> None:
    global LAST_ERROR
    import time
    import traceback

    LAST_ERROR = {
        "ts": _iso_utc(time.time()),
        "path": path,
        "type": type(exc).__name__,
        "message": str(exc),
        "traceback": "".join(traceback.format_exception(exc)),
    }


def _explorer(folder: Path) -> None:
    subprocess.Popen(["explorer.exe", str(folder)])


REVEAL = _explorer  # tests swap this out


class Handler(BaseHTTPRequestHandler):
    # Carries the build on every response, so the age of a server is
    # readable from a bare `curl -I` as well as from /api/me.
    server_version = f"xo-viewer/0.1 build {CODE_BUILD}"

    def log_message(self, fmt, *args):  # quiet by default; errors still raise
        pass

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload, code: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _error(self, code: int, message: str) -> None:
        self._json({"error": message}, code)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        try:
            self._route()
        except BrokenPipeError:
            pass
        except Exception as exc:  # the page must see failures, not a hang
            _remember_error(self.path, exc)
            try:
                self._error(500, f"{type(exc).__name__}: {exc}")
            except Exception:
                pass

    def _host_ok(self) -> bool:
        # DNS rebinding: a page on evil.example can resolve its own name to
        # 127.0.0.1 and read same-origin from this port. Only our own names pass.
        host = (self.headers.get("Host") or "").strip().lower()
        port = self.server.server_address[1]
        return host in {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _route(self) -> None:
        global LAST_WINDOW
        if not self._host_ok():
            self._error(403, "host refused")
            return
        reported = parse_window(self.headers.get("X-XO-Window"))
        if reported is not None:
            LAST_WINDOW = reported
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]

        if crew.get(self, url, parts):
            return

        if not parts:
            try:
                body = INDEX_HTML.read_bytes()
            except OSError:
                self._error(500, "index.html is missing next to server.py")
                return
            # The per-server fix token rides in the served page and nowhere
            # else (fix.py). Substituted per request; the file is read per
            # request already.
            body = body.replace(
                fix.TOKEN_PLACEHOLDER.encode("ascii"), fix.TOKEN.encode("ascii"), 1
            )
            body = body.replace(crew.TOKEN_PLACEHOLDER.encode("ascii"), crew.TOKEN.encode("ascii"), 1)
            self._send(200, body, "text/html; charset=utf-8")
            return

        if len(parts) == 2 and parts[0] == "logos" and re.fullmatch(r"[a-z]+\.svg", parts[1]):
            # Vendor marks for the ledger's avatars (stand-ins; the crew's
            # chat page uses the same files).
            logo = REPO / "viewer" / "logos" / parts[1]
            if logo.is_file():
                self._send(200, logo.read_bytes(), "image/svg+xml")
            else:
                self._error(404, "logo not found")
            return

        if parts[0] != "api":
            self._error(404, "not found")
            return

        if parts[1:] == ["fix"]:
            self._error(405, "POST only")
            return

        if parts[1:] == ["me"]:
            # Who is serving this port, and which code they are running --
            # lets a launcher decide whether the answering server is its own
            # child (re-review 48 #1: readiness alone cannot distinguish the
            # bind-race winner from the loser) and whether it has fallen
            # behind the sources on disk (a server with no `code_build` at
            # all predates that check, and counts as older). The marker
            # rides here too (review 49 #2): the launcher must be able to
            # tell, from THIS one response, that the pid it is about to
            # taskkill was named by a viewer and not by whoever took the
            # port between the page fetch and this one.
            self._json(
                {
                    "server": viewer_launch.MARKER,
                    "pid": os.getpid(),
                    "code_build": CODE_BUILD,
                    "window": LAST_WINDOW,
                }
            )
            return

        if parts[1:] == ["projects"]:
            root = projects_root()
            projects = []
            if root.is_dir():
                for child in sorted(root.iterdir()):
                    if child.is_dir():
                        projects.append(project_summary(child))
            self._json({"projects": projects})
            return

        # /api/projects/<key>/...
        if len(parts) >= 3 and parts[1] == "projects":
            project = resolve_project(parts[2])
            if project is None:
                self._error(404, f"no project {parts[2]!r}")
                return
            rest = parts[3:]

            if rest == ["turns"]:
                previews = parse_qs(url.query).get("previews", ["0"])[0] == "1"
                turns, problems = load_turns_tolerant(project)
                self._json(
                    {
                        "key": project.name,
                        "turns": [annotate(t, project, previews) for t in turns],
                        "problems": problems,
                    }
                )
                return

            if len(rest) >= 2 and rest[0] == "turns" and rest[1].isdigit():
                turn_id = int(rest[1])
                turn = load_turn(project, turn_id)
                if turn is None:
                    self._error(404, f"no turn {turn_id}")
                    return
                if rest[2:] == []:
                    self._json(turn_detail(project, turn))
                    return
                if rest[2:] == ["events"]:
                    query = parse_qs(url.query)
                    try:
                        offset = max(0, int(query.get("offset", ["0"])[0]))
                    except ValueError:
                        offset = 0
                    self._json(events_since(project, turn, offset))
                    return

        self._error(404, "not found")

    # ---- the one action: POST /api/fix -------------------------------------

    def do_POST(self) -> None:  # noqa: N802 (http.server API)
        try:
            if not self._host_ok():
                crew._refuse(self, 403, "host refused")
                return
            if crew.post(self, urlparse(self.path)):
                return
            if urlparse(self.path).path == "/api/reveal":
                self._reveal()
                return
            self._fix()
        except BrokenPipeError:
            pass
        except Exception as exc:
            try:
                self._error(500, f"{type(exc).__name__}: {exc}")
            except Exception:
                pass

    def _reveal(self) -> None:
        """Open one turn's folder in Explorer. Like /api/fix, identifiers in
        and nothing else: the page names a project and a turn, the server
        resolves the folder itself (a path from the page is never opened),
        and the same Origin + per-server token gate applies."""
        import hmac

        origin = self.headers.get("Origin")
        if not origin or origin.rstrip("/") not in self._own_origins():
            crew._refuse(self, 403, "origin refused")
            return
        token = self.headers.get(fix.TOKEN_HEADER) or ""
        if not hmac.compare_digest(token.encode("utf-8"), fix.TOKEN.encode("utf-8")):
            crew._refuse(self, 403, "token refused")
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if ctype != "application/json" or not 0 < length <= fix.BODY_CAP:
            crew._refuse(self, 400, "expected a small JSON body")
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "malformed JSON")
            return
        if (not isinstance(body, dict) or set(body) != {"project", "turn"}
                or not isinstance(body["project"], str)
                or isinstance(body["turn"], bool) or not isinstance(body["turn"], int)):
            self._error(400, "body must be {project, turn}")
            return
        project = resolve_project(body["project"])
        if project is None:
            self._error(404, f"no project {body['project']!r}")
            return
        turn = load_turn(project, body["turn"])
        if turn is None:
            self._error(404, f"no turn {body['turn']}")
            return
        folder = meta.resolve_turn_dir(project, turn)
        if not folder.is_dir():
            self._error(404, "the turn folder is gone")
            return
        REVEAL(folder)
        self._json({"opened": str(folder)})

    def _own_origins(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}

    def _fix(self) -> None:
        """Identifiers in, a console window out. Every refusal is decided
        before the body is read: Origin and token first (403), then the
        body's shape (400), then what it names (404), then the rate limit
        (429). See fix.py for why each check exists."""
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        if parts != ["api", "fix"]:
            self._error(404, "not found")
            return
        origin = self.headers.get("Origin")
        if not origin or origin.rstrip("/") not in self._own_origins():
            self._error(403, "origin refused")
            return
        import hmac

        token = self.headers.get(fix.TOKEN_HEADER) or ""
        if not hmac.compare_digest(token.encode("utf-8"), fix.TOKEN.encode("utf-8")):
            self._error(403, "token refused")
            return
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            length = -1
        if ctype != "application/json" or not 0 < length <= fix.BODY_CAP:
            self._error(400, "expected a small JSON body")
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._error(400, "malformed JSON")
            return
        if not isinstance(body, dict):
            self._error(400, "body must be an object")
            return
        if set(body) == {"server_error"} and body["server_error"] is True:
            # The header tick's error: the server's own last exception.
            if LAST_ERROR is None:
                self._error(404, "the server has recorded no error")
                return
            err = LAST_ERROR
            text = (
                f"{err['type']}: {err['message']}\n"
                f"(while serving {err['path']} at {err['ts']})\n\n{err['traceback']}"
            )
            self._launch(
                "viewer", "server",
                fix.compose(
                    clone=REPO, project=None, side=fix.SIDE_SERVER, error=text,
                    state_root=paths.xo_home(),
                ),
            )
            return
        if "project" not in body:
            self._error(400, "body must name a project and one of turn / problem")
            return
        which = [k for k in ("turn", "problem") if k in body]
        if len(which) != 1 or set(body) != {"project", which[0]}:
            self._error(400, "body must name a project and exactly one of turn / problem")
            return
        ident = body[which[0]]
        if isinstance(ident, bool) or not isinstance(ident, int) or ident < 0:
            self._error(400, f"{which[0]} must be a non-negative integer")
            return
        if not isinstance(body["project"], str):
            self._error(400, "project must be a string")
            return

        project = resolve_project(body["project"])
        if project is None:
            self._error(404, f"no project {body['project']!r}")
            return

        if which[0] == "turn":
            turn = load_turn(project, ident)
            if turn is None:
                self._error(404, f"no turn {ident}")
                return
            turn_dir = meta.resolve_turn_dir(project, turn)
            stale = turn.status == "pending" and annotate(turn).get("stale")
            if turn.error:
                side, error = fix.SIDE_TURN, turn.error
            elif stale:
                side = fix.SIDE_STALE
                error = (
                    f"pending, but its waiter (pid {turn.waiter_pid}) is dead; "
                    f"agent pid {turn.agent_pid}"
                )
            else:
                self._error(400, f"turn {ident} shows no error")
                return
            item = str(ident)
            prompt = fix.compose(
                clone=REPO, project=project, side=side, error=error,
                turn=turn, turn_dir=turn_dir,
            )
        else:
            problems = load_turns_tolerant(project)[1]
            if ident >= len(problems):
                self._error(404, f"no problem {ident}")
                return
            text = problems[ident]
            name, _, _ = text.partition(": ")
            item = f"p{ident}"
            prompt = fix.compose(
                clone=REPO, project=project, side=fix.SIDE_PROBLEM,
                error=text, problem_dir=name,
            )

        self._launch(project.name, item, prompt)

    def _launch(self, key: str, item: str, prompt: str) -> None:
        """Rate-limit, write the prompt file, open the window, answer."""
        if not fix.LIMITER.allow((key, item)):
            self._error(429, "a fix session was launched for this a moment ago")
            return
        path = fix.prompt_path(key, item)
        fix.write_prompt(path, prompt)
        try:
            pid = fix.launch(REPO, path)
        except OSError as exc:
            self._error(500, f"could not launch claude: {exc}")
            return
        print(f"fix: launched pid {pid} for {key}/{item}", file=sys.stderr)
        self._json({"launched": pid, "prompt_file": str(path)})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8700)
    args = parser.parse_args(argv)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"xo viewer: http://127.0.0.1:{args.port}/  (reading {paths.xo_home()})")
    print("Ctrl-C to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
