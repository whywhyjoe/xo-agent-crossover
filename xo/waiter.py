"""The background waiter: one detached python.exe per in-flight dispatch.

`xo ask` (background mode) commits the turn as `pending`, then launches

    python -m xo.waiter --project <dir> --turn-dir <dir> --timeout <s>

with DETACHED_PROCESS -- safe for python.exe, which is a real executable,
and what lets the dispatch outlive the shell that started it. The waiter
re-reads everything else it needs from the turn's meta.json (agent, sandbox,
work dir, profile), because meta.json is the record and the waiter is just
the process that finishes writing it.

The waiter's whole job is the tail of what a --sync dispatch does inline:
launch the agent with the verified spawn discipline, record both pids while
the agent is still running (that is what makes orphan detection possible),
wait with the timeout, kill the tree on expiry, parse the result, and
finalize meta first, then the row. Every exit path finalizes: a turn this
process owns must never be left `pending` by anything except a hard kill of
the waiter itself -- and that case is exactly what `liveness.sweep` exists
to reconcile.

Diagnostics go to stderr, which `xo ask` points at `waiter.log` in the turn
directory.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

from . import db, liveness, meta, paths, spawn
from .adapters import REGISTRY
from .adapters.base import PASSED_FLAGS, TRAIL_MARKER, Spec

_FINALIZE_ATTEMPTS = 6
_FINALIZE_BACKOFF = 0.5


def _identity(pid: int) -> int | None:
    """Creation time of a process we just observed as ours, or None.

    Called for our own pid and for an un-reaped child, where the pid cannot
    have been recycled; a probe failure just means the identity goes
    unrecorded and later checks fall back to their weaker gates.
    """
    try:
        return liveness.creation_time(pid)
    except liveness.ProbeFailed:
        return None


def _record(conn, turn_dir: Path, turn: meta.Turn) -> bool:
    """Intermediate write while the turn stays `pending`. Returns whether
    this process still owns the turn; False means STOP DISPATCHING.

    Ordering: an unlocked ownership pre-check, then meta FIRST (atomic
    replace -- what was just learned is durable before the possibly
    contended ledger lock), then the row under the retried lock, again
    only if the row is still pending.

    Lost ownership means a sweep legitimately transitioned this turn while
    our identity was not yet on disk. Two repairs keep the stores
    coherent: if the CAS finds the row transitioned AFTER our meta write
    clobbered the transition, the row's STATUS is written back to meta --
    undoing OUR stale write, not "correcting" the record from the index --
    while the agent identity we just observed is carried forward into both
    stores, because the row predates it and a live agent with no recorded
    identity is one the sweep will not touch. The caller must then abort
    the dispatch (killing anything it launched).
    A hard kill in the sliver between the meta write and the CAS leaves
    meta pending over an orphaned row; `liveness.sweep`'s reconcile pass
    exists for exactly that remainder.
    """
    row = db.get(conn, turn.id)
    if row is not None and row.status != "pending":
        return False
    meta.write(turn_dir, turn)
    for attempt in range(_FINALIZE_ATTEMPTS):
        try:
            with db.transaction(conn):
                row = db.get(conn, turn.id)
                if row is not None and row.status != "pending":
                    # Status from the row, identity from what was just
                    # observed. The row that wins this CAS was read by the
                    # sweep BEFORE our identity landed, so it carries
                    # agent_pid None for a process this waiter launched and
                    # knows is alive; writing it back verbatim would erase
                    # that identity, and the sweep refuses to kill an
                    # identity-less record by design. The row is corrected
                    # too -- we already hold the lock, and leaving the
                    # identity only in meta would split the two stores.
                    if turn.agent_pid is not None:
                        row.agent_pid = turn.agent_pid
                        row.agent_start = turn.agent_start
                    meta.write(turn_dir, row)
                    db.write_row(conn, row)
                    return False
                db.write_row(conn, turn)
            return True
        except sqlite3.OperationalError:
            if attempt == _FINALIZE_ATTEMPTS - 1:
                raise
            time.sleep(_FINALIZE_BACKOFF * (attempt + 1))
    return True


def _finalize(conn, turn_dir: Path, turn: meta.Turn) -> None:
    """A status transition: meta.json and the row together, under the lock.

    Unlike `_record`, the meta write stays inside BEGIN IMMEDIATE: the
    sweep re-reads meta under that same lock before writing `orphaned`, and
    only this ordering guarantees a finalize and a sweep can never
    interleave into a lost result. Same bounded retry as the row write.
    """
    for attempt in range(_FINALIZE_ATTEMPTS):
        try:
            with db.transaction(conn):
                meta.write(turn_dir, turn)
                db.write_row(conn, turn)
            return
        except sqlite3.OperationalError:
            if attempt == _FINALIZE_ATTEMPTS - 1:
                raise
            time.sleep(_FINALIZE_BACKOFF * (attempt + 1))


def _note(turn_dir: Path, note: str) -> None:
    """A diagnostic in stderr.log (where readers look) and xo.log (durable:
    the child never holds that handle), plus this process's stderr."""
    for name in ("stderr.log", "xo.log"):
        try:
            with open(Path(turn_dir) / name, "a", encoding="utf-8") as handle:
                handle.write(f"\n[xo] {note}\n")
        except OSError:
            pass
    print(f"[xo] {note}", file=sys.stderr)


