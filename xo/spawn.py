"""Process mechanics for dispatching agent CLIs on Windows.

Everything here was verified the hard way (see DESIGN.md "Dispatch on
Windows"): npm `.cmd` shims silently discard output under `DETACHED_PROCESS`,
`Popen.kill()` orphans their node children, PATH resolution can hand back a
broken install when two versions of one CLI share the PATH, and `shutil.which`
searches the current directory on a stock Windows box even when handed an
explicit absolute directory. This module is where those facts live so nothing
above it has to know them.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

# Verified safe for shim-backed CLIs; DETACHED_PROCESS is not (empty output,
# exit 0 -- a silent failure). Zero on non-Windows so tests can import this
# module anywhere.
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# For the background waiter ONLY. The waiter is python.exe -- a real
# executable, so the shim hazard above does not apply -- and detaching it from
# the console is what lets it outlive the shell that ran `xo ask`. Never pass
# this to an agent CLI.
DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0)

# After a timeout or interrupt we ask the OS to kill the tree, then wait this
# long for it to actually die. Bounded on purpose: a wait with no timeout
# after a kill that failed would hang the whole dispatch forever, which is the
# exact failure `--timeout` exists to prevent.
KILL_GRACE = 10.0


# cmd.exe's executable suffixes, for a machine with no PATHEXT set. Same
# list shutil uses, so dropping shutil.which below changes which programs
# resolve on such a machine not at all.
_DEFAULT_PATHEXT = ".COM;.EXE;.BAT;.CMD;.VBS;.JS;.WS;.MSC"


def _spellings(name: str) -> list[str]:
    """`name` and every PATHEXT spelling of it, in the order cmd.exe tries.

    A name that already carries an executable suffix (`codex.cmd`) is tried
    bare first, the way cmd.exe and `where.exe` both do. A name without one
    is only ever tried with a suffix appended, so a suffix-less data file
    sitting beside a real program can never be mistaken for it.
    """
    source = os.environ.get("PATHEXT") or _DEFAULT_PATHEXT
    exts = [ext.rstrip(".") for ext in source.split(os.pathsep) if ext]
    files = [name + ext for ext in exts]
    if any(name.upper().endswith(ext.upper()) for ext in exts):
        files.insert(0, name)
    return files


def candidates(name: str) -> list[Path]:
    """Every PATH resolution of `name`, in PATH order -- absolute entries only.

    Two things this deliberately does NOT do, both security-relevant on
    Windows:

    - It never searches the current directory. Opening an untrusted
      repository that ships a `codex.cmd` would otherwise run it.
    - It skips relative PATH entries (`.`, `bin`, ...), which resolve
      against cwd -- the same hole by another door.

    Both rules are enforced here rather than delegated to `shutil.which`,
    which cannot deliver either one. `which` prepends `os.curdir` to the
    search path whenever the Win32 `NeedCurrentDirectoryForExePath` says to
    -- and it does that even when the caller passes an explicit absolute
    `path=`, so passing one directory at a time does not contain it. That
    API answers "yes" unless `NoDefaultCurrentDirectoryInExePath` is set in
    the environment, which nothing on a stock Windows box sets. So the old
    per-directory `which` call searched cwd first for most operators, and
    the tests that said otherwise only passed because the shell they ran
    under happened to set that variable. Resolving PATHEXT by hand is the
    only way to make the guarantee unconditional.

    Callers still validate each candidate (typically with `--version`)
    because first-on-PATH is not the same as working: a broken install can
    shadow a good one.
    """
    found: list[Path] = []
    seen: set[str] = set()
    spellings = _spellings(name)
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if not entry:
            continue
        directory = Path(entry)
        if not directory.is_absolute():
            continue
        # PATH routinely repeats a directory; probing it twice would put the
        # same program in the list twice under two spellings of its path.
        key = os.path.normcase(str(directory))
        if key in seen:
            continue
        seen.add(key)
        for spelling in spellings:
            candidate = directory / spelling
            # is_file() and not exists(): a directory named `codex.exe` is
            # not a program, and neither is a broken symlink.
            if not candidate.is_file():
                continue
            resolved = candidate.resolve()
            if resolved not in found:
                found.append(resolved)
            # One program per directory, the first PATHEXT match -- exactly
            # what cmd.exe would launch from here.
            break
    return found


def resolve(name: str) -> Path | None:
    """First safe PATH resolution, or None. Existence only, not validity."""
    found = candidates(name)
    return found[0] if found else None


def system_directory() -> Path:
    r"""The Windows system directory (`C:\Windows\System32`), from the OS.

    Asked of kernel32 rather than read from `SystemRoot`, so an environment
    variable cannot point it elsewhere; the variable is only the fallback
    for a runtime without ctypes.
    """
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(1024)
        length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, 1024)
        if 0 < length < 1024:
            return Path(buffer.value)
    except (AttributeError, OSError):
        pass
    return Path(os.environ.get("SystemRoot") or r"C:\Windows") / "System32"


def system_exe(name: str) -> str:
    """Absolute path of a Windows system tool (`taskkill`, `tasklist`).

    Spawning one by bare name lets CreateProcess search the CURRENT
    DIRECTORY before System32 -- the hole `candidates()` closes for agent
    binaries, open again by another door: an untrusted repository shipping
    a `taskkill.exe` would run it on the first timeout. Never pass a bare
    system tool name to subprocess; pass this.
    """
    return str(system_directory() / f"{name}.exe")


def git_exe() -> str:
    """Absolute path of git, resolved with the same PATH discipline as
    agents -- never the current directory. Raises FileNotFoundError (an
    OSError, which every git call site already handles) when git is not
    on PATH, rather than letting CreateProcess go looking in cwd."""
    found = resolve("git")
    if found is None:
        raise FileNotFoundError("git not found on PATH")
    return str(found)


def kill_tree(pid: int) -> bool:
    """Kill a process and all its children. Returns whether taskkill succeeded.

    `Popen.kill()` on a `.cmd` shim kills the shim and orphans the node
    child, which keeps burning quota with nothing watching it. The return
    value matters: a caller that assumes the kill worked and then waits
    unbounded on a survivor hangs forever. taskkill itself is bounded by
    KILL_GRACE for the same reason -- a hung kill reported as False beats
    one that never returns, and the whole kill path must stay within a
    small multiple of that one constant.
    """
    try:
        completed = subprocess.run(
            [system_exe("taskkill"), "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=KILL_GRACE,
            creationflags=CREATE_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return completed.returncode == 0


@dataclass(frozen=True)
class Termination:
    """What actually happened when a running agent was told to die.

    Three verdicts, and the caller must record the one that is true:

    - `confirmed`: `taskkill /T /F` reported success AND the direct child
      then exited within the grace period without the fallback. Windows
      terminates asynchronously and descendants are not individually
      waited on, so this is the strongest claim available short of a Job
      Object: every process in the tree was told to die and the one we
      can watch did.
    - `process-only`: the direct child is gone but `taskkill` failed, so
      nothing vouches for its descendants. For a `.cmd` shim this is the
      case `kill_tree` exists to avoid -- the shim died and its node child
      may be burning quota with nothing watching. `direct_killed` says
      whether the `Popen.kill()` fallback is what ended it or it exited on
      its own in the meantime.
    - `survived`: the direct child is still running after every bounded
      attempt. Its pid is here so the record can keep it.
    """

    pid: int
    tree_killed: bool
    direct_killed: bool
    exited: bool

    @property
    def confirmed(self) -> bool:
        # Needing the fallback means the tree kill did not do its job,
        # whatever taskkill's exit code said; that is never "confirmed".
        return self.tree_killed and self.exited and not self.direct_killed

    @property
    def verdict(self) -> str:
        if self.confirmed:
            return "confirmed"
        if self.exited:
            return "process-only"
        return "survived"


def _wait_bounded(proc: subprocess.Popen, grace: float) -> bool:
    """Reap within `grace` seconds; True if the process exited."""
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        return False
    return True


def _terminate(proc: subprocess.Popen) -> Termination:
    """Kill the tree, then reap; every wait is bounded by KILL_GRACE.

    First choice is `taskkill /T /F`, then a bounded wait. If the process is
    still there, `Popen.kill()` is tried as a fallback and waited on again,
    bounded. That fallback is NOT equivalent to a tree kill -- on a shim it
    orphans the real agent -- so the result records which one worked, and
    the caller must not describe a fallback or a survivor as "killed".

    A survivor is a smaller problem than a dispatch that never returns,
    which is why nothing here waits unbounded (see KILL_GRACE); but it is a
    problem, and it is reported, never assumed dead.
    """
    tree_killed = kill_tree(proc.pid)
    exited = _wait_bounded(proc, KILL_GRACE)
    direct_killed = False
    if not exited:
        # poll() first: a child that died in the instant after the wait
        # must not be recorded as "killed directly" -- that would be
        # testimony about a kill that never happened.
        issued = False
        if proc.poll() is None:
            try:
                proc.kill()
                issued = True
            except OSError:
                issued = False
        exited = _wait_bounded(proc, KILL_GRACE)
        direct_killed = issued and exited
    return Termination(
        pid=proc.pid,
        tree_killed=tree_killed,
        direct_killed=direct_killed,
        exited=exited,
    )


# What cmd.exe acts on when an npm `.cmd` shim re-reads its arguments
# (`%*`). `subprocess.list2cmdline` quotes an argument only when it holds a
# space, and `%VAR%` expands even inside quotes -- so any of these in any
# argument would run as cmd.exe syntax OUTSIDE the agent's sandbox
# (`--model x&calc`, `--allow-cmd 'x|evil'`, a work dir named `R&D`).
# No argument xo builds needs them; refusing beats escaping, which differs
# between cmd.exe's two parsing passes.
SHIM_HAZARDS = frozenset("&|<>^%\r\n\x00")


def shim_hazard(value: str) -> str | None:
    """The cmd.exe metacharacters in `value`, as a readable string, or None."""
    found = sorted(set(value) & SHIM_HAZARDS)
    return " ".join(repr(c) for c in found) if found else None


def check_shim_args(argv: list[str]) -> None:
    """Raise ValueError when argv[0] is a .cmd/.bat shim and an argument
    carries cmd.exe syntax. The backstop under ask's preflight checks."""
    if Path(argv[0]).suffix.lower() not in (".cmd", ".bat"):
        return
    for arg in argv[1:]:
        hazard = shim_hazard(arg)
        if hazard:
            raise ValueError(
                f"argument {arg!r} contains {hazard}, which cmd.exe would run "
                f"as syntax through {Path(argv[0]).name}; refused"
            )


