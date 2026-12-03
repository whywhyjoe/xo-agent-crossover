"""Process identity, liveness, and the orphan sweep for pending turns.

A pending row carries the pid of the waiter that owns the dispatch and the
pid of the agent it launched. When the waiter dies without finalizing --
killed from Task Manager, machine rebooted -- the row would stay `pending`
forever and the agent could keep burning quota with nothing watching.
`sweep` is the cure, run by `xo status` and by `xo wait`'s poll loop.

Windows facts that shape everything here:

- `os.kill(pid, 0)` is NOT a liveness probe: on Windows it opens the process
  and TERMINATES it. Liveness comes from OpenProcess/GetProcessTimes and
  tasklist instead.
- Pids are recycled, so a pid is never an identity. Each recorded pid comes
  with the process creation time (`waiter_start` / `agent_start`, FILETIME
  ticks), captured while the process was provably ours -- the waiter reads
  its own, and reads its un-reaped child's. A live pid whose creation time
  does not match the record is some other process: never our waiter, never
  killable as our agent. Kills are handle-bound (`kill_identified`): the
  handle held across the verify-then-kill pins the pid against recycling.
  A record without a stored creation time is NEVER killed -- image names
  are too generic to authorize termination -- only reported. This is the
  one declared exception to automatic convergence: an identity-less
  survivor requires the operator's hand, and every note about one says so.
  For waiter liveness (a read-only judgment) such records fall back to a
  python-image check.
- A probe that cannot answer (tasklist hung or failing) proves nothing.
  "Cannot prove dead" is treated as alive: a stray pending row is a smaller
  harm than orphaning a live dispatch or killing a stranger.

Transitions are serialized against the waiter's finalize: both run inside
`BEGIN IMMEDIATE` on the project ledger and re-read meta.json under that
lock, so a finalized meta always wins over an orphan marking.
"""

from __future__ import annotations

import csv
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import db, meta, paths, spawn

# A freshly backgrounded turn can be seen by `status` before the waiter has
# written its pid. Younger than this with no waiter_pid means "give it a
# moment"; older means the waiter died before recording itself.
STARTUP_GRACE_SECONDS = 30

_PROBE_TIMEOUT = 30
_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


class ProbeFailed(Exception):
    """The OS did not answer; neither life nor death was proven."""


_kernel32 = None


def _k32():
    """kernel32 with the Win32 ABI declared explicitly, configured once.

    Declaring restype/argtypes matters beyond hygiene: OpenProcess returns a
    HANDLE, and ctypes' default c_int return type truncates handles on
    64-bit. use_last_error captures GetLastError at the ctypes boundary;
    reading it any other way races ctypes' own intervening calls.
    """
    global _kernel32
    if _kernel32 is None:
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k.GetProcessTimes.restype = wintypes.BOOL
        k.GetProcessTimes.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        )
        k.GetExitCodeProcess.restype = wintypes.BOOL
        k.GetExitCodeProcess.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        )
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = (wintypes.HANDLE,)
        _kernel32 = k
    return _kernel32


def _open_process(pid: int):
    """A query-only handle to a live process, or None if no such pid.

    Raises ProbeFailed for any failure that does not prove absence -- an
    access-denied pid may well exist.
    """
    import ctypes

    kernel32 = _k32()
    handle = kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
    )
    if handle:
        return handle
    ERROR_INVALID_PARAMETER = 87  # no such process
    err = ctypes.get_last_error()
    if err == ERROR_INVALID_PARAMETER:
        return None
    raise ProbeFailed(f"OpenProcess({pid}) failed with error {err}")


