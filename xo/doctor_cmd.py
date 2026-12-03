"""`xo doctor` -- is this machine ready to dispatch?

Resolves every registered agent by actually probing it (the same locate()
a dispatch would run -- first-on-PATH is not the same as working), checks
the codex role profiles exist as files (a missing profile fails open
silently in codex, which is why xo refuses to dispatch without it), and
checks the ~/.xo layout and this project's ledger, compares every
installed skill (Claude Code's, and Codex's when installed) against this
clone, and -- only when the operator opted into `xo-cowork` -- checks the
Cowork bridge that skill depends on (`xo cowork setup` builds it). This is
the command a setup guide points at instead of a checklist.

Health means "this machine can dispatch to SOMETHING": at least one agent
works, the layout and roles are sound, and the project ledger is valid.
SETUP.md promises that one agent CLI is enough, and this command keeps that
promise -- a recipient that is not installed is listed and marked optional,
never a failure, unless it was asked for by name (`--agent <name>`), in
which case it must be there. Every line carries one of four states:

    [ok]  fine
    [--]  optional and unavailable; nothing to fix unless you want it
    [!!]  required and failing; the detail says what to do
    [fx]  failing, and `xo doctor --fix` repairs it

Exit 0 when nothing is `[!!]` or `[fx]`; 1 otherwise.

`--fix` is the one exception to "doctor reports, it never treats": it creates
the codex role profiles the roles name. Those files used to be provisioned only
by a PowerShell one-liner in the xo-setup skill, which meant an install path
that copies skill files without executing them (the desktop app does exactly
that) left doctor red from the first run with nothing in the CLI to repair it.
Creating an empty, commented file is safe -- it pins no model, and an existing
file is never touched, so an operator's `model = ...` line cannot be lost.

The ledger is INSPECTED, never opened read-write: doctor must not be the
thing that creates a database, a journal, or a sidecar on a machine it is
only describing. See `db.connect_readonly`.
"""

from __future__ import annotations

import sqlite3
import subprocess

from . import cowork_cmd, db, paths, roles, skills_cmd, spawn
from .adapters import REGISTRY, codex
from .adapters.base import DispatchRefused

SHIPPED_ROLES = ("reviewer", "executor", "admin")

# The four line states. OK and OPTIONAL are healthy; FAIL and FIXABLE are not.
OK = "ok"
OPTIONAL = "--"
FAIL = "!!"
FIXABLE = "fx"

_LEGEND = (
    "  [ok] fine   [--] optional, not installed   [!!] fix this   "
    "[fx] `xo doctor --fix` repairs this"
)

_PROFILE_STUB = """# {profile} -- created by `xo doctor --fix`.
# Selected by the xo role of the same name. Empty on purpose: xo ships
# no model names. Set `model` (and `model_reasoning_effort`) here when
# you want one pinned.
"""


def profiles() -> tuple[str, ...]:
    """The codex profiles the roles actually name, in role order.

    Derived, not hardcoded: a literal tuple here silently checked the wrong
    file when a role's `profile:` key was edited, and never checked a role the
    operator added. A role that names no profile, or fails to parse, simply
    contributes nothing -- the roles section reports that separately.
    """
    found: list[str] = []
    for name in SHIPPED_ROLES:
        try:
            role = roles.load(name)
        except (roles.RoleError, ValueError):
            continue
        if role.profile and role.profile not in found:
            found.append(role.profile)
    return tuple(found)


def _codex_model_pins(report) -> None:
    """Advisory lines about what each codex profile xo uses will run.

    Models ship constantly and a pin ages silently: a role kept running
    gpt-5.6-terra, and one with no pin ran whatever Codex Desktop's picker
    last chose (both found 2026-10-09). The fix is one `model = "..."` line
    in the profile; this only says when it is due, judged by Codex's own
    model list, never by a list xo keeps. Never [!!]: an aged pin still runs.
    """
    from . import config as config_mod

    names = list(profiles())
    default = config_mod.defaults().get("default_profiles", {}).get(codex.NAME)
    if default and default not in names:
        names.append(default)
    catalog = codex.model_catalog()
    for profile in names:
        if not codex.profile_path(profile).is_file():
            continue  # reported above
        model = codex.profile_model(profile)
        if model is None:
            base, _ = codex.resolved_model(None)
            report(
                OPTIONAL,
                profile,
                "pins no model, so it runs whatever Codex Desktop last picked "
                f"(config.toml: {base or 'unset'}); pin one with "
                f'model = "<id>" in {codex.profile_path(profile).name}',
            )
            continue
        note = codex.model_age_note(model, catalog) if catalog else None
        if note:
            current = ", ".join(codex.current_models(catalog)) or "none listed"
            report(
                OPTIONAL,
                profile,
                f"pins {model}: {note}; current: {current}",
            )


