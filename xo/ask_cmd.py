"""`xo ask <agent>` -- dispatch one prompt, record one turn.

The shape of this file is the shape of the rule it enforces:

    Preflight first. Every check that can refuse a dispatch runs before any
    state is written -- no id allocated, no directory, no row, no meta.json.
    The ledger only ever records something that was actually attempted.

After preflight passes, the order of writes is also load-bearing: the id is
allocated and the row created inside one BEGIN IMMEDIATE transaction, and
`meta.json` is the first file written into the new turn directory. A turn
becomes real when its record exists, not when its payload does -- which is
what entitles `reindex` to call a directory without meta.json corrupt.

Background is the default (Phase 4): the turn is committed as `pending` and a
detached waiter (`xo/waiter.py`) owns the rest of the dispatch, so the shell
that ran `xo ask` is free immediately and its death changes nothing. `--sync`
keeps the Phase 2 inline behavior.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import config, db, liveness, meta, paths, roles, spawn, worktree
from .adapters import REGISTRY
from .adapters.base import (
    PASSED_FLAGS,
    TRAIL_MARKER,
    DispatchRefused,
    Spec,
    check_model_id,
)


def _author(args) -> str | None:
    """Who wrote this prompt, for the record.

    `--from` wins; the XO_AUTHOR env var lets a driving agent identify
    itself once per session; a Claude Code session that forgot both is
    still recognizable by the CLAUDECODE marker in its environment. None
    means "unrecorded", not "the operator" -- old turns and bare shells
    have no claim to make.

    There is deliberately no Codex marker. Probed 2026-09-03 (codex-cli
    0.151.0, `codex sandbox -- python -c ...`): the Windows sandbox sets no
    CODEX_SANDBOX / CODEX_SANDBOX_NETWORK_DISABLED variable in the commands
    it runs (the binary knows those names; they are set on other
    platforms), and it passes the parent's environment through -- a
    CLAUDECODE inherited from wherever Codex was launched arrives intact.
    So the Codex skill passes `--from` on every dispatch, and a Codex
    session that forgot is recorded as None: unrecorded is honest, a
    guessed label is not.
    """
    if getattr(args, "author", None):
        return args.author
    env_author = os.environ.get("XO_AUTHOR")
    if env_author:
        return env_author
    if os.environ.get("CLAUDECODE"):
        return "claude-code"
    return None


def _read_prompt(prompt_file: str | None) -> str:
    if prompt_file:
        path = Path(prompt_file)
        if not path.is_file():
            raise DispatchRefused(f"--prompt-file {path} does not exist")
        return path.read_text(encoding="utf-8")
    if sys.stdin.isatty():
        raise DispatchRefused(
            "no prompt: pipe one on stdin or pass --prompt-file"
        )
    return sys.stdin.read()


def _template_text(kind: str) -> str | None:
    """The template the operator would have started from, if any.

    User copy in ~/.xo/templates wins over the repo default -- the same
    precedence init uses when copying, so the tripwire compares against
    whichever file the operator actually saw.
    """
    for root in (paths.templates_dir(), paths.repo_defaults() / "templates"):
        candidate = root / f"{kind}.md"
        if candidate.is_file():
            return candidate.read_text(encoding="utf-8")
    return None


def _git_line(work_dir: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(
            [spawn.git_exe(), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            cwd=str(work_dir),
            creationflags=spawn.CREATE_NO_WINDOW,
        )
    except OSError:
        return None
    line = out.stdout.strip()
    return line if out.returncode == 0 and line else None


_SHA40 = re.compile(r"^[0-9a-f]{40}$")


def _capture_diff(turn: meta.Turn, dispatch_dir: Path, turn_dir: Path) -> None:
    """For a parented turn, freeze the inheritance diff as an artifact.

    `xo ctx` used to recompute this at read time, against a tree that had
    moved on -- staged fixes invisible, later edits included. Captured at
    dispatch, `diff.patch` records what the turn actually inherited:
    `parent_sha..sha` between commits, or the working tree + index vs HEAD
    when both turns sit on one commit (untracked files still absent --
    that limit is inherent to diffing). Best effort: a repo that cannot
    diff simply yields no file, and ctx falls back loudly.
    """
    base, tip = turn.parent_sha, turn.sha
    if not (base and tip and _SHA40.fullmatch(base) and _SHA40.fullmatch(tip)):
        return
    diff_args = ["diff", "HEAD"] if base == tip else ["diff", f"{base}..{tip}"]
    try:
        out = subprocess.run(
            [spawn.git_exe(), *diff_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(dispatch_dir),
            creationflags=spawn.CREATE_NO_WINDOW,
        )
    except OSError:
        return
    # stdout is None when its reader failed; that is "cannot diff" too.
    if out.returncode == 0 and out.stdout is not None:
        (turn_dir / "diff.patch").write_text(out.stdout, encoding="utf-8")


def _render_template(kind: str) -> int:
    """`--template`: copy the kind's template to a temp file to be filled.

    A helper, not a dispatch: nothing touches the ledger and the tripwire
    still refuses the copy if it comes back unedited.
    """
    import tempfile

    text = _template_text(kind)
    if text is None:
        raise DispatchRefused(f"no template ships for kind {kind!r}")
    fd, name = tempfile.mkstemp(prefix=f"xo-{kind}-", suffix=".md")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    print(name)
    return 0


# Set by the waiter in every recipient's environment (see waiter.execute).
# Its presence means "this shell is inside a dispatch": the process reading
# it is a reviewer, an executor, an admin -- never an orchestrator.
DISPATCHED_TURN_VAR = "XO_DISPATCHED_TURN"


def _refuse_if_dispatched() -> None:
    """A recipient must not dispatch. The structural guard for recursion.

    Every orchestrator skill says which work goes through xo and which does
    not, but prose cannot stop a recipient that happens to have the same
    skill installed (a codex reviewer with `~/.codex/skills/xo` present,
    say) from opening a round of its own -- a model looping back into the
    ledger through itself, on the operator's quota, with nothing watching.
    The waiter stamps the turn id into the agent's environment; finding it
    here is proof this process is inside a dispatch, whichever vendor is
    running it, and dispatching from inside a dispatch is refused before
    anything is recorded. The operator can unset the variable for a nested
    round they actually want; a recipient cannot, because it is only ever
    told what its prompt says.
    """
    inside = os.environ.get(DISPATCHED_TURN_VAR)
    if inside:
        raise DispatchRefused(
            f"this process is inside xo turn {inside}: a recipient does not "
            "dispatch. Nothing was recorded."
        )


# Recipients that refuse a same-vendor author unless the operator opted in.
# Codex only, on purpose: from Codex, xo exists to reach the OTHER vendors,
# and on its first real run the Codex skill sent "have Claude review" to
# the codex recipient anyway (2026-09-04). From Claude Code, `ask claude`
# is a documented third-blind-reviewer workflow and stays free.
SELF_VENDOR_PREFIXES = {"codex": ("codex",)}


def _refuse_same_vendor(agent: str, author: str | None, allowed: bool) -> None:
    """Codex asking codex is a decision the operator makes, not a default.

    Keyed on the `--from` label the Codex skill always passes (free text,
    so this is a speed bump for a well-behaved orchestrator, not a fence):
    a `codex*` author sending to the `codex` recipient is refused unless
    `--self-review` says the operator asked for exactly that, in this
    conversation -- the same standing as `--write`.
    """
    prefixes = SELF_VENDOR_PREFIXES.get(agent)
    if allowed or not prefixes or not author:
        return
    if author.lower().startswith(prefixes):
        raise DispatchRefused(
            f"`--from {author}` is sending to the {agent} recipient -- the same "
            "vendor reviewing itself. From Codex, xo is for reaching claude or "
            "antigravity; if the operator asked for a Codex-through-xo round, "
            "pass --self-review. Nothing was recorded"
        )


# When the configured default agent is the author's own vendor, the bare
# default flips to the mirror: Claude's default recipient is codex, so
# Codex's is claude (operator decision, 2026-09-04). Antigravity is never a
# default on either side; it is always named.
MIRROR_DEFAULT = {"codex": "claude"}


def default_agent(author: str | None) -> str:
    """The recipient a bare `xo ask` gets, given who is asking."""
    configured = config.defaults()["default_agent"]
    prefixes = SELF_VENDOR_PREFIXES.get(configured)
    if author and prefixes and author.lower().startswith(prefixes):
        return MIRROR_DEFAULT.get(configured, configured)
    return configured


def run(args) -> int:
    # ---- Agent-independent preflight, once per invocation. Nothing below
    # writes state until every check passes.
    _refuse_if_dispatched()
    author = _author(args)
    if not args.agent:
        args.agent = default_agent(author)
    agents = [a.strip() for a in args.agent.split(",") if a.strip()]
    if not agents:
        raise DispatchRefused("no agent named")
    for agent in agents:
        if agent not in REGISTRY:
            raise DispatchRefused(
                f"unknown agent {agent!r}; known: {', '.join(sorted(REGISTRY))}"
            )
    if len(agents) != len(set(agents)):
        raise DispatchRefused("the same agent is named twice")
    for agent in agents:
        _refuse_same_vendor(agent, author, getattr(args, "self_review", False))
    if len(agents) > 1 and args.sync:
        raise DispatchRefused(
            "--sync dispatches one agent at a time; parallel fan-out runs "
            "in the background -- dispatch, then `xo wait` each id"
        )

    if args.kind not in meta.KINDS:
        raise DispatchRefused(
            f"unknown kind {args.kind!r}; one of: {', '.join(meta.KINDS)}"
        )

    if args.template:
        return _render_template(args.kind)

    role = None
    if args.role:
        try:
            role = roles.load(args.role)
        except (roles.RoleError, ValueError) as exc:
            raise DispatchRefused(str(exc)) from exc

    prompt = _read_prompt(args.prompt_file)
    if not prompt.strip():
        raise DispatchRefused("prompt is empty")
    template = _template_text(args.kind)
    if template is not None and prompt == template:
        raise DispatchRefused(
            f"prompt is byte-identical to the {args.kind} template; "
            "fill it in before dispatching"
        )
    if role is not None:
        # The tripwire above judged the operator's payload; what the agent
        # receives is the role speaking first, then the request.
        prompt = f"{role.preamble}\n\n---\n\n{prompt}"

    work_dir = Path(args.work_dir).resolve() if args.work_dir else Path.cwd()
    if not work_dir.is_dir():
        raise DispatchRefused(f"--work-dir {work_dir} is not a directory")

    project = paths.project_dir()
    if not project.is_dir():
        raise DispatchRefused(f"no project at {project}; run `xo init` first")

    # Sandbox resolution is agent-independent: explicit flags beat the
    # role's value beats the config default.
    if args.write:
        sandbox = "workspace-write"
    elif args.sandbox is not None:
        sandbox = args.sandbox
    elif role is not None and role.sandbox is not None:
        sandbox = role.sandbox
    else:
        sandbox = config.defaults()["default_sandbox"]

    pin_sha = None
    if args.pin:
        if sandbox != "read-only":
            # v1 scope, made explicit after review: one write-granted turn
            # would contaminate the shared checkout every later pinned
            # dispatch reuses. Write-enabled pinned work needs per-turn
            # trees (deferred).
            raise DispatchRefused(
                "--pin is read-only in v1: pinned worktrees are shared, and "
                "a write-granted turn would contaminate every later pinned "
                "dispatch"
            )
        pin_sha = worktree.resolve_pin(work_dir, args.pin)

    # BETA --trail: the agent reads earlier turns from the project's turns
    # dir instead of the caller pasting them. Read-only only: a write grant
    # on that dir would let the agent edit the ledger.
    if getattr(args, "trail", False):
        if args.parent is None:
            raise DispatchRefused("--trail needs --parent")
        if sandbox != "read-only":
            raise DispatchRefused("--trail is read-only only (beta)")
        if "antigravity" in agents:
            raise DispatchRefused(
                "--trail: antigravity cannot read the turns dir without "
                "making it writable; use codex or claude"
            )

    # BETA --allow-cmd: claude's pre-approved shell patterns (other agents
    # have their own sandbox semantics, so the flag means nothing there).
    if getattr(args, "allow_cmd", None) and any(a != "claude" for a in agents):
        raise DispatchRefused("--allow-cmd is claude-only (beta)")
    for pattern in getattr(args, "allow_cmd", None) or []:
        # claude starts through a .cmd shim, so a pattern is cmd.exe input
        # before it is ever a claude permission (spawn.SHIM_HAZARDS).
        hazard = spawn.shim_hazard(pattern)
        if hazard:
            raise DispatchRefused(
                f"--allow-cmd {pattern!r} contains {hazard}; a pattern reaches "
                "cmd.exe through claude's .cmd shim and may not carry shell syntax"
            )

    # Per-agent CAPABILITY preflight, for the whole fan-out, before any
    # dispatch: an operator flag one named agent cannot honor must refuse
    # the entire command while nothing is recorded -- not blow up on agent
    # two after agent one launched.
    for agent in agents:
        adapter = REGISTRY[agent]
        if args.profile and getattr(adapter, "profile_path", None) is None:
            raise DispatchRefused(f"agent {agent!r} does not support --profile")
        if (args.model or args.effort) and not getattr(adapter, "TAKES_MODEL", False):
            raise DispatchRefused(
                f"agent {agent!r} does not take --model/--effort"
            )
        # A model id becomes an argv word that a .cmd shim hands to cmd.exe
        # (adapters.base.check_model_id). Checked on what this dispatch would
        # really carry -- a role file or config default included -- so a bad
        # id refuses here, before anything exists, not in build_command.
        model, effort = _resolve_model_effort(adapter, agent, args, role)
        if model is not None:
            reason = check_model_id(model)
            if reason:
                raise DispatchRefused(f"agent {agent!r}: model {model!r} {reason}")
        # Some agents encode reasoning effort in the model id, so a separate
        # --effort contradicts it and the agent rejects the run at zero tokens
        # -- a preflight-class error that used to cost a recorded `failed`
        # turn. Resolve what this dispatch would really carry (the clash is
        # reachable via the CONFIG DEFAULT model, with no --model in sight)
        # and refuse here, where nothing has been written yet.
        conflict_fn = getattr(adapter, "effort_conflict", None)
        if conflict_fn is not None:
            conflict = conflict_fn(model, effort)
            if conflict:
                raise DispatchRefused(f"agent {agent!r}: {conflict}")

    codes: list[int] = []
    dispatched: list[int] = []
    for agent in agents:
        try:
            codes.append(
                _run_single(
                    args, agent, role, prompt, sandbox, work_dir, pin_sha,
                    project, dispatched,
                )
            )
        except DispatchRefused:
            if dispatched:
                # The earlier turns exist and stand; say so before the
                # refusal propagates, or "exit 2 recorded nothing" becomes
                # a lie that invites double-dispatching them.
                print(
                    "xo: earlier agents in this fan-out were already "
                    f"dispatched and stand: turn(s) {', '.join(map(str, dispatched))}",
                    file=sys.stderr,
                )
            raise
    return max(codes) if codes else 1


def _resolve_model_effort(adapter, agent_name: str, args, role):
    """The model and effort a dispatch would actually carry.

    Flag, then the role (only where the agent honors role model keys -- they
    name antigravity models and must never leak across vendors), then the
    config default for an agent that takes model flags but never reports what
    ran; that default is DISPATCHED, not merely recorded, so the record stays
    true by construction.

    One source of truth for two callers: the fan-out preflight, which must
    refuse an impossible pairing before ANY agent launches, and _run_single,
    which dispatches it. Resolving it twice is how the two would drift.
    """
    uses_role_model = getattr(adapter, "USES_ROLE_MODEL", False)
    model = args.model or (
        role.model if role is not None and uses_role_model else None
    )
    effort = args.effort or (
        role.effort if role is not None and uses_role_model else None
    )
    # Not for an agent with profiles (codex): its default is a PROFILE
    # (`default_profiles`), and a `default_models.codex` key was inert
    # before codex took `-m` -- it must not start overriding every profile
    # on a machine that never meant it to.
    if (
        model is None
        and getattr(adapter, "TAKES_MODEL", False)
        and getattr(adapter, "profile_path", None) is None
    ):
        model = config.defaults()["default_models"].get(agent_name)
    return model, effort


def _trail_header(trail_dir: Path, parent_name: str) -> str:
    """BETA --trail: tells the agent where the earlier turns are on disk."""
    return (
        f"{TRAIL_MARKER}\n\n"
        f"This conversation's earlier turns are on disk in `{trail_dir}`. "
        f"Your parent turn is `{parent_name}`. Before answering, read its "
        "`prompt.md` and `response.md`; to go further back, follow "
        "`parent_id` in each turn's `meta.json` (turn dirs are named "
        "`NNNN-<agent>-<kind>`, NNNN = id). Read only; never write there.\n\n"
        "---\n\n"
    )


def _run_single(args, agent_name: str, role, prompt: str, sandbox: str,
                work_dir: Path, pin_sha: str | None, project: Path,
                dispatched: list[int]) -> int:
    adapter = REGISTRY[agent_name]
    conn = db.connect(paths.ledger_path(project))
    try:
        parent = None
        if args.parent is not None:
            parent = db.get(conn, args.parent)
            if parent is None:
                raise DispatchRefused(
                    f"--parent {args.parent}: no such turn in this project"
                )
            if getattr(args, "trail", False):
                parent_dir = meta.resolve_turn_dir(project, parent)
                if not (parent_dir / "response.md").is_file():
                    raise DispatchRefused(
                        f"--trail: parent {parent.id} has no response.md yet"
                    )

        binary, version = adapter.locate()

        warn_fn = getattr(adapter, "warnings", None)
        if warn_fn is not None:
            for warning in warn_fn(work_dir):
                print(f"xo: warning: {warning}", file=sys.stderr)

        # ---- Per-agent settings from the role (per-agent by design,
        # documented in roles.py): a profile applies only to an agent with
        # a profile mechanism; role model/effort keys are antigravity's.
        profile_path_fn = getattr(adapter, "profile_path", None)
        profile = args.profile or (
            role.profile if role is not None and profile_path_fn is not None else None
        )
        if not profile and profile_path_fn is not None:
            profile = config.defaults()["default_profiles"].get(agent_name)
        if profile:
            profile_file = profile_path_fn(profile)
            if not profile_file.is_file():
                raise DispatchRefused(
                    f"profile {profile!r} has no config at {profile_file}; "
                    "a missing profile fails open silently, so it is refused"
                )

        model, effort = _resolve_model_effort(adapter, agent_name, args, role)

        # What the record says ran vs what the command line carries: when
        # the operator picked no model, an adapter that can resolve its own
        # default (codex, from its config files) enriches the record. The
        # Spec below keeps the operator's values only -- build_command must
        # never see a model the operator did not pass.
        #
        # Known TOCTOU, accepted (review 44 #3): the config file can change
        # between this resolution and the vendor CLI reading it, making the
        # recorded model stale. The field is best-effort forensics by
        # declared design; closing the race is impossible from outside the
        # vendor, and a lock here would gate dispatch on record-keeping.
        #
        # Per field: codex's `-m` and `-c model_reasoning_effort` each
        # override only their own key, so a passed model with no passed
        # effort still runs the profile's effort, and the record says so.
        recorded_model, recorded_effort = model, effort
        if model is None or effort is None:
            resolve = getattr(adapter, "resolved_model", None)
            if resolve is not None:
                resolved_model, resolved_effort = resolve(profile)
                recorded_model = model or resolved_model
                recorded_effort = effort or resolved_effort

        # ---- Preflight passed. From here on, state is written.

        with db.transaction(conn):
            # The pinned worktree materializes INSIDE the same transaction
            # that commits the pending row: gc decides deletions under this
            # very lock, so it can never harvest a checkout whose turn is a
            # moment from existing. (ensure is idempotent; later agents in
            # a fan-out reuse in milliseconds.)
            if pin_sha is not None:
                dispatch_dir = worktree.ensure(project, work_dir, pin_sha)
            else:
                dispatch_dir = work_dir
            # Allocate against ledger AND disk: a deleted ledger must not mint
            # an id that already names a turn directory (that would put two
            # meta.json files on the same id -- the source of truth corrupting
            # itself). The immediate write lock serializes concurrent callers.
            turn_id = db.allocate_id(conn, project)
            turn_dir = paths.turn_dir(project, turn_id, agent_name, args.kind)
            prompt_path = turn_dir / "prompt.md"
            trail_dir = None
            if getattr(args, "trail", False):
                trail_dir = turn_dir.parent
                prompt = _trail_header(trail_dir, parent_dir.name) + prompt

            # Build the command BEFORE creating any directory, file, or row.
            # build_command can still refuse (a profile that vanished between
            # preflight and here, an adapter that rejects the Spec); a refusal
            # must leave nothing behind, so it has to happen before the writes.
            spec = Spec(
                agent=agent_name,
                kind=args.kind,
                sandbox=sandbox,
                work_dir=dispatch_dir,
                timeout=args.timeout,
                prompt_path=prompt_path,
                turn_dir=turn_dir,
                profile=profile,
                parent_id=args.parent,
                model=model,
                effort=effort,
                trail_dir=trail_dir,
                allow_cmds=getattr(args, "allow_cmd", None),
            )
            argv = adapter.build_command(spec, binary)
            # The launch-time shim check, run here on the whole argv so a
            # dispatch that could never launch (a work dir named `R&D` going
            # through codex.cmd) refuses before it is recorded, not after
            # (codex review, turn 72).
            try:
                spawn.check_shim_args([str(binary), *argv[1:]])
            except ValueError as exc:
                raise DispatchRefused(str(exc)) from exc

            turn = meta.Turn(
                id=turn_id,
                ts=meta.utc_now(),
                agent=agent_name,
                kind=args.kind,
                status="pending",
                sandbox=sandbox,
                turn_dir=meta.relative_turn_dir(project, turn_dir),
                agent_version=version,
                role=role.name if role is not None else None,
                profile=profile,
                parent_id=args.parent,
                branch=_git_line(dispatch_dir, "rev-parse", "--abbrev-ref", "HEAD"),
                sha=_git_line(dispatch_dir, "rev-parse", "HEAD"),
                parent_sha=parent.sha if parent else None,
                work_dir=str(dispatch_dir),
                model=recorded_model,
                effort=recorded_effort,
                author=_author(args),
                self_review=bool(getattr(args, "self_review", False)),
            )
            if args.sync:
                # A sync dispatch has no separate waiter -- this process is
                # it. Recording its identity keeps the orphan sweep honest:
                # without it, a long sync run older than the startup grace
                # would look ownerless and be marked orphaned mid-flight.
                turn.waiter_pid = os.getpid()
                try:
                    turn.waiter_start = liveness.creation_time(turn.waiter_pid)
                except liveness.ProbeFailed:
                    turn.waiter_start = None
            turn_dir.mkdir(parents=True, exist_ok=False)
            try:
                meta.write(turn_dir, turn)
                prompt_path.write_text(prompt, encoding="utf-8")
                if spec.model or spec.effort:
                    # The waiter rebuilds argv from disk, and meta.model may
                    # be a RECORDED value read from codex's own toml that was
                    # never passed. This file is the passed values only.
                    (turn_dir / PASSED_FLAGS).write_text(
                        json.dumps({"model": spec.model, "effort": spec.effort}),
                        encoding="utf-8")
                if spec.allow_cmds:  # BETA: the waiter rebuilds argv from disk
                    (turn_dir / "allow_cmds.json").write_text(
                        json.dumps(spec.allow_cmds), encoding="utf-8")
                if parent is not None:
                    _capture_diff(turn, dispatch_dir, turn_dir)
                db.write_row(conn, turn)
            except BaseException:
                # A write failed partway. Roll the directory back too, so a
                # failed dispatch never leaves a half-built turn dir for
                # reindex to trip over. The transaction handles the row.
                shutil.rmtree(turn_dir, ignore_errors=True)
                raise

        dispatched.append(turn.id)

        # ---- The turn is now committed as pending.
        if not args.sync:
            # Hand the dispatch to a detached waiter and return. If the
            # waiter cannot even be spawned, nothing owns the turn -- record
            # that as failed right now rather than leaving a pending row for
            # the orphan sweep to find later.
            #
            # Deliberately NO write after the spawn succeeds: the waiter is
            # the sole owner of the record from here on. A parent write
            # would race a fast waiter and could revert a finalized turn to
            # pending. The waiter records its own pid as its first act; the
            # sweep's startup grace covers that sliver.
            try:
                _spawn_waiter(project, turn_dir, args.timeout)
            except BaseException as exc:
                _finalize_failed(
                    conn, turn_dir, turn, f"could not launch waiter: {exc!r}"
                )
                print(f"turn {turn.id}: failed  ({turn.turn_dir})")
                print(f"xo: {exc!r}", file=sys.stderr)
                return 1
            print(f"turn {turn.id}: pending  ({turn.turn_dir})")
            print(f"xo: running in background; `xo wait {turn.id}` blocks until done")
            return 0

        # ---- Inline (--sync): the exact dispatch tail the waiter runs,
        # executed in this process. `execute` records the agent's identity
        # while it runs -- so a hard-killed sync dispatch leaves an agent
        # the sweep can identify and kill -- and finalizes on every path
        # out, including KeyboardInterrupt (which it re-raises).
        from . import waiter

        turn = waiter.execute(conn, turn_dir, turn, adapter, argv, args.timeout)
    finally:
        conn.close()

    print(f"turn {turn.id}: {turn.status}  ({turn.turn_dir})")
    return 0 if turn.status == "done" else 1


# Deliberately-unreaped waiters. The parent never waits on a detached child,
# and letting the Popen be garbage-collected while the child runs raises
# ResourceWarning. Holding the objects until interpreter exit is honest about
# the design: the child is meant to outlive us.
_DETACHED: list[subprocess.Popen] = []


def _spawn_waiter(project: Path, turn_dir: Path, timeout: int) -> int:
    """Launch the detached waiter for a committed turn; return its pid.

    python.exe is a real executable, so DETACHED_PROCESS is safe here (the
    shim hazard is about the AGENT, which the waiter spawns with
    CREATE_NO_WINDOW). Detaching from the console is the point: the waiter
    must survive the shell that ran `xo ask` closing.

    PYTHONPATH gets the package root prepended because the waiter starts as
    `-m xo.waiter` from an arbitrary cwd; everything else -- XO_HOME
    included -- rides the inherited environment. Waiter diagnostics land in
    `waiter.log` in the turn directory.
    """
    env = os.environ.copy()
    pkg_root = str(paths.repo_defaults())
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = pkg_root + (os.pathsep + existing if existing else "")
    argv = [
        sys.executable,
        "-m",
        "xo.waiter",
        "--project",
        str(project),
        "--turn-dir",
        str(turn_dir),
        "--timeout",
        str(timeout),
    ]
    log = open(turn_dir / "waiter.log", "wb")
    stdin = open(os.devnull, "rb")
    try:
        proc = subprocess.Popen(
            argv,
            cwd=str(project),
            stdin=stdin,
            stdout=log,
            stderr=log,
            env=env,
            creationflags=spawn.DETACHED_PROCESS,
        )
    finally:
        stdin.close()
        log.close()
    _DETACHED.append(proc)
    return proc.pid


def _finalize_failed(conn, turn_dir: Path, turn: meta.Turn, note: str) -> None:
    """Mark a committed-pending turn failed and record why.

    Used when something after the commit stops the run from finishing
    normally. The turn already exists; the job here is only to move it out of
    `pending` and leave a breadcrumb in stderr.log, so no dispatch that
    actually terminated is left looking live forever.
    """
    try:
        with open(Path(turn_dir) / "stderr.log", "a", encoding="utf-8") as handle:
            handle.write(f"\n[xo] {note}\n")
    except OSError:
        pass
    turn.status = "failed"
    meta.write(turn_dir, turn)
    db.upsert(conn, turn)