def _creation_of(handle, pid: int) -> int | None:
    """Creation ticks for an open handle; None if the process has exited.

    Every failed Win32 call raises ProbeFailed -- a call that failed proved
    nothing, and treating it as an answer is how a wrong process dies.
    """
    import ctypes
    from ctypes import wintypes

    kernel32 = _k32()
    create = wintypes.FILETIME()
    exit_ = wintypes.FILETIME()
    kernel = wintypes.FILETIME()
    user = wintypes.FILETIME()
    if not kernel32.GetProcessTimes(
        handle,
        ctypes.byref(create),
        ctypes.byref(exit_),
        ctypes.byref(kernel),
        ctypes.byref(user),
    ):
        raise ProbeFailed(f"GetProcessTimes({pid}) failed")
    exit_code = wintypes.DWORD()
    if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
        raise ProbeFailed(f"GetExitCodeProcess({pid}) failed")
    if exit_code.value != _STILL_ACTIVE:
        return None  # handle to an already-exited process
    return (create.dwHighDateTime << 32) | create.dwLowDateTime


def creation_time(pid: int) -> int | None:
    """FILETIME creation ticks of a live process, or None if no such pid.

    The (pid, creation time) pair is the process identity Windows itself
    uses: a recycled pid gets a new creation time.
    """
    if not pid or pid < 0:
        return None
    handle = _open_process(pid)
    if handle is None:
        return None
    try:
        return _creation_of(handle, pid)
    finally:
        _k32().CloseHandle(handle)


def kill_identified(pid: int, expected_start: int) -> str:
    """Kill a process tree only while holding proof of its identity.

    The identity check and the kill are bound together by the open handle:
    Windows does not recycle a pid while any handle to the process object is
    open, so the process `taskkill` resolves is the process whose creation
    time was just verified. Returns:

    - "killed":      identity verified, taskkill confirmed.
    - "kill-failed": identity verified but the kill did not confirm -- the
                     agent may survive, and the caller must say so.
    - "no-match":    dead, exited, or a different process; nothing killed.

    ProbeFailed propagates -- the caller decides what an unanswerable probe
    means.
    """
    if not pid or pid < 0:
        return "no-match"
    handle = _open_process(pid)
    if handle is None:
        return "no-match"
    try:
        start = _creation_of(handle, pid)
        if start is None or start != expected_start:
            return "no-match"
        return "killed" if spawn.kill_tree(pid) else "kill-failed"
    finally:
        _k32().CloseHandle(handle)