def _timeout_error(timeout: int, termination: spawn.Termination | None) -> str:
    """The `error` line for a timed-out turn, true to what the kill achieved.

    Same house rule as the other two kill paths in this module: a process
    that may still be running is said to be, never implied dead. The
    survivor line LEADS with the pid so `xo status`, which shortens the
    line, cannot truncate the one fact that matters.
    """
    if termination is None or termination.confirmed:
        return f"agent exceeded the {timeout}s timeout and was killed"
    pid = termination.pid
    if termination.exited:
        tail = "-- child processes it spawned may still be running; check them by hand"
        if termination.tree_killed:
            # Only reachable via the fallback: taskkill said yes, the
            # process disagreed, and Popen.kill() is what ended it.
            return (
                f"agent exceeded the {timeout}s timeout; taskkill reported "
                f"success but pid {pid} did not exit and was killed directly {tail}"
            )
        how = "was killed directly" if termination.direct_killed else "exited"
        return f"agent exceeded the {timeout}s timeout; taskkill failed, so pid {pid} {how} {tail}"
    return (
        f"agent pid {pid} may still be running -- it exceeded the {timeout}s "
        "timeout and could not be killed; check it by hand"
    )


def _prune_raw(turn_dir: Path, adapter) -> None:
    """Drop the vendor's noise events from raw.jsonl once the run is over.

    raw.jsonl is the agent's stdout, written by the redirect as it streams;
    nothing filters it live, and the live tail wants it that way (a
    thinking-token counter is a heartbeat while the model deliberates).
    But the file is also the record an agent reads back weeks later, and
    a counter event every few hundred tokens (1116 of 1160 lines on one
    claude review, 2026-09-04) is a mess to wade through for nothing.
    So, after the process has ended: an adapter that defines
    `keep_event(event) -> bool` gets every parsed line offered, and the
    file is rewritten with only the keepers. Lines that are not JSON, or
    not objects, are kept verbatim (a killed run can end mid-line, and
    that fragment is evidence). Adapters without the hook are untouched.
    Written to a sibling and swapped in, so a crash mid-prune leaves the
    original whole. Best effort: an OSError here changes nothing about
    the turn's outcome.
    """
    keep = getattr(adapter, "keep_event", None)
    if keep is None:
        return
    raw = turn_dir / "raw.jsonl"
    try:
        data = raw.read_bytes()
    except OSError:
        return
    # Byte-faithful: the decision is made on a decoded copy, but what is
    # written back is the original bytes of every kept line -- no newline
    # translation (write_text would turn LF into CRLF on Windows), no
    # U+FFFD where an undecodable byte was. The record stays the agent's
    # stdout minus the dropped lines, nothing else.
    parts = data.split(b"\n")
    tail = parts.pop()  # bytes after the final newline: a mid-line fragment, kept as is
    kept: list[bytes] = []
    dropped = 0
    for part in parts:
        stripped = part.strip()
        if stripped:
            try:
                event = json.loads(stripped.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                event = None
            if isinstance(event, dict) and not keep(event):
                dropped += 1
                continue
        kept.append(part + b"\n")
    kept.append(tail)
    if not dropped:
        return
    tmp = raw.with_suffix(".jsonl.pruning")
    try:
        tmp.write_bytes(b"".join(kept))
        os.replace(tmp, raw)
    except OSError:
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    _note(turn_dir, f"raw.jsonl: dropped {dropped} noise event(s) the adapter marked as not worth keeping")


def _early_model(adapter, turn_dir: Path) -> str | None:
    """What the vendor's stream named as its model before the run ended.

    A run that never produced a completion record -- timed out, failed,
    killed -- still announced its model in its first events (claude's
    `system/init` line). An adapter that can find it exposes
    `early_model(turn_dir)`; adapters without the hook contribute nothing.
    Best effort, like every other enrichment here: a blow-up in the hook
    must not change a turn's status.
    """
    early = getattr(adapter, "early_model", None)
    if early is None:
        return None
    try:
        return early(turn_dir)
    except BaseException:
        return None


def _same_model(reported: str, requested: str) -> bool:
    """Exact, ignoring case. One allowance: a request with NO variant tag
    matches a report that adds one (claude reports `claude-opus-5-5[1m]`,
    the 1M-context variant, for `claude-opus-5-5`). A request that names a
    variant must be reported with that same variant (codex review, turn 72).
    A prefix match would hide a substitution, so there is none."""
    def strip_tag(name: str) -> str:
        if name.endswith("]") and "[" in name:
            return name[: name.rindex("[")]
        return name

    reported = reported.strip().lower()
    requested = requested.strip().lower()
    if reported == requested:
        return True
    return strip_tag(requested) == requested and strip_tag(reported) == requested


def reconcile_model(turn: meta.Turn, adapter, turn_dir: Path, result=None) -> None:
    """Set `model` / `model_confirmed` from what the vendor says ran.

    The one rule for every way out of a dispatch (finalize, failure, sweep
    recovery, orphan marking). Evidence is the adapter's `early_model`: the
    vendor's own record naming the session's model (claude/agy init event,
    codex session log). `result.model` (claude's modelUsage, which can name
    a subagent) only fills an empty record and never confirms.

    - Nothing recorded: take the evidence (confirmed) or the fallback.
    - Evidence matches: confirmed.
    - Evidence differs and xo PASSED the model: keep the request (the
      record must say what was asked), unconfirmed, and say what ran.
    - Evidence differs and the model was only xo's guess from codex's
      config files: the vendor's record wins -- it is what ran.
    - No evidence: no claim either way.
    """
    evidence = _early_model(adapter, turn_dir) if adapter is not None else None
    if turn.model is None:
        turn.model = evidence or (getattr(result, "model", None) if result else None)
        turn.model_confirmed = True if evidence else None
        return
    if evidence is None:
        turn.model_confirmed = None
        return
    if _same_model(evidence, turn.model):
        turn.model_confirmed = True
        return
    try:
        passed, _ = _passed_flags(turn_dir, turn)
    except Exception:
        passed = turn.model  # unreadable: treat as a request, never overwrite
    if passed is None:
        _note(turn_dir, f"model: config files suggested {turn.model!r}; "
                        f"the vendor's record says {evidence!r} ran")
        turn.model = evidence
        turn.model_confirmed = True
    else:
        _note(turn_dir, f"model: asked for {turn.model!r}; "
                        f"the vendor's record says {evidence!r} ran")
        turn.model_confirmed = False


def _fail(conn, turn_dir: Path, turn: meta.Turn, note: str, adapter=None) -> None:
    """Finalize `failed`, with the same fill-only model enrichment the
    normal finalize does.

    `adapter` is passed by the POST-launch callers only. A failure after
    launch -- the pid could not be recorded, Ctrl+C, a crash in
    wait_and_reap / the prune / the parser -- has the agent's init event
    already on disk, so "who answered" is knowable even though no result
    object ever will be; these used to finalize model-null. Pre-launch
    failures (unknown agent, unbuildable command, a launch that never
    happened) have no raw.jsonl to read and pass no adapter.
    """
    _note(turn_dir, f"failed: {note}")
    turn.status = "failed"
    turn.error = note
    if adapter is not None:
        reconcile_model(turn, adapter, turn_dir)
    _finalize(conn, turn_dir, turn)


def execute(conn, turn_dir: Path, turn: meta.Turn, adapter, argv: list[str],
            timeout: float) -> meta.Turn:
    """The dispatch tail shared by the waiter and `xo ask --sync`: launch,
    record the agent's identity while it runs, wait, parse, finalize.

    The caller has already committed the turn and recorded ITS OWN identity
    as `waiter_pid`/`waiter_start`. Every path out of here finalizes the
    turn and returns it with its final status; KeyboardInterrupt finalizes
    `failed` and then propagates (the sync case -- an interrupted dispatch
    must not look in-flight).
    """
    turn_dir = Path(turn_dir)
    try:
        # Most agents read the prompt raw from stdin; an adapter with a
        # prepare_stdin hook derives the vendor's stdin shape from
        # prompt.md first (agy wants one NDJSON message, for example).
        stdin_path = turn_dir / "prompt.md"
        prepare = getattr(adapter, "prepare_stdin", None)
        if prepare is not None:
            stdin_path = Path(prepare(turn_dir))
        # And an adapter may quarantine the process's cwd away from the
        # project (see antigravity.launch_cwd) or scrub the inherited
        # environment (see claude.launch_env -- parent-session variables
        # crash the nested CLI).
        cwd = Path(turn.work_dir)
        cwd_hook = getattr(adapter, "launch_cwd", None)
        if cwd_hook is not None:
            cwd = Path(cwd_hook(turn_dir, cwd))
        env_hook = getattr(adapter, "launch_env", None)
        env = env_hook() if env_hook is not None else os.environ.copy()
        # Every recipient learns which turn it is inside. `xo ask` refuses
        # to run with this set (ask_cmd._refuse_if_dispatched), so a
        # recipient that has an xo skill installed cannot dispatch a round
        # of its own from inside ours.
        env["XO_DISPATCHED_TURN"] = str(turn.id)
        proc = spawn.launch(argv, cwd, turn_dir, stdin_path, env=env)
    except BaseException as exc:
        _fail(conn, turn_dir, turn, f"could not launch agent: {exc!r}")
        return turn

    started = time.monotonic()
    try:
        # The agent is running from here on. Until its pid is durable, any
        # failure must kill the tree before this process moves on -- a
        # crash in this window would otherwise strand an agent the orphan
        # sweep cannot even identify. `_record` puts the identity in meta
        # before touching the (possibly contended) ledger lock, so even a
        # hard kill during the row write leaves a sweep-killable record.
        turn.agent_pid = proc.pid
        turn.agent_start = _identity(proc.pid)
        still_owner = _record(conn, turn_dir, turn)
    except BaseException as exc:
        killed = spawn.kill_tree(proc.pid)
        try:
            proc.wait(timeout=spawn.KILL_GRACE)
        except Exception:
            pass
        note = f"could not record agent pid: {exc!r}"
        if not killed or proc.poll() is None:
            # The bounded kill is a design decision (a survivor is a smaller
            # harm than hanging forever), but a survivor must be reported,
            # not implied dead.
            note += f"; agent pid {proc.pid} may still be running -- check it by hand"
        _fail(conn, turn_dir, turn, note, adapter)
        return turn

    if not still_owner:
        # Ownership was lost to a sweep before the identity landed. The
        # transition stands; the agent this dispatch just launched must not
        # outlive its claim -- and what actually happened to it must be
        # recorded truthfully, not assumed. This process still owns the
        # Popen, so instead of judging from one instant, kill and then wait
        # out the dispatch's remaining budget for a definitive exit.
        spawn.kill_tree(proc.pid)
        remaining = max(timeout - (time.monotonic() - started), spawn.KILL_GRACE)
        try:
            proc.wait(timeout=remaining)
        except Exception:
            pass

        if proc.poll() is None:
            # The agent outlived both the kill and the budget. Persist its
            # identity into the terminal record (status untouched) so the
            # sweep can keep going after it; without this the two stores
            # agree and nothing would ever revisit it.
            #
            # Whatever is written here must carry a TERMINAL status. `turn`
            # is the object this process read at startup and never assigned
            # a status to, so it still says `pending`; falling back to it on
            # a read failure (meta.write's os.replace sharing window, a
            # half-written file) would finalize `pending` over the sweep's
            # transition and wipe its reason -- a record claiming an
            # in-flight dispatch owned by a dead pid, the one thing this
            # module promises never to produce. So: meta first, the ledger
            # row second (it carries the same transition), and if neither
            # can be read, nothing is written at all.
            recorded = None
            try:
                recorded = meta.read(turn_dir)
            except (OSError, ValueError):
                recorded = None
            if recorded is None or recorded.status == "pending":
                # Either meta could not be read, or it is the crash
                # remainder `liveness.sweep`'s reconcile pass exists for:
                # pending on disk behind a row that already transitioned.
                # The row carries that transition, so ask it.
                try:
                    recorded = db.get(conn, turn.id)
                except sqlite3.Error:
                    recorded = None
            if recorded is not None and recorded.status != "pending":
                recorded.agent_pid = turn.agent_pid
                recorded.agent_start = turn.agent_start
                _finalize(conn, turn_dir, recorded)
                current = recorded
                if turn.agent_start is not None:
                    tail = "the sweep will retry; check it by hand"
                else:
                    tail = (
                        "it has NO recorded identity, so the sweep cannot safely "
                        "kill it -- check it by hand"
                    )
            else:
                current = turn
                tail = (
                    "its identity could NOT be recorded -- neither meta.json "
                    "nor the ledger row could be read for the terminal status "
                    "to attach it to -- so nothing will go after it; check it "
                    "by hand"
                )
            _note(
                turn_dir,
                f"turn {turn.id} was transitioned during dispatch and its "
                f"agent pid {turn.agent_pid} could not be killed -- it may "
                f"still be running; {tail}",
            )
            return current

        # The agent ended (killed, or it finished on its own first). If it
        # actually completed its run, the true result outranks the orphan
        # marking -- recording `done` with real output is strictly more
        # information than a false `orphaned`. A parser blow-up here must
        # not relabel the terminal state, so it is contained.
        _prune_raw(turn_dir, adapter)
        try:
            result = adapter.parse_result(turn_dir)
        except BaseException:
            result = None
        # The exit code is deliberately NOT part of this test: this branch
        # just issued taskkill /T /F, so an agent that finished its work and
        # had not yet exited comes back non-zero through no fault of its
        # own. The completion record is the evidence -- a clean parse plus
        # response.md -- which is the same evidence, and the same verdict,
        # liveness._recover_completed reaches on this turn later. The real
        # returncode is still recorded.
        if (
            result is not None
            and result.error is None
            and (turn_dir / "response.md").is_file()
        ):
            turn.status = "done"
            turn.exit_code = proc.returncode
            turn.session_id = result.session_id
            turn.input_tokens = result.input_tokens
            turn.cached_input_tokens = result.cached_input_tokens
            turn.output_tokens = result.output_tokens
            reconcile_model(turn, adapter, turn_dir, result)
            _finalize(conn, turn_dir, turn)
            _note(
                turn_dir,
                f"turn {turn.id} completed despite a concurrent transition; "
                "true result recorded",
            )
            return turn

        _note(
            turn_dir,
            f"turn {turn.id} was transitioned during dispatch; agent ended "
            "without completing, dispatch aborted",
        )
        try:
            return meta.read(turn_dir)
        except (OSError, ValueError):
            return turn

    try:
        exit_code, timed_out, termination = spawn.wait_and_reap(proc, timeout)
        _prune_raw(turn_dir, adapter)
        result = adapter.parse_result(turn_dir)
    except KeyboardInterrupt:
        # wait_and_reap tried to kill the tree before re-raising. Record the
        # turn as failed before the interrupt propagates -- and record what
        # can actually be seen from here: whether the direct child is gone.
        note = "interrupted (Ctrl+C)"
        if proc.poll() is None:
            note += f"; agent pid {proc.pid} may still be running -- check it by hand"
        else:
            note += "; agent process exited after the kill"
        _fail(conn, turn_dir, turn, note, adapter)
        raise
    except BaseException as exc:
        _fail(
            conn, turn_dir, turn,
            f"dispatch crashed before completion: {exc!r}", adapter,
        )
        return turn

    response = turn_dir / "response.md"
    if timed_out:
        turn.status = "timeout"
        # A timeout used to leave no trace in any log -- only a status and a
        # null exit code -- so the record could not say what it was waiting
        # on. And it used to say "was killed" whether or not that was true.
        # The status stays `timeout`; the truth of the kill lives in `error`,
        # and the agent's pid and creation identity stay on the record so a
        # survivor can be found by hand (`xo show`, `xo status`, the viewer
        # all print this line).
        turn.error = _timeout_error(int(timeout), termination)
    elif exit_code == 0 and result.error is None and response.is_file():
        turn.status = "done"
    else:
        turn.status = "failed"
        # The agent's own words where it gave any; the fallbacks cover the two
        # silent shapes -- a non-zero exit that parsed to nothing, and a clean
        # exit that produced no response.
        turn.error = result.error or (
            f"agent exited {exit_code} without an error in raw.jsonl"
            if exit_code != 0
            else "agent exited 0 but wrote no response.md"
        )
    turn.exit_code = exit_code
    turn.session_id = result.session_id
    turn.input_tokens = result.input_tokens
    turn.cached_input_tokens = result.cached_input_tokens
    turn.output_tokens = result.output_tokens
    # Fill-only: the vendor-reported model completes a record that has
    # none; a model the operator dispatched is never overwritten. The
    # result object is the better source (it names the model that did the
    # work), but a timeout or a failure never produces one -- and the run
    # still said who answered in its first events, which is what the
    # adapter's `early_model` hook goes and reads.
    reconcile_model(turn, adapter, turn_dir, result)
    # Into stderr.log and xo.log, not just this process's stderr: a background
    # dispatch's stderr lands in waiter.log, which the docs never named, so the
    # reason was effectively invisible to anyone following the documented trail.
    if turn.error:
        _note(turn_dir, turn.error)
    _finalize(conn, turn_dir, turn)
    return turn


def run(project: Path, turn_dir: Path, timeout: float) -> int:
    project = Path(project)
    turn_dir = Path(turn_dir)
    turn = meta.read(turn_dir)

    conn = db.connect(paths.ledger_path(project))
    try:
        turn.waiter_pid = os.getpid()
        turn.waiter_start = _identity(turn.waiter_pid)
        if not _record(conn, turn_dir, turn):
            # A sweep transitioned this turn before our identity landed
            # (e.g. this process took longer than the startup grace to get
            # here). Nothing has been launched; the transition stands.
            print(
                f"[xo] turn {turn.id} was transitioned before this dispatch "
                "could claim it; aborting",
                file=sys.stderr,
            )
            return 1

        adapter = REGISTRY.get(turn.agent)
        if adapter is None:
            _fail(conn, turn_dir, turn, f"unknown agent {turn.agent!r}")
            return 1

        try:
            # Preflight in `xo ask` already validated all of this; locate()
            # runs again because the waiter builds its own argv, and the
            # environment can have changed in between. A failure here is a
            # failed turn, not a refusal -- the turn already exists.
            binary, version = adapter.locate()
            turn.agent_version = version
            model, effort = _passed_flags(turn_dir, turn)
            spec = Spec(
                agent=turn.agent,
                kind=turn.kind,
                sandbox=turn.sandbox,
                work_dir=Path(turn.work_dir),
                timeout=int(timeout),
                prompt_path=turn_dir / "prompt.md",
                turn_dir=turn_dir,
                profile=turn.profile,
                parent_id=turn.parent_id,
                model=model,
                effort=effort,
            )
            # BETA --trail: ask recorded the request as the prompt header.
            prompt_text = (turn_dir / "prompt.md").read_text(encoding="utf-8")
            if prompt_text.startswith(TRAIL_MARKER):
                spec.trail_dir = turn_dir.parent
            allow_file = turn_dir / "allow_cmds.json"  # BETA --allow-cmd
            if allow_file.is_file():
                spec.allow_cmds = json.loads(allow_file.read_text(encoding="utf-8"))
            argv = adapter.build_command(spec, binary)
        except BaseException as exc:
            _fail(conn, turn_dir, turn, f"could not build agent command: {exc!r}")
            return 1

        turn = execute(conn, turn_dir, turn, adapter, argv, timeout)
    finally:
        conn.close()

    print(f"[xo waiter] turn {turn.id}: {turn.status}", file=sys.stderr)
    return 0 if turn.status == "done" else 1


# Agents whose recorded model WAS the passed flag before ask started
# writing PASSED_FLAGS. Only for a turn dispatched by that older ask and
# rebuilt by this waiter; codex is absent because its recorded model was a
# toml read, never a flag.
LEGACY_FLAG_AGENTS = frozenset({"claude", "antigravity"})


def _passed_flags(turn_dir: Path, turn: meta.Turn) -> tuple[str | None, str | None]:
    """(model, effort) to pass on the rebuilt command line.

    meta.model can carry a RECORDED model the dispatch never passed (read
    from codex's own toml). Feeding that back made every background codex
    dispatch refuse its own rebuild while codex refused `-m` (found live,
    2026-08-30); now that codex takes `-m`, it would silently override the
    profile it came from. So the passed values come from ask's own record
    of them, PASSED_FLAGS, and its absence means nothing was passed.
    """
    path = turn_dir / PASSED_FLAGS
    if path.is_file():
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("model"), data.get("effort")
    if turn.agent in LEGACY_FLAG_AGENTS:
        return turn.model, turn.effort
    return None, None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="xo.waiter")
    parser.add_argument("--project", required=True)
    parser.add_argument("--turn-dir", required=True)
    parser.add_argument("--timeout", type=float, required=True)
    args = parser.parse_args(argv)
    return run(Path(args.project), Path(args.turn_dir), args.timeout)


if __name__ == "__main__":
    sys.exit(main())