def run(args) -> int:
    fix = getattr(args, "fix", False)
    wanted = getattr(args, "agent", None)
    wanted_host = getattr(args, "host", None)
    seen: set[str] = set()

    def report(state: str, label: str, detail: str) -> None:
        seen.add(state)
        print(f"  [{state}] {label:<22} {detail}")

    # Probe every agent first: whether a missing one is optional depends on
    # whether any other one works, and on what was asked for by name.
    available: dict[str, str] = {}
    missing: dict[str, str] = {}
    for name in sorted(REGISTRY):
        try:
            binary, version = REGISTRY[name].locate()
            available[name] = f"{version}  ({binary})"
        except DispatchRefused as exc:
            missing[name] = str(exc).splitlines()[0]

    print("agents")
    for name in sorted(REGISTRY):
        if name in available:
            report(OK, name, available[name])
        elif name == wanted:
            report(FAIL, name, f"{missing[name]} -- required by --agent {name}")
        elif not available and wanted is None:
            report(FAIL, name, missing[name])
        else:
            report(OPTIONAL, name, f"{missing[name]}  (optional)")
    if not available:
        report(
            FAIL,
            "any agent",
            "no agent CLI is usable; install at least one (SETUP.md, step 2)",
        )

    # Profiles matter when codex is in play: named outright, or installed
    # and therefore dispatchable -- even under `--agent claude`, a fixable
    # codex misconfiguration on a machine that has codex is still worth a
    # [fx], not a shrug. Only a codex-less machine gets [--].
    codex_in_play = wanted == codex.NAME or codex.NAME in available
    print("codex profiles")
    for profile in profiles():
        path = codex.profile_path(profile)
        if path.is_file():
            model = codex.profile_model(profile)
            report(OK, profile, f"{path}  ({model})" if model else str(path))
            continue
        if fix:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                # "x" so a file that appeared since the check is never
                # clobbered; the operator's pinned model outranks our stub.
                with open(path, "x", encoding="utf-8") as handle:
                    handle.write(_PROFILE_STUB.format(profile=profile))
                report(OK, profile, f"{path}  (created)")
            except FileExistsError:
                # The race "x" exists for: the file appeared between the
                # check and the write. Declining to clobber it IS the
                # desired end state -- the operator's pinned model survives
                # and the profile exists -- so it is [ok], not a failure.
                report(OK, profile, f"{path}  (already present)")
            except OSError as exc:
                report(FAIL, profile, f"{path}  -- could not create: {exc}")
            continue
        if codex_in_play:
            report(FIXABLE, profile, f"{path} missing -- `xo doctor --fix` creates it")
        else:
            report(OPTIONAL, profile, f"{path} missing  (optional: codex not in use)")
    if codex_in_play:
        _codex_model_pins(report)

    print("roles")
    for name in SHIPPED_ROLES:
        try:
            roles.load(name)
            report(OK, name, "parses")
        except (roles.RoleError, ValueError) as exc:
            report(FAIL, name, str(exc))

    # The installed skill is what the orchestrator actually reads; the repo
    # copy is only what it SHOULD read. A stale install describes a CLI this
    # clone no longer has -- the failure that sends an operator down a
    # procedure the code stopped supporting two commits ago. One section per
    # host, and the same rule as for agents: ONE complete, current
    # orchestrator install makes the machine usable. A host whose skills are
    # absent is [--] when some other host is complete (a Codex-only setup
    # is a setup, not a failure -- SETUP.md permits it and doctor used to
    # contradict it), and [!!] when nothing is installed anywhere. Once a
    # host's skill exists it must be current: stale is [!!], and a directory
    # xo did not write is [!!] on any host, because the cure (`--replace`, or
    # moving it) is the operator's decision, not a shrug.
    # An OPTIONAL skill the operator never opted into is out of scope: one
    # `[--]` line saying how to get it, and no bearing on health. Nagging
    # `[!!] not installed` about a skill xo deliberately does not install is
    # a red doctor with nothing to fix. Once installed it is in scope and
    # checked like any other, so an opt-in cannot rot.
    states: dict[str, dict[str, tuple[str, str]]] = {}
    declined: dict[str, list[str]] = {}
    for host in skills_cmd.HOSTS:
        states[host] = {}
        declined[host] = []
        for name in skills_cmd.routed_skills(host):
            if not skills_cmd.in_scope(name, host):
                declined[host].append(name)
                continue
            try:
                states[host][name] = skills_cmd.status(name, host)
            except skills_cmd.SkillError as exc:
                states[host][name] = ("unrenderable", f"cannot render: {exc}")
    # Only in-scope skills count: a declined optional one must not keep a
    # host from being a complete install.
    complete = {
        host
        for host, table in states.items()
        if table and all(state == skills_cmd.IN_SYNC for state, _ in table.values())
    }
    for host, table in states.items():
        print(f"skills ({host})")
        reinstall = "xo install-skills" + ("" if host == "claude" else f" --target {host}")
        for name in declined[host]:
            report(OPTIONAL, name, f"optional; not installed ({reinstall} --with {name})")
        for name, (state, detail) in table.items():
            if state == skills_cmd.IN_SYNC:
                report(OK, name, detail)
            elif state == skills_cmd.FOREIGN or state == "unrenderable":
                report(FAIL, name, detail)
            elif state == skills_cmd.MISSING and host == wanted_host:
                # `--host` is to skills what `--agent` is to agents: "I use
                # this one, hold it to [!!]" -- another host being complete
                # is no comfort to an orchestrator with no skill.
                report(FAIL, name, f"{state} -- required by --host {host}; run `{reinstall}`")
            elif state == skills_cmd.MISSING and complete - {host}:
                report(OPTIONAL, name, f"{state}  (optional: `{reinstall}` installs it)")
            elif state == skills_cmd.MISSING:
                report(FAIL, name, f"{state} -- run `{reinstall}` (no orchestrator has a complete install)")
            else:
                report(FAIL, name, f"{state} -- run `{reinstall}`")

    print("layout")
    home = paths.xo_home()
    report(OK if home.is_dir() else FAIL, "xo home", str(home))
    config = paths.config_path()
    report(OK if config.is_file() else FAIL, "config.json", str(config))
    # Probe git by RUNNING it, same discipline as agent locate(): a broken
    # install resolving on PATH is exactly what a which() check misses.
    try:
        probe = subprocess.run(
            [spawn.git_exe(), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
        git_ok = probe.returncode == 0 and probe.stdout.strip()
        report(OK if git_ok else FAIL, "git", probe.stdout.strip() or "probe failed")
    except (OSError, subprocess.TimeoutExpired) as exc:
        report(FAIL, "git", str(exc))

    print("project")
    project = paths.project_dir()
    ledger = paths.ledger_path(project)
    if not project.is_dir():
        report(FAIL, "ledger", f"{project} -- run `xo init`")
    elif not ledger.is_file():
        # A read-write connect would CREATE it; doctor reports, it never treats.
        report(FAIL, "ledger", f"{ledger} missing -- run `xo init` or `xo reindex`")
    else:
        try:
            conn = db.connect_readonly(ledger)
            try:
                added = db.missing_added_columns(conn)
                if not added:
                    db.check_schema(conn)
                    pending = len(db.by_status(conn, "pending"))
            finally:
                conn.close()
            if added:
                # Doctor never writes; the next xo command that opens the
                # ledger adds the columns in place (db.ensure_schema).
                report(OK, "ledger", f"{project}  (gains column(s) "
                       f"{', '.join(added)} on the next xo command)")
            else:
                report(OK, "ledger", f"{project}  ({pending} pending)")
        except db.LedgerError as exc:
            report(FAIL, "ledger", str(exc))
        except sqlite3.Error as exc:
            # "unable to open database file", "file is not a database", a
            # locked file -- operator-fixable conditions, reported as a line
            # like every other finding, never as a traceback.
            report(
                FAIL,
                "ledger",
                f"{ledger} -- {exc}; if it cannot be repaired, delete it and "
                "run `xo reindex` (meta.json is the record; the ledger is an "
                "index)",
            )

    # Only when the operator opted into the Cowork bridge. An install that
    # never asked for `xo-cowork` has no dispatcher, no scheduled task and
    # no anchor repo, and five lines saying so would be five lines of noise
    # about a feature they declined -- the same rule the optional skill
    # itself follows.
    if skills_cmd.in_scope("xo-cowork", "claude"):
        print("cowork")
        missing = cowork_cmd.missing_dirs()
        if fix and missing:
            # An entry that cannot be created -- `inbox` is a file, the
            # directory is not writable -- is a line per entry, and the
            # other three are still created.
            _, layout_errors = cowork_cmd.ensure_layout()
            for directory, error in layout_errors:
                report(FAIL, "layout", f"{directory}: {error}")
            broken = {str(directory) for directory, _ in layout_errors}
            # What is still missing AND was not just reported as unusable:
            # one entry deserves one line, not a [!!] and an [fx].
            missing = [d for d in cowork_cmd.missing_dirs() if str(d) not in broken]
        if missing:
            report(
                FIXABLE,
                "layout",
                f"{cowork_cmd.cowork_dir()} -- missing "
                + ", ".join(p.name for p in missing),
            )
        else:
            report(
                OK,
                "layout",
                f"{cowork_cmd.cowork_dir()}  ({', '.join(cowork_cmd.LAYOUT)})",
            )

        # Byte comparison against the clone's template, for the same reason
        # skills are compared against a rendering: a dispatcher that fell
        # behind a pull runs the protocol the skill no longer describes.
        try:
            state = cowork_cmd.dispatcher_state()
            if fix and state != "current":
                state = cowork_cmd.ensure_dispatcher()
            if state in ("current", "created", "updated"):
                report(OK, "dispatcher", f"{cowork_cmd.dispatcher_path()}  ({state})")
            else:
                report(
                    FIXABLE,
                    "dispatcher",
                    f"{cowork_cmd.dispatcher_path()} {state} from "
                    f"{cowork_cmd.dispatcher_template()} -- `xo doctor --fix`",
                )
        except cowork_cmd.CoworkError as exc:
            report(FAIL, "dispatcher", str(exc))

        # Never repaired here: registering a task that will execute job
        # files is a grant `xo cowork setup` makes in front of the operator,
        # not something doctor does on the way past.
        #
        # A task by the right name is not proof of a working bridge: the
        # check reads the registered action out of `/xml` (machine-readable
        # where `/query`'s table is localized) and requires it to name THIS
        # dispatcher, then that its settings are the registered definition's
        # (`cowork_cmd.task_problems`: battery, no wake, no console window,
        # no 72-hour limit, a logon trigger). Trigger timings are
        # deliberately NOT checked: their shape varies by Windows build.
        state, detail = cowork_cmd.task_state()
        if state == "ok":
            report(
                OK,
                "scheduled task",
                f'"{cowork_cmd.TASK_NAME}"  (at logon and every '
                f"{cowork_cmd.TASK_INTERVAL_MINUTES} minutes)",
            )
        elif state == "outdated":
            report(
                FAIL,
                "scheduled task",
                f'"{cowork_cmd.TASK_NAME}" is out of date: {detail} '
                "-- run `xo cowork setup`",
            )
        elif state == "wrong":
            report(
                FAIL,
                "scheduled task",
                f'"{cowork_cmd.TASK_NAME}" registered but runs {detail} '
                "-- run `xo cowork setup`",
            )
        else:
            report(
                FAIL,
                "scheduled task",
                f'"{cowork_cmd.TASK_NAME}" not registered -- run `xo cowork setup`',
            )

        # Optional on purpose, and never unhealthy: the operator may have
        # quit it from the tray, and the task brings it back by itself.
        # By the process the heartbeat names, not only its age: a killed
        # dispatcher leaves a fresh-looking file behind.
        status = cowork_cmd.dispatcher_status()
        identity = cowork_cmd.heartbeat_identity()
        if status == "alive" and identity:
            report(OK, "heartbeat", f"dispatcher running, pid {identity[0]} (tray icon)")
        elif status != "dead":
            age = cowork_cmd.heartbeat_age() or 0.0
            report(OK, "heartbeat", f"{age:.0f}s old -- dispatcher running")
        else:
            report(
                OPTIONAL,
                "heartbeat",
                "dispatcher not running; Start -> xo dispatcher, or wait for "
                f"the task (at logon, every {cowork_cmd.TASK_INTERVAL_MINUTES} min)",
            )
        if cowork_cmd.paused_path().exists():
            report(
                OPTIONAL,
                "paused",
                "paused from the tray: jobs stay queued -- Resume from the "
                f"tray icon, or delete {cowork_cmd.paused_path()}",
            )

        scratch = cowork_cmd.scratch_dir()
        if fix and not cowork_cmd.scratch_ready(scratch):
            ok, detail = cowork_cmd.ensure_scratch()
            report(OK if ok else FAIL, "scratch", detail)
        elif cowork_cmd.scratch_ready(scratch):
            report(OK, "scratch", f"{scratch}  ({cowork_cmd.scratch_key()})")
        else:
            report(
                FIXABLE,
                "scratch",
                f"{scratch} is not a git repo -- `xo doctor --fix` or "
                "`xo cowork setup`",
            )

    healthy = not (seen & {FAIL, FIXABLE})
    if seen - {OK}:
        print(_LEGEND)
    if healthy:
        tail = ""
        if OPTIONAL in seen:
            tail = " (the [--] lines need nothing unless you dispatch to them)"
        print(f"healthy{tail}")
        return 0
    if FAIL in seen and FIXABLE in seen:
        print(
            "NOT healthy -- fix the [!!] lines above; "
            "`xo doctor --fix` repairs the [fx] lines"
        )
    elif FIXABLE in seen:
        print("NOT healthy -- run `xo doctor --fix` to repair the [fx] lines above")
    else:
        print("NOT healthy -- fix the [!!] lines above")
    return 1