def image_of(pid: int) -> str | None:
    """The image name of a live process, or None if no such pid.

    `tasklist /FO CSV` keeps the data rows locale-independent; the localized
    "no tasks found" message never starts with a quote, so it parses as no
    rows rather than as a false positive. A tasklist that hangs or errors
    raises ProbeFailed -- absence of an answer is not absence of a process.
    """
    if not pid or pid < 0:
        return None
    try:
        out = subprocess.run(
            [spawn.system_exe("tasklist"), "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
            capture_output=True,
            text=True,
            # tasklist writes the Windows code page, not UTF-8, so the
            # locale decoding stays; `replace` keeps an unmapped byte from
            # killing the reader thread and leaving stdout None.
            errors="replace",
            timeout=_PROBE_TIMEOUT,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ProbeFailed(f"tasklist for pid {pid}: {exc}") from exc
    if out.returncode != 0:
        raise ProbeFailed(f"tasklist for pid {pid} exited {out.returncode}")
    for line in out.stdout.splitlines():
        if not line.startswith('"'):
            continue
        row = next(csv.reader([line]), None)
        if row and len(row) >= 2 and row[1] == str(pid):
            return row[0]
    return None


def _same_process(pid: int, recorded_start: int | None) -> bool | None:
    """Is the live process at `pid` the one the record meant?

    True: alive and identity matches (or no identity is stored -- caller
    applies its weaker fallback). False: dead, or alive but a different
    process. None is never returned; a failed probe raises ProbeFailed.
    """
    now_start = creation_time(pid)
    if now_start is None:
        return False
    if recorded_start is None:
        return True  # old record: existence is all we can check here
    return now_start == recorded_start


def _age_seconds(ts: str) -> float | None:
    try:
        stamp = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return (datetime.now(timezone.utc) - stamp).total_seconds()
    except (ValueError, TypeError):
        return None


def waiter_is_alive(turn: meta.Turn) -> bool:
    """Whether the process responsible for finalizing this turn still runs.

    No recorded pid inside the startup grace window counts as alive -- the
    waiter may simply not have written it yet. Outside that window (or with
    an unparseable or future timestamp) it counts as dead: nothing owns the
    turn. A recorded pid must be the recorded process (creation-time match);
    for old records with no stored identity it must at least still be a
    python process. A probe that cannot answer counts as alive.
    """
    if turn.waiter_pid is None:
        age = _age_seconds(turn.ts)
        return age is not None and 0 <= age < STARTUP_GRACE_SECONDS
    try:
        if not _same_process(turn.waiter_pid, turn.waiter_start):
            return False
        if turn.waiter_start is not None:
            return True
        image = image_of(turn.waiter_pid)
        return image is not None and "python" in image.lower()
    except ProbeFailed:
        return True  # cannot prove dead; do not orphan a live dispatch


def _kill_agent_if_ours(turn: meta.Turn) -> None:
    """Kill the recorded agent tree, but only on a positive, bound identity.

    Kills happen ONLY via `kill_identified`, which verifies the creation
    time while holding a handle so the pid cannot be recycled underneath
    the kill. A record with no stored identity is never killed -- an image
    name like cmd.exe or node.exe is far too generic to authorize
    terminating a process tree -- it is reported instead, so the operator
    can deal with a possibly-live legacy agent by hand. Any doubt leaves
    the process alone.
    """
    if turn.agent_pid is None:
        return
    if turn.agent_start is None:
        try:
            image = image_of(turn.agent_pid)
        except ProbeFailed:
            image = "unknown"
        if image is not None:
            print(
                f"xo: turn {turn.id}: agent pid {turn.agent_pid} ({image}) has "
                "no recorded identity and was NOT killed; check it by hand",
                file=sys.stderr,
            )
        return
    try:
        outcome = kill_identified(turn.agent_pid, turn.agent_start)
    except ProbeFailed:
        return
    if outcome == "kill-failed":
        # A positively identified agent that would not die must be reported,
        # not silently left behind an `orphaned` marking.
        print(
            f"xo: turn {turn.id}: agent pid {turn.agent_pid} was identified "
            "but could not be killed; it may still be running -- check it by hand",
            file=sys.stderr,
        )


def _checked_turn_dir(project: Path, turn: meta.Turn) -> Path | None:
    """The row's turn_dir, only if it is contained and self-consistent.

    The ledger is a rebuildable index and can be stale or corrupt; a row's
    path is not to be trusted until it resolves inside `turns/` and the
    meta.json there agrees it is this turn. The same rule `show` applies.
    """
    turn_dir = meta.resolve_turn_dir(project, turn)
    if paths.turns_root(project).resolve() not in turn_dir.parents:
        return None
    return turn_dir


def _reconcile_model(turn: meta.Turn, turn_dir: Path, result) -> None:
    """`waiter.reconcile_model` for a turn the SWEEP is transitioning: the
    same rule, with the adapter resolved through the registry because the
    sweep works from a record. Imported at call time (waiter imports this
    module). An unknown agent contributes nothing, and nothing about a
    transition may hinge on this."""
    from . import waiter
    from .adapters import REGISTRY

    adapter = REGISTRY.get(turn.agent)
    if adapter is None:
        return
    try:
        waiter.reconcile_model(turn, adapter, turn_dir, result)
    except Exception:
        pass


def _recover_completed(conn, turn_dir: Path, on_disk: meta.Turn) -> bool:
    """Finalize an orphaned turn whose on-disk output proves a clean run.

    The adapter's parse of raw.jsonl is the completion record (for codex, a
    `turn.completed` event); together with a present response.md it means
    the run finished even though nothing lived to finalize it. Recorded
    under the lock with a re-read, same as every transition. The vendor
    exit code is unknowable here and stays None.
    """
    from .adapters import REGISTRY

    adapter = REGISTRY.get(on_disk.agent)
    if adapter is None:
        return False
    try:
        result = adapter.parse_result(turn_dir)
    except BaseException:
        return False
    if result.error is not None or not (turn_dir / "response.md").is_file():
        return False
    with db.transaction(conn):
        try:
            current = meta.read(turn_dir)
        except (OSError, ValueError):
            return False
        if current.id != on_disk.id or current.status != "orphaned":
            return False
        current.status = "done"
        # The orphan note described a turn with no outcome; this one has one.
        current.error = None
        current.session_id = result.session_id
        current.input_tokens = result.input_tokens
        current.cached_input_tokens = result.cached_input_tokens
        current.output_tokens = result.output_tokens
        _reconcile_model(current, turn_dir, result)
        meta.write(turn_dir, current)
        db.write_row(conn, current)
    on_disk.status = current.status
    print(
        f"xo: turn {current.id}: orphaned but its run completed; "
        "result recovered as done",
        file=sys.stderr,
    )
    return True


def sweep(
    conn, project: Path, only_id: int | None = None
) -> list[tuple[meta.Turn, str]]:
    """Reconcile pending rows whose waiter is dead. Returns (turn, action).

    `only_id` restricts the sweep to one turn: `xo wait` cares about a
    single dispatch and must not spend its deadline probing every stale
    turn in the project (each probe and kill is individually bounded, but
    they add up). `xo status` sweeps everything.

    meta.json is the truth, so a dead waiter's turn is judged by what it
    managed to write:

    - meta already finalized (waiter died between writing meta and updating
      the row): copy meta into the row. Action "recovered".
    - meta still pending: the dispatch is dead mid-flight. Kill the agent
      tree on a positive, handle-bound identity only, then mark the turn
      `orphaned` -- meta first, then the row.
    - meta unreadable, missing, or disagreeing with the row: report and skip.
      The authoritative record is not replaced by guesswork; a transient
      lock clears by the next sweep and real corruption is reindex's to
      refuse loudly.

    Locking is deliberately narrow. Process probes and kills can each take
    tens of seconds, and other waiters finalizing healthy turns only wait
    out SQLite's busy timeout -- so all subprocess work happens OUTSIDE the
    transaction (safe: a kill is only issued on a positive identity of a
    dispatch whose owner is positively dead, and nothing else will finalize
    it). Only the read-decide-write of meta and the row runs under BEGIN
    IMMEDIATE, re-reading meta under the lock so a concurrent finalize
    always wins.
    """
    project = Path(project)
    actions: list[tuple[meta.Turn, str]] = []

    # Reconcile pass: an `orphaned` row whose meta.json disagrees is the
    # remainder of a dispatch hard-killed between its durable meta write
    # and its row write -- meta is the truth, so the row is brought back to
    # it, which re-enters the turn into the pending pass below (where a
    # dead owner is orphaned properly, agent kill included).
    if only_id is not None:
        one = db.get(conn, only_id)
        stale = [one] if one is not None and one.status == "orphaned" else []
    else:
        stale = db.by_status(conn, "orphaned")
    for row in stale:
        turn_dir = _checked_turn_dir(project, row)
        if turn_dir is None:
            continue
        try:
            on_disk = meta.read(turn_dir)
        except (OSError, ValueError):
            continue
        if on_disk.id != row.id:
            continue
        if on_disk.status != row.status:
            with db.transaction(conn):
                db.write_row(conn, on_disk)
            actions.append((on_disk, "recovered"))
            continue

        # Retry pass FIRST: an orphaned turn whose recorded agent still
        # matches a live process is a survivor of a failed kill -- keep
        # going after it. Idempotent and cheap for the common case (the pid
        # is dead: one ctypes probe, no kill). The ordering is load-bearing:
        # completion recovery marks the row `done`, and done rows leave the
        # sweep's view -- so a live identified survivor must be dealt with
        # (or the turn kept `orphaned` for the next sweep) BEFORE its result
        # is recovered, or a completed-but-hung agent would hide forever
        # behind its own success.
        if on_disk.agent_pid is not None and on_disk.agent_start is not None:
            try:
                outcome = kill_identified(on_disk.agent_pid, on_disk.agent_start)
            except ProbeFailed:
                continue
            if outcome == "killed":
                print(
                    f"xo: turn {on_disk.id}: killed the surviving agent "
                    f"(pid {on_disk.agent_pid})",
                    file=sys.stderr,
                )
            elif outcome == "kill-failed":
                print(
                    f"xo: turn {on_disk.id}: agent pid {on_disk.agent_pid} "
                    "still could not be killed; check it by hand",
                    file=sys.stderr,
                )
                continue  # stay orphaned and sweep-visible; recover later

        # Completion recovery: an orphaned turn whose raw.jsonl carries a
        # clean completion and whose response.md exists finished its run --
        # whoever died and whenever. The completion record on disk is the
        # evidence; a false `orphaned` over a real result is the one
        # mislabel with no other route back. (For an identity-less record
        # this can mark `done` while a possibly-live process lingers --
        # accepted: killing without identity is forbidden by design, the
        # waiter's note already directs the operator to the process, and
        # losing a real result to an unkillable stray would be worse.)
        if _recover_completed(conn, turn_dir, on_disk):
            actions.append((on_disk, "completed"))
            continue

    if only_id is not None:
        one = db.get(conn, only_id)
        candidates = [one] if one is not None and one.status == "pending" else []
    else:
        candidates = db.by_status(conn, "pending")
    for turn in candidates:
        if waiter_is_alive(turn):
            continue

        turn_dir = _checked_turn_dir(project, turn)
        if turn_dir is None:
            print(
                f"xo: turn {turn.id} has a turn_dir outside this project's "
                f"turns directory ({turn.turn_dir!r}); the ledger may be "
                "corrupt. Run `xo reindex`.",
                file=sys.stderr,
            )
            continue

        def _read_checked() -> meta.Turn | None:
            try:
                on_disk = meta.read(turn_dir)
            except (OSError, ValueError) as exc:
                print(
                    f"xo: turn {turn.id}: cannot read "
                    f"{turn_dir / meta.META_FILENAME} ({exc}); leaving it "
                    "pending for now",
                    file=sys.stderr,
                )
                return None
            if on_disk.id != turn.id:
                print(
                    f"xo: turn {turn.id} points at {turn_dir}, whose meta.json "
                    f"claims id {on_disk.id}; the ledger is stale. Run `xo reindex`.",
                    file=sys.stderr,
                )
                return None
            return on_disk

        # Slow process work first, unlocked -- but deciding from the FRESH
        # meta, not the row snapshot. The row can be arbitrarily stale: a
        # live waiter may have published its identity (and its agent's) to
        # meta.json after the row was read, and judging by the snapshot
        # would kill a live dispatch's agent. Ownership is revalidated from
        # what is actually on disk before anything is killed.
        on_disk = _read_checked()
        if on_disk is None:
            continue
        if waiter_is_alive(on_disk):
            continue
        if on_disk.status == "pending":
            _kill_agent_if_ours(on_disk)

        # Then the state transition, briefly locked, deciding from another
        # fresh read so a finalize or a newly published ownership that
        # landed in between is honored, not lost. The liveness probe here
        # is one bounded pid check; correctness beats the few milliseconds
        # of lock time it costs.
        with db.transaction(conn):
            on_disk = _read_checked()
            if on_disk is None:
                continue
            if on_disk.status != "pending":
                db.write_row(conn, on_disk)
                actions.append((on_disk, "recovered"))
                continue
            if waiter_is_alive(on_disk):
                continue
            on_disk.status = "orphaned"
            on_disk.error = (
                "waiter process is gone and the turn was still pending; "
                "no outcome was ever recorded"
            )
            # No outcome, but the agent did answer, and its stream named the
            # model before it died. The same reconcile the waiter's finalize
            # uses -- a model xo passed is never overwritten. It is read here, inside the transition, and ONLY
            # for a turn that is transitioning: writing meta.json of a turn
            # that stays `pending` would clobber a live waiter's record,
            # which is exactly the race `waiter._record`'s CAS repair
            # exists to undo. The viewer reads the init event itself for
            # pending turns, so nothing is lost by staying out of them. The
            # read is one bounded head of raw.jsonl, not process work, so
            # holding the lock across it costs nothing meaningful.
            _reconcile_model(on_disk, turn_dir, None)
            meta.write(turn_dir, on_disk)
            db.write_row(conn, on_disk)
            actions.append((on_disk, "orphaned"))
    return actions
