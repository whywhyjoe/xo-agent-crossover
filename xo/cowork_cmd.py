r"""`xo cowork setup` -- provision the Cowork bridge on this machine.

Cowork has no Windows shell: its `device_bash` runs in an isolated Linux
VM and computer use grants terminals click-only. So the `xo-cowork` skill
(`extras/cowork/SKILL.md`) drives the xo CLI through files instead --
Claude drops a `.cmd` job into `<xo home>/cowork/inbox/`, a PowerShell
dispatcher running on the Windows side executes it, and the stdout plus
exit code land in `outbox/`. That dispatcher is a tray app (no console
window: it is launched through `conhost --headless`), started by a
Scheduled Task ("xo dispatcher", at logon and every 15 minutes as a safety
net) and by hand from a Start Menu shortcut of the same name.

Until now every piece of that was set up by hand from lines pasted out of
the skill, against one machine's hardcoded paths. This command does it
per machine instead, idempotently:

    <xo home>/cowork/inbox/      jobs in
    <xo home>/cowork/outbox/     results out
    <xo home>/cowork/requests/   prompt files
    <xo home>/cowork/bin/        dispatcher.ps1, copied from the clone,
                                 and task.xml, the task definition
    <xo home>/cowork/heartbeat.txt   rewritten every ~10 s while it runs
    <scratch>/                   the anchor repo for repo-less questions

`dispatcher.ps1` is a copy, not a generated file: the template lives in
the clone at `extras/cowork/dispatcher.ps1` and is reviewed there. A copy
whose bytes differ from the template is overwritten (`updated`), which is
what makes a `git pull` reach the dispatcher. The Start Menu `.lnk` comes
from a second reviewed script, `extras/cowork/make-shortcut.ps1`, run
with `-File` and an argv list: paths are arguments, never text pasted
into a `-Command` string a `$(...)` or an apostrophe could break out of.

Every launch is built as an argv list ONCE. `--no-task` prints
`subprocess.list2cmdline` of those same lists, so the pasteable line is
what the command would have run rather than a second rendering of it.

**The task is registered from XML** (`schtasks /create /xml`), because
`schtasks`' switches cannot say what it needs: two triggers (at logon,
and every 15 minutes), allowed on battery, never waking the machine, and
no 72-hour run limit (the schema default, which would kill a dispatcher
that no longer idles out). The action inside it -- conhost, then
PowerShell, then the dispatcher -- is built with `list2cmdline` like every
other command line here.

**The scratch anchor.** A plain cross-model question ("what does codex
think of X?") has no project, but the codex CLI refuses to run outside a
git directory. So xo keeps one: a local-only repo with a single empty
commit, whose only job is to be a trusted directory. "Provisioned" means
that commit resolves (`git rev-parse --verify HEAD`), not that a `.git`
exists -- an init whose commit failed for want of a git identity leaves
one behind, and codex still refuses to run there. Its path is the
`cowork_scratch` config key (default `C:\dev\scratch`, fixed like the
clone's path so every machine files scratch turns under the same slug), and
its ledger slug -- what the turns are filed under -- is
`paths.key_for(that path)`.

**This is the only config write xo makes**, and only under `--scratch`:
xo reads `config.json`, the operator owns it. The write merges into the
existing object so nothing else in the file is lost.

**What this command does NOT do is silent.** Registering a Scheduled Task
that will execute job files xo did not write is a real grant of shell
access on the operator's machine (see the Non-goals exception in
DESIGN.md), so it happens in a terminal the operator ran, one line per
item, and `--no-task` prints the task commands for them to run themselves
instead.

Nothing here raises on a failed process: a `schtasks` that returns
non-zero is printed as its own line and turns the exit code into 1, so
the operator sees every other item's state in the same run.
"""

from __future__ import annotations

import getpass
import json
import ntpath
import os
import re
import subprocess
import time
from pathlib import Path
from xml.etree import ElementTree
from xml.sax.saxutils import escape

from . import config, liveness, paths, skills_cmd, spawn

# The four subdirectories the dispatcher and the skill agree on.
LAYOUT = ("inbox", "outbox", "requests", "bin")

DISPATCHER_NAME = "dispatcher.ps1"

# A `.lnk` is a COM object and there is no stdlib way to write one, so the
# shortcut is made by a reviewed script in the clone, run with `-File` and
# an argv list -- never a `-Command` string built out of machine paths.
SHORTCUT_NAME = "make-shortcut.ps1"