def launch(
    argv: list[str],
    cwd: Path,
    turn_dir: Path,
    stdin_path: Path | None,
    env: dict | None = None,
) -> subprocess.Popen:
    """Start one agent with the verified spawn discipline; return the process.

    stdout goes to `raw.jsonl`, stderr to `stderr.log`, both in the turn
    directory. stdin comes from `stdin_path` (the prompt -- Windows caps argv
    at 32767 chars, so prompts cannot ride the command line) or from NUL:
    agent CLIs expect a TTY, and an open interactive stdin makes some hang
    forever, burning quota silently. A file that hits EOF hangs nothing.

    The parent's copies of the handles are closed before returning -- the
    child holds its own -- so the caller gets a bare Popen it can wait on
    (`wait_and_reap`) or record the pid of first, which is why this exists
    separately from `run_sync`: the background waiter must write `agent_pid`
    to the record while the agent is still running.
    """
    check_shim_args(argv)
    turn_dir = Path(turn_dir)
    stdin_file = open(stdin_path if stdin_path else os.devnull, "rb")
    stdout_file = open(turn_dir / "raw.jsonl", "wb")
    stderr_file = open(turn_dir / "stderr.log", "wb")
    try:
        return subprocess.Popen(
            argv,
            cwd=str(cwd),
            stdin=stdin_file,
            stdout=stdout_file,
            stderr=stderr_file,
            env=env,
            creationflags=CREATE_NO_WINDOW,
        )
    finally:
        stdin_file.close()
        stdout_file.close()
        stderr_file.close()


