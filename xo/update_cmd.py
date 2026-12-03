"""xo update: keep this xo clone current with GitHub.

`xo update --check [--daily]` fetches origin and reports whether new
commits are waiting, and whether pulling them is safe right now. `--daily`
does the network part at most once per local calendar day and otherwise
repeats what the last check found; the skill runs it on its first action in
a session, so "first use each day" costs one fetch.

`xo update` applies: only on the default branch, only with nothing to stash
(no uncommitted changes to tracked files) and no local commits that origin
lacks, and only as a fast-forward. It never stashes, resets or merges --
anything local is the operator's to sort out. After the pull it reinstalls
the skills for every orchestrator and runs `xo doctor`, both as fresh
processes so they run the code just pulled.

The last line of every report is `status: <word>`, for the skill to read:
current, available, blocked, checked-today, offline, skipped, error,
updated.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

from . import paths

REPO = Path(__file__).resolve().parent.parent
STAMP_NAME = "update-check.json"
FETCH_TIMEOUT = 25
GIT_TIMEOUT = 15
MAX_LISTED = 15


class UpdateError(Exception):
    pass


def _git(*args: str, timeout: int = GIT_TIMEOUT) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except FileNotFoundError as exc:
        raise UpdateError("git is not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpdateError(f"git {args[0]} timed out after {timeout}s") from exc
    if proc.returncode:
        raise UpdateError((proc.stderr or proc.stdout).strip() or f"git {args[0]} failed")
    return proc.stdout.strip()


def _stamp_path() -> Path:
    return paths.xo_home() / STAMP_NAME


def _read_stamp() -> dict:
    try:
        data = json.loads(_stamp_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_stamp(data: dict) -> None:
    path = _stamp_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass  # a missing stamp only means the next check fetches again


def _today() -> str:
    return dt.date.today().isoformat()


def inspect(fetch: bool = True) -> dict:
    """Where this clone stands against origin's default branch."""
    if not (REPO / ".git").exists():
        raise UpdateError(f"{REPO} is not a git clone; update it the way it was installed")
    _git("remote", "get-url", "origin")
    if fetch:
        _git("fetch", "--quiet", "origin", timeout=FETCH_TIMEOUT)
    try:
        default = _git("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    except UpdateError:
        default = "origin/main"
    short = default.split("/", 1)[1] if "/" in default else default
    branch = _git("rev-parse", "--abbrev-ref", "HEAD")
    head = _git("rev-parse", "--short", "HEAD")
    remote = _git("rev-parse", "--short", default)
    behind = int(_git("rev-list", "--count", f"HEAD..{default}") or 0)
    ahead = int(_git("rev-list", "--count", f"{default}..HEAD") or 0)
    dirty = [line for line in _git("status", "--porcelain", "--untracked-files=no").splitlines() if line.strip()]
    incoming = _git("log", f"--max-count={MAX_LISTED}", "--format=%h %s", f"HEAD..{default}").splitlines() if behind else []
    blocked = []
    if branch != short:
        blocked.append(f"on branch {branch}, not {short}")
    if dirty:
        blocked.append(f"{len(dirty)} uncommitted change(s) would need stashing: "
                       + ", ".join(line[3:] for line in dirty[:5]) + (" ..." if len(dirty) > 5 else ""))
    if ahead:
        blocked.append(f"{ahead} local commit(s) not on {default}")
    return {"default": default, "branch": branch, "head": head, "remote": remote,
            "behind": behind, "ahead": ahead, "dirty": dirty, "incoming": incoming, "blocked": blocked}


def _report(st: dict) -> str:
    where = f"{st['branch']} @ {st['head']}"
    if not st["behind"]:
        print(f"xo update: up to date ({where})")
        if st["blocked"] and st["branch"] != st["default"].split("/", 1)[-1]:
            print(f"  note: {st['blocked'][0]}")
        return "current"
    print(f"xo update: {st['behind']} new commit(s) on {st['default']} (this clone: {where}; origin: {st['remote']})")
    for line in st["incoming"]:
        print(f"  {line}")
    if st["behind"] > len(st["incoming"]):
        print(f"  ... and {st['behind'] - len(st['incoming'])} more")
    if st["blocked"]:
        for reason in st["blocked"]:
            print(f"  blocked: {reason}")
        print("  Nothing was changed. Sort out the local state first; `xo update` never stashes or resets.")
        return "blocked"
    print("  ready: nothing to stash and no unpushed commits; `xo update` pulls them (fast-forward only).")
    return "available"


def _dispatched() -> bool:
    return bool(os.environ.get("XO_DISPATCHED_TURN"))


def check(daily: bool) -> int:
    if _dispatched():
        print("xo update: skipped inside a dispatched turn\nstatus: skipped")
        return 0
    stamp = _read_stamp()
    if daily and stamp.get("date") == _today():
        print(f"xo update: already checked today at {stamp.get('at', '?')[11:16]} "
              f"({stamp.get('summary', stamp.get('status', ''))}); the operator was already asked")
        print("status: checked-today")
        return 0
    try:
        st = inspect(fetch=True)
    except UpdateError as exc:
        print(f"xo update: could not check for updates: {exc}")
        # Record the attempt so an offline machine is not re-fetched on every
        # command; tomorrow tries again.
        _write_stamp({"date": _today(), "at": dt.datetime.now().isoformat(timespec="seconds"),
                      "status": "offline", "summary": f"check failed: {exc}"})
        print("status: offline")
        return 0
    status = _report(st)
    summary = {"current": "up to date", "available": f"{st['behind']} new commit(s), ready to pull",
               "blocked": f"{st['behind']} new commit(s), blocked: " + "; ".join(st["blocked"])}[status]
    _write_stamp({"date": _today(), "at": dt.datetime.now().isoformat(timespec="seconds"),
                  "status": status, "summary": summary, "head": st["head"], "remote": st["remote"],
                  "behind": st["behind"]})
    print(f"status: {status}")
    return 0


def _run_xo(*args: str) -> int:
    """A fresh `python -m xo ...`, so it runs the code just pulled."""
    return subprocess.run([sys.executable, "-m", "xo", *args], cwd=os.getcwd()).returncode


def apply() -> int:
    if _dispatched():
        print("xo update: refused inside a dispatched turn\nstatus: skipped")
        return 2
    try:
        st = inspect(fetch=True)
    except UpdateError as exc:
        print(f"xo update: {exc}\nstatus: error")
        return 1
    if not st["behind"]:
        print(f"xo update: already up to date ({st['branch']} @ {st['head']})\nstatus: current")
        return 0
    if st["blocked"]:
        _report(st)
        print("status: blocked")
        return 1
    before = st["head"]
    try:
        _git("merge", "--ff-only", "--quiet", st["default"], timeout=60)
        after = _git("rev-parse", "--short", "HEAD")
    except UpdateError as exc:
        print(f"xo update: the fast-forward failed, nothing was changed: {exc}\nstatus: error")
        return 1
    print(f"xo update: pulled {st['behind']} commit(s): {before} -> {after}")
    print("\n== reinstalling skills (every orchestrator) ==")
    skills = _run_xo("install-skills", "--target", "all")
    print("\n== xo doctor ==")
    doctor = _run_xo("doctor")
    _write_stamp({"date": _today(), "at": dt.datetime.now().isoformat(timespec="seconds"),
                  "status": "updated", "summary": f"updated {before} -> {after}", "head": after,
                  "remote": st["remote"], "behind": 0})
    if skills or doctor:
        print(f"\nxo update: pulled, but install-skills exited {skills} and doctor exited {doctor}; see above")
    print("Skills load when a session starts: start a new session to pick up the updated skill.")
    print("status: updated")
    return 1 if (skills or doctor) else 0


def run(args) -> int:
    if getattr(args, "check", False) or getattr(args, "daily", False):
        return check(daily=getattr(args, "daily", False))
    return apply()