# The task definition `schtasks /create /xml` reads, written beside the
# dispatcher on every registration.
TASK_XML_NAME = "task.xml"

TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"

# The safety-net trigger. The dispatcher no longer exits on its own, and
# the task's MultipleInstancesPolicy (IgnoreNew) makes a trigger a no-op
# while the task's own instance runs -- so this only matters after a crash,
# a Quit from the tray, or a dispatcher started from the Start Menu.
TASK_INTERVAL_MINUTES = 15

# The Scheduled Task and the Start Menu shortcut share this name on
# purpose: the skill tells the operator to click Start -> "xo dispatcher"
# when the heartbeat is stale, and doctor names the same string.
TASK_NAME = "xo dispatcher"

# The dispatcher rewrites the heartbeat every ~10 s idle (~1 s during a
# job). Anything older than this is "not running right now".
HEARTBEAT_FRESH = 30.0

# How long setup waits for a running dispatcher to honour stop.txt before
# starting the new one. It finishes a running job first, so a long job can
# outlast this; the new one then starts at the task's next check.
STOP_WAIT = 20.0

# How long setup waits, after `schtasks /run`, for the new dispatcher's
# heartbeat. Loading Windows Forms takes a couple of seconds.
START_WAIT = 20.0

# Bounded like every other process xo spawns: a hung schtasks must not
# hang the setup command.
PROCESS_TIMEOUT = 120.0


class CoworkError(Exception):
    """A step that could not be carried out. The message is operator-facing."""


# --- paths -----------------------------------------------------------------


def cowork_dir() -> Path:
    return paths.xo_home() / "cowork"


def layout_dirs() -> tuple[Path, ...]:
    base = cowork_dir()
    return tuple(base / name for name in LAYOUT)


def dispatcher_template() -> Path:
    """The reviewed source of `dispatcher.ps1`, in the clone.

    Every reader goes through this one function so tests can point it at a
    fake template and never depend on the repo copy.
    """
    return paths.repo_defaults() / "extras" / "cowork" / DISPATCHER_NAME


def shortcut_script() -> Path:
    """The reviewed PowerShell that writes the `.lnk`, in the clone."""
    return paths.repo_defaults() / "extras" / "cowork" / SHORTCUT_NAME


def dispatcher_path() -> Path:
    return cowork_dir() / "bin" / DISPATCHER_NAME


def heartbeat_path() -> Path:
    return cowork_dir() / "heartbeat.txt"


def stop_path() -> Path:
    return cowork_dir() / "stop.txt"


def paused_path() -> Path:
    """Present while the operator has paused the dispatcher from the tray."""
    return cowork_dir() / "paused.txt"


def task_xml_path() -> Path:
    return cowork_dir() / "bin" / TASK_XML_NAME


def scratch_dir() -> Path:
    """The configured anchor repo (`cowork_scratch`), as a path."""
    return Path(config.defaults()["cowork_scratch"])


def scratch_key() -> str:
    """The ledger slug the scratch turns are filed under."""
    return paths.key_for(scratch_dir())