def wait_and_reap(
    proc: subprocess.Popen, timeout: float
) -> tuple[int | None, bool, Termination | None]:
    """Wait for a launched agent. Returns (exit_code, timed_out, termination).

    On timeout the tree is killed (bounded) and `(None, True, termination)`
    is returned: the shim's own exit code after a forced kill is
    meaningless, and `termination` says whether the kill was confirmed --
    the caller records that, not an assumption. On any interrupt (Ctrl+C)
    the tree is killed the same way before the exception propagates, so an
    interrupted dispatch never leaves the hidden agent running unreported;
    the caller can `poll()` the process to see whether it is gone.
    """
    try:
        return proc.wait(timeout=timeout), False, None
    except subprocess.TimeoutExpired:
        return None, True, _terminate(proc)
    except BaseException:
        # KeyboardInterrupt, or anything else raised while we wait: kill
        # the tree before it propagates so the agent does not outlive the
        # dispatch that launched it.
        _terminate(proc)
        raise


def run_sync(
    argv: list[str],
    cwd: Path,
    turn_dir: Path,
    stdin_path: Path | None,
    timeout: float,
) -> tuple[int | None, bool, Termination | None]:
    """launch + wait_and_reap in one call, for the inline (--sync) path."""
    return wait_and_reap(launch(argv, cwd, turn_dir, stdin_path), timeout)