def powershell_exe() -> str:
    r"""Absolute path of Windows PowerShell, from the system directory.

    Never the bare name: `CreateProcess` searches the current directory
    first, and a task registered against a bare `powershell` would resolve
    wherever it happens to run (see `spawn.system_exe`).
    """
    return str(spawn.system_directory() / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def conhost_exe() -> str:
    """Absolute path of conhost.exe. `conhost --headless <program>` gives the
    program a console that is never shown -- the only way to start a
    console program from the task without a window flashing up, while
    still in the operator's session (which the tray icon needs)."""
    return str(spawn.system_directory() / "conhost.exe")


def shortcut_path() -> Path:
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / f"{TASK_NAME}.lnk"


# --- process helper --------------------------------------------------------


def _run(argv: list[str], cwd: Path | None = None) -> tuple[int | None, str]:
    """Run one process; never raise. Returns (exit code or None, message).

    Everything this module spawns goes through here, which is also the one
    seam the tests patch -- a suite that registered a Scheduled Task would
    be a suite that changed the machine it ran on.
    """
    try:
        done = subprocess.run(
            argv,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            # schtasks and powershell write the Windows code page, not
            # UTF-8, and the task XML's paths are compared against ours --
            # so the locale decoding stays. `replace` keeps an unmapped
            # byte from killing the reader thread and leaving stdout None.
            errors="replace",
            timeout=PROCESS_TIMEOUT,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, str(exc)
    message = (done.stderr or "").strip() or (done.stdout or "").strip()
    return done.returncode, message


# --- the repairable pieces (shared with `xo doctor --fix`) -----------------


def missing_dirs() -> list[Path]:
    return [d for d in layout_dirs() if not d.is_dir()]


def ensure_layout() -> tuple[list[Path], list[tuple[Path, str]]]:
    """Create whatever of the four directories is missing.

    Returns (created, errors). One unusable entry -- an `inbox` that is a
    file, a directory the operator has no rights to -- is a line, not a
    traceback, and never stops the other three from being created.
    """
    created: list[Path] = []
    errors: list[tuple[Path, str]] = []
    for directory in missing_dirs():
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            errors.append((directory, str(exc)))
            continue
        created.append(directory)
    return created, errors


def template_bytes() -> bytes:
    template = dispatcher_template()
    try:
        return template.read_bytes()
    except OSError as exc:
        raise CoworkError(f"{template} could not be read: {exc}") from exc


def dispatcher_state() -> str:
    """`current`, `missing` or `differs` -- byte comparison, not a timestamp."""
    wanted = template_bytes()
    target = dispatcher_path()
    try:
        return "current" if target.read_bytes() == wanted else "differs"
    except OSError:
        return "missing"


def ensure_dispatcher() -> str:
    """Copy the template into place when it is missing or stale.

    Returns `current`, `created` or `updated`. Overwriting is safe by
    construction: this file is a copy of a reviewed source, never
    something the operator edits in place (the skill says so, and
    `xo doctor` reports a difference).
    """
    state = dispatcher_state()
    if state == "current":
        return "current"
    target = dispatcher_path()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(template_bytes())
    except OSError as exc:
        raise CoworkError(f"{target} could not be written: {exc}") from exc
    return "created" if state == "missing" else "updated"


def scratch_ready(path: Path | None = None) -> bool:
    """True only when the anchor repo has a commit to be anchored to.

    Not "there is a `.git`": `git init` succeeds and the empty commit then
    fails (no `user.email`, most often), leaving a directory that looks
    provisioned and that the codex CLI still refuses to run in. Readiness
    is what codex actually needs -- a resolvable HEAD.
    """
    path = path or scratch_dir()
    if not path.joinpath(".git").is_dir():
        return False
    try:
        git = spawn.git_exe()
    except OSError:
        return False
    code, _ = _run([git, "rev-parse", "--verify", "HEAD"], cwd=path)
    return code == 0


def ensure_scratch() -> tuple[bool, str]:
    """Make sure the anchor repo exists. Returns (ok, detail).

    `git init` then one empty commit: the commit is the point. A repo with
    no commits is still "not inside a trusted directory" as far as the
    codex CLI is concerned, which is the whole reason this exists.

    A failed commit leaves the directory in place on purpose: the next run
    finds the `.git` already there and retries only the commit -- the step
    the operator just unblocked by setting a git identity.
    """
    path = scratch_dir()
    if scratch_ready(path):
        return True, f"{path}  ({scratch_key()})"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return False, f"{path} could not be created: {exc}"
    try:
        git = spawn.git_exe()
    except OSError as exc:
        return False, f"{path} -- {exc}"
    if not path.joinpath(".git").is_dir():
        code, message = _run([git, "init", "-b", "main"], cwd=path)
        if code != 0:
            return False, f"{path} -- init failed: {message}"
    code, message = _run(
        [git, "commit", "--allow-empty", "-m", "scratch anchor"], cwd=path
    )
    if code != 0:
        return False, (
            f"{path} -- commit failed: {message} -- set user.name and "
            "user.email, then re-run (the repo stays; only the commit is "
            "retried)"
        )
    return True, f"{path}  (created; {scratch_key()})"


def heartbeat_age() -> float | None:
    """Seconds since the dispatcher last wrote, or None if it never has."""
    try:
        return max(0.0, time.time() - heartbeat_path().stat().st_mtime)
    except OSError:
        return None


def task_query_command() -> list[str]:
    """`schtasks /query ... /xml` -- the machine-readable form.

    `/query` without `/xml` prints a localized table whose "Task To Run"
    column is not parseable across display languages; the XML is the same
    everywhere.
    """
    return [spawn.system_exe("schtasks"), "/query", "/tn", TASK_NAME, "/xml"]


def _task_root(xml: str) -> ElementTree.Element | None:
    """The parsed task, or None. `schtasks /xml` declares UTF-16 while `_run`
    hands back decoded text, so the declaration is dropped before parsing."""
    text = xml.lstrip()
    if text.startswith("<?xml"):
        text = text.split("?>", 1)[-1]
    try:
        return ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None


def task_action_in(xml: str) -> str:
    """The `<Command> <Arguments>` of a registered task, for a message."""
    command = arguments = ""
    root = _task_root(xml)
    if root is None:
        return " ".join(xml.split())[:200]
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag == "Command" and node.text:
            command = node.text.strip()
        elif tag == "Arguments" and node.text:
            arguments = node.text.strip()
    return f"{command} {arguments}".strip() or " ".join(xml.split())[:200]


def task_battery_restricted(xml: str) -> bool:
    """True when the task will not start, or will be stopped, on battery.

    Task Scheduler's schema defaults BOTH settings to true, so a missing
    element counts as restricted -- only an explicit `false` in each is
    allowed. Unreadable XML counts as restricted too: re-applying the
    setting is harmless, and trusting a task nobody could read is not.
    """
    root = _task_root(xml)
    if root is None:
        return True
    values: dict[str, str] = {}
    for node in root.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if tag in ("DisallowStartIfOnBatteries", "StopIfGoingOnBatteries"):
            values[tag] = (node.text or "").strip().lower()
    return not (
        values.get("DisallowStartIfOnBatteries") == "false"
        and values.get("StopIfGoingOnBatteries") == "false"
    )


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(node: ElementTree.Element, name: str) -> str:
    for child in node.iter():
        if child is not node and _local(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def _enabled(node: ElementTree.Element) -> bool:
    """A trigger's own <Enabled>, which the schema defaults to true."""
    for child in node:
        if _local(child.tag) == "Enabled" and child.text:
            return child.text.strip().lower() != "false"
    return True


def task_problems(xml: str) -> list[str]:
    """What is wrong with a registered task that does run THIS dispatcher.

    Each entry is a short phrase for a message; an empty list is a task as
    `task_definition` registers it:
    - exactly one action, and it is the generated one -- the same conhost
      and the same argument string, compared whole (case-insensitively),
      so a dispatcher path appearing somewhere in a different command line
      is not mistaken for the real thing
    - an enabled logon trigger and an enabled time trigger repeating every
      TASK_INTERVAL_MINUTES (read from the XML elements, which Task
      Scheduler returns as registered, not localized)
    - the task itself enabled, and the power and run-limit settings
    """
    root = _task_root(xml)
    if root is None:
        return ["unreadable"]
    values: dict[str, str] = {}
    for node in root.iter():
        if node.text and node.text.strip():
            values.setdefault(_local(node.tag), node.text.strip())
    # The task's own <Settings><Enabled>, never a trigger's: `values` holds
    # whichever came first in document order, which is not the same thing.
    enabled = "true"
    for node in root.iter():
        if _local(node.tag) == "Settings":
            for child in node:
                if _local(child.tag) == "Enabled" and child.text:
                    enabled = child.text.strip()
    problems: list[str] = []
    if task_battery_restricted(xml):
        problems.append("only on AC power")
    if values.get("WakeToRun", "false").lower() == "true":
        problems.append("wakes the machine")

    if enabled.lower() == "false":
        problems.append("disabled")
    # The direct children of <Actions>, so a ComHandler or SendEmail beside
    # the right Exec is not missed by looking only for Exec elements.
    actions = [n for n in root.iter() if _local(n.tag) == "Actions"]
    children = [c for n in actions for c in n]
    if len(children) != 1 or _local(children[0].tag) != "Exec":
        problems.append("runs more than one action")
    execs = [c for c in children if _local(c.tag) == "Exec"]
    command = _child_text(execs[0], "Command") if execs else ""
    arguments = _child_text(execs[0], "Arguments") if execs else ""
    if ntpath.basename(command).lower() != "conhost.exe" or "--headless" not in arguments:
        problems.append("shows a console window")
    elif (
        ntpath.normcase(command) != ntpath.normcase(conhost_exe())
        or arguments.lower() != subprocess.list2cmdline(launch_arguments()).lower()
    ):
        problems.append("runs a different command line")

    # Absent means the schema default, 72 hours: a dispatcher that no
    # longer idles out would be killed every third day.
    if values.get("ExecutionTimeLimit", "PT72H").upper() != "PT0S":
        problems.append("stopped after 72 hours")
    triggers = [n for n in root.iter() if _local(n.tag) in ("LogonTrigger", "TimeTrigger")]
    if not any(_local(t.tag) == "LogonTrigger" and _enabled(t) for t in triggers):
        problems.append("not started at logon")
    interval = f"PT{TASK_INTERVAL_MINUTES}M"
    if not any(
        _local(t.tag) == "TimeTrigger" and _enabled(t)
        and _child_text(t, "Interval").upper() == interval
        for t in triggers
    ):
        problems.append(f"no {TASK_INTERVAL_MINUTES}-minute check")
    return problems


def task_state() -> tuple[str, str]:
    """`ok`, `outdated`, `wrong` or `missing`, plus a detail for the message.

    A task by the right name is not the right task: an install whose xo
    home moved leaves one behind that runs someone else's dispatcher and
    every job file silently goes nowhere. So the check is that the
    registered action names THIS dispatcher -- and then that its settings
    are the ones `task_definition` registers (`task_problems`): allowed on
    battery (an unplugged laptop otherwise never starts it), no wake timer,
    no console window, no 72-hour limit, a logon trigger.
    """
    code, message = _run(task_query_command())
    if code != 0:
        return "missing", message
    # Compared against the PARSED action, not the raw XML: a path holding
    # `&` or `<` is escaped in the XML text and would never match there.
    action = task_action_in(message)
    if str(dispatcher_path()).lower() not in action.lower():
        return "wrong", action
    problems = task_problems(message)
    if problems:
        return "outdated", ", ".join(problems)
    return "ok", ""


def heartbeat_identity() -> tuple[int, int] | None:
    """(pid, creation FILETIME) from the heartbeat, or None.

    None when there is no heartbeat, or when it was written by a pre-tray
    dispatcher, which recorded only the time.
    """
    try:
        text = heartbeat_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = re.search(r"pid=(\d+)\s+start=(\d+)", text)
    return (int(found[1]), int(found[2])) if found else None


# One hour in FILETIME ticks (100 ns). The dispatcher gets its creation
# time from .NET's Process.StartTime, a LOCAL DateTime converted back with
# ToFileTimeUtc(); for a process started inside the repeated hour when
# daylight saving ends, that round trip is ambiguous and can land exactly
# one hour off. Accepting that one offset costs nothing real: a recycled
# pid would also have to be created exactly an hour apart to the tick.
_DST_TICKS = 36_000_000_000


def same_start(recorded: int, actual: int | None) -> bool:
    return actual is not None and (actual == recorded or abs(actual - recorded) == _DST_TICKS)


def dispatcher_status() -> str:
    """`alive`, `dead` or `unknown`: is a dispatcher running right now?

    Decided by the process the heartbeat names -- pid AND creation time, so
    neither a heartbeat file a killed dispatcher left behind nor a recycled
    pid passes for a live one. Only when the heartbeat carries no identity
    (a pre-tray dispatcher) or the probe fails does its age decide, and
    then the answer is `unknown` rather than a guess dressed as fact.
    """
    if not heartbeat_path().exists():
        return "dead"
    identity = heartbeat_identity()
    if identity is not None:
        try:
            return "alive" if same_start(identity[1], liveness.creation_time(identity[0])) else "dead"
        except liveness.ProbeFailed:
            pass
    age = heartbeat_age()
    return "unknown" if age is not None and age < HEARTBEAT_FRESH else "dead"


def clear_stale_stop() -> bool:
    """Remove a stop.txt nobody is left to honour. True if one was removed.

    A dispatcher that dies after a stop was requested leaves the request
    behind, and the NEXT dispatcher would read it and exit at once.
    """
    try:
        stop_path().unlink()
        return True
    except OSError:
        return False


def stop_running_dispatcher() -> bool | None:
    """Ask a running dispatcher to exit, so the one about to start is new.

    A running dispatcher keeps executing the script it loaded, whatever
    setup just copied over it -- and while it holds the mutex, a fresh
    start steps aside at once. So when setup changed anything, the old one
    is stopped through the same stop.txt a Cowork session would use.

    None: nothing was running (and any stop.txt is cleared). True: it
    exited. False: it is alive and busy -- still refreshing its heartbeat
    after STOP_WAIT, almost always because it is finishing a job; stop.txt
    stays, so it exits after that job.
    """
    if dispatcher_status() == "dead":
        clear_stale_stop()
        return None
    identity = heartbeat_identity()
    try:
        before = heartbeat_path().stat().st_mtime
        stop_path().write_text("xo cowork setup: restart\n", encoding="utf-8")
    except OSError:
        return False
    end = time.monotonic() + STOP_WAIT
    while time.monotonic() < end:
        # The dispatcher deletes its heartbeat as it exits; a named process
        # that has gone is as good an answer.
        if not heartbeat_path().exists() or (
            identity is not None and dispatcher_status() == "dead"
        ):
            # ...and then releases the mutex; give it a moment to do so.
            time.sleep(1.0)
            clear_stale_stop()
            return True
        time.sleep(0.5)
    try:
        advanced = heartbeat_path().stat().st_mtime > before
    except OSError:
        advanced = False
    if advanced:
        return False
    # Nothing refreshed the heartbeat in STOP_WAIT: nobody was there.
    clear_stale_stop()
    return None


def verify_started(previous: tuple[int, int] | None) -> int | None:
    """After `schtasks /run`: the pid of a NEW live dispatcher, or None.

    `/run` succeeding only means Task Scheduler accepted the request; a
    dispatcher that then finds the mutex held, or fails to start, exits
    without a word. So success is a fresh heartbeat naming a live process
    that is not the one that was there before.
    """
    end = time.monotonic() + START_WAIT
    while time.monotonic() < end:
        identity = heartbeat_identity()
        if identity is not None and identity != previous and dispatcher_status() == "alive":
            return identity[0]
        time.sleep(0.5)
    return None


# --- the config write ------------------------------------------------------


def write_scratch_key(value: str) -> Path:
    """Merge `cowork_scratch` into config.json, preserving every other key.

    The only write xo makes to the operator's config, and only under an
    explicit `--scratch`. A file that is missing, empty or not a JSON
    object is replaced by one holding just this key -- anything else would
    mean guessing what the unreadable text meant.
    """
    path = paths.config_path()
    data: dict = {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data = raw
    except (OSError, json.JSONDecodeError):
        data = {}
    target = Path(value).expanduser()
    if not target.is_absolute():
        target = (Path.cwd() / target).resolve()
    data["cowork_scratch"] = str(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


# --- the setup commands the operator may want to run by hand ---------------


def dispatcher_args() -> list[str]:
    """The PowerShell arguments that start the dispatcher, as an argv tail.

    `-STA` because the tray icon and its menu are Windows Forms, which
    want a single-threaded apartment (5.1's default, stated anyway)."""
    return [
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-STA",
        "-File",
        str(dispatcher_path()),
    ]


def launch_arguments() -> list[str]:
    """conhost's arguments: headless, then PowerShell and its own arguments.

    The one launch shared by the task's action and the Start Menu shortcut,
    so both start the same windowless tray dispatcher."""
    return ["--headless", powershell_exe(), *dispatcher_args()]


def task_user() -> str:
    r"""`DOMAIN\user` for the principal and the logon trigger.

    Named explicitly: a logon trigger with no user means ANY user's logon,
    which only an administrator may register."""
    user = os.environ.get("USERNAME") or getpass.getuser()
    domain = os.environ.get("USERDOMAIN")
    return f"{domain}\\{user}" if domain else user


def task_definition() -> str:
    """The Task Scheduler XML for the "xo dispatcher" task.

    Every setting that matters is stated rather than left to a default:
    - battery: allowed to start and to keep running (defaults: neither)
    - WakeToRun false: it never wakes a sleeping machine; a trigger that
      falls due during sleep is simply skipped (StartWhenAvailable false)
    - ExecutionTimeLimit PT0S: no limit (default 72 hours)
    - IgnoreNew: a trigger while the dispatcher runs launches nothing
    - InteractiveToken: runs in the operator's session, so the tray icon
      has a desktop to appear on, and only while they are logged on
    """
    user = escape(task_user())
    arguments = escape(subprocess.list2cmdline(launch_arguments()))
    text = f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="{TASK_NS}">
  <RegistrationInfo>
    <Description>xo Cowork dispatcher (tray icon): runs the job files Cowork drops in {escape(str(cowork_dir() / "inbox"))}. Registered by xo cowork setup.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
    </LogonTrigger>
    <TimeTrigger>
      <Enabled>true</Enabled>
      <StartBoundary>2000-01-01T00:00:00</StartBoundary>
      <Repetition>
        <Interval>PT{TASK_INTERVAL_MINUTES}M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(conhost_exe())}</Command>
      <Arguments>{arguments}</Arguments>
    </Exec>
  </Actions>
</Task>
"""
    return text.replace("\n", "\r\n")


def write_task_xml() -> Path:
    """Write `task_definition` where `task_command` reads it from.

    UTF-16 with a BOM, matching the declaration: the encoding `schtasks
    /xml` itself emits and reliably reads back."""
    path = task_xml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(task_definition().encode("utf-16"))
    return path


def task_command() -> list[str]:
    """`schtasks /create /xml ...` for the "xo dispatcher" task.

    `/f` replaces a task of the same name, which is how an outdated or
    misdirected one is fixed. A running instance of the old definition is
    not stopped by it -- `stop_running_dispatcher` does that.
    """
    return [
        spawn.system_exe("schtasks"),
        "/create",
        "/tn",
        TASK_NAME,
        "/xml",
        str(task_xml_path()),
        "/f",
    ]


def task_run_command() -> list[str]:
    return [spawn.system_exe("schtasks"), "/run", "/tn", TASK_NAME]


def shortcut_command() -> list[str]:
    """`powershell -File make-shortcut.ps1 ...` for the Start Menu `.lnk`.

    An argv list, run through `subprocess`, which quotes each element by
    the same rules `CommandLineToArgvW` unquotes them by. Never a
    `-Command` string with paths interpolated into it: a path holding
    `$(...)` is command substitution to PowerShell and one apostrophe ends
    a quoted string early -- the operator's own `APPDATA` was enough to
    execute arbitrary code as themselves.
    """
    return [
        powershell_exe(),
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(shortcut_script()),
        "-LinkPath",
        str(shortcut_path()),
        "-Target",
        conhost_exe(),
        "-Arguments",
        subprocess.list2cmdline(launch_arguments()),
        "-WorkingDirectory",
        str(Path.home()),
    ]


def shortcut_current() -> bool:
    """True when the `.lnk` exists and starts the dispatcher as setup would.

    A shortcut stores its arguments as UTF-16LE in the file, so finding the
    exact argument string there is a stdlib check that needs no COM -- and
    catches a shortcut from before the tray (a minimized PowerShell).
    """
    try:
        data = shortcut_path().read_bytes()
    except OSError:
        return False
    wanted = subprocess.list2cmdline(launch_arguments()).encode("utf-16-le")
    return wanted in data


# --- the command -----------------------------------------------------------


def run(args) -> int:
    # Imported here, not at module scope: doctor imports THIS module for
    # the repair functions above, so the markers can only travel the other
    # way lazily.
    from .doctor_cmd import FAIL, OK, OPTIONAL

    failed = False

    def report(state: str, label: str, detail: str) -> None:
        print(f"  [{state}] {label:<22} {detail}")

    print("cowork setup")

    scratch_flag = getattr(args, "scratch", None)
    if scratch_flag:
        # Before anything reads the key, so the rest of this run provisions
        # the path the operator just chose.
        try:
            written = write_scratch_key(scratch_flag)
            report(OK, "config", f"cowork_scratch = {scratch_dir()}  ({written})")
        except OSError as exc:
            failed = True
            report(FAIL, "config", f"{paths.config_path()} could not be written: {exc}")

    created, layout_errors = ensure_layout()
    for directory, error in layout_errors:
        failed = True
        report(FAIL, "layout", f"{directory}: {error}")
    if created:
        report(OK, "layout", f"{cowork_dir()}  (created {', '.join(p.name for p in created)})")
    elif not layout_errors:
        report(OK, "layout", f"{cowork_dir()}  (current: {', '.join(LAYOUT)})")

    dispatcher_changed = False
    try:
        state = ensure_dispatcher()
        dispatcher_changed = state == "updated"
        report(OK, "dispatcher", f"{dispatcher_path()}  ({state})")
    except CoworkError as exc:
        failed = True
        report(FAIL, "dispatcher", str(exc))

    ok, detail = ensure_scratch()
    report(OK if ok else FAIL, "scratch", detail)
    failed = failed or not ok

    schedule = f"at logon and every {TASK_INTERVAL_MINUTES} minutes"

    if getattr(args, "no_task", False):
        # `list2cmdline` of the SAME argv the branch below would run: the
        # printed line is what the code would have done, not a second
        # rendering of it that could drift or mis-quote. The XML those
        # commands read is written either way -- it is a file under the xo
        # home, not a change to the machine.
        try:
            write_task_xml()
        except OSError as exc:
            failed = True
            report(FAIL, "scheduled task", f"{task_xml_path()} could not be written: {exc}")
        report(
            OPTIONAL,
            "scheduled task",
            "--no-task: run these yourself (PowerShell), after Quit from the "
            "tray if a dispatcher is running:",
        )
        create = subprocess.list2cmdline(task_command())
        print(f"      {create}; {subprocess.list2cmdline(task_run_command())}")
        print(f"      {subprocess.list2cmdline(shortcut_command())}")
    else:
        state, detail = task_state()
        registered = False
        if state == "ok":
            report(OK, "scheduled task", f'"{TASK_NAME}"  (current; {schedule})')
        else:
            code, message = None, ""
            try:
                write_task_xml()
                code, message = _run(task_command())
            except OSError as exc:
                message = f"{task_xml_path()} could not be written: {exc}"
            if code == 0:
                registered = True
                was = f"; was: {detail}" if state == "outdated" else ""
                report(OK, "scheduled task", f'"{TASK_NAME}"  ({schedule}{was})')
                if state == "wrong":
                    report(OPTIONAL, "scheduled task", f"replaced a task that ran {detail}")
            else:
                failed = True
                report(FAIL, "scheduled task", message or f"exit {code}")

        # Start it when anything changed, or when nothing is running. A
        # running dispatcher is still executing the script it loaded, so it
        # is stopped first -- otherwise the fresh start would find the
        # mutex held and step aside, leaving the old code in charge.
        status = dispatcher_status()
        if state == "ok" or registered:
            if registered or dispatcher_changed or status == "dead":
                previous = heartbeat_identity()
                stopped = stop_running_dispatcher()
                if stopped is False:
                    report(
                        OPTIONAL,
                        "dispatcher started",
                        "the running dispatcher is finishing a job; it exits after "
                        f"it and the task starts the new one within {TASK_INTERVAL_MINUTES} "
                        "minutes (or Start -> xo dispatcher)",
                    )
                else:
                    if stopped:
                        report(OK, "restart", "stopped the previous dispatcher")
                    start, start_message = _run(task_run_command())
                    if start != 0:
                        failed = True
                        report(FAIL, "dispatcher started", start_message or f"exit {start}")
                    else:
                        new_pid = verify_started(previous)
                        if new_pid is not None:
                            report(OK, "dispatcher started", f"pid {new_pid} (tray icon)")
                        else:
                            failed = True
                            report(
                                FAIL,
                                "dispatcher started",
                                "the task ran but no new dispatcher heartbeat appeared within "
                                f"{START_WAIT:.0f}s -- see {cowork_dir() / 'dispatcher.log'}",
                            )
            else:
                identity = heartbeat_identity()
                detail = f"pid {identity[0]}" if identity and status == "alive" else "heartbeat fresh"
                report(OK, "dispatcher running", detail)

        # Idempotent by check, not by re-running: a second setup over a
        # provisioned bridge should launch nothing but the two queries.
        if shortcut_current():
            report(OK, "start menu", f"{shortcut_path()}  (current)")
        else:
            was = shortcut_path().is_file()
            code, message = _run(shortcut_command())
            if code == 0:
                report(OK, "start menu", f"{shortcut_path()}{'  (updated)' if was else ''}")
            else:
                failed = True
                report(FAIL, "start menu", message or f"exit {code}")

    # The rendered skill carries this machine's values (home, xo home,
    # scratch path and slug), so a setup that changed any of them leaves a
    # stale skill behind unless it re-renders.
    if skills_cmd.in_scope("xo-cowork", "claude"):
        try:
            warnings = skills_cmd.install("xo-cowork", "claude")
            build = skills_cmd.build_id("xo-cowork", "claude")
            report(OK, "skill", f"re-rendered (build {build})")
            for warning in warnings:
                report(OPTIONAL, "skill", warning)
        except skills_cmd.SkillError as exc:
            failed = True
            report(FAIL, "skill", str(exc))
    else:
        report(
            OPTIONAL,
            "skill",
            "xo-cowork not installed -- `xo install-skills --with xo-cowork`",
        )

    if failed:
        print("cowork setup did not complete -- fix the [!!] lines above and re-run")
        return 1
    print("cowork ready -- `xo doctor` reports the bridge under `cowork`")
    return 0
