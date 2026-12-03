"""Path resolution: ~/.xo layout, project keys, turn directory naming.

No side effects beyond running `git rev-parse` to locate a project root.
Creating directories is init_cmd's job.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

from . import spawn

TURNS_DIRNAME = "turns"
PROJECTS_DIRNAME = "projects"

# A turn directory name is built from operator-supplied strings. They are path
# components, so treat them as hostile: anything that could climb out of the
# project directory or name a device is refused before it reaches the
# filesystem. Everything xo writes must stay under XO_HOME.
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}


def safe_component(value: str, label: str) -> str:
    """Validate one path component, or raise ValueError explaining why not."""
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be a non-empty string, got {value!r}")
    if value in (".", ".."):
        raise ValueError(f"{label} may not be {value!r}")
    if not _SAFE_COMPONENT.match(value):
        raise ValueError(
            f"{label} {value!r} is not a safe path component: use letters, "
            "digits, dot, dash and underscore, starting with a letter or digit"
        )
    if value.split(".")[0].lower() in _RESERVED_NAMES:
        raise ValueError(f"{label} {value!r} is a reserved Windows device name")
    return value


def xo_home() -> Path:
    """Root of all runtime state. XO_HOME overrides ~/.xo (tests rely on this)."""
    override = os.environ.get("XO_HOME")
    if override:
        return Path(override).expanduser().resolve()
    return (Path.home() / ".xo").resolve()


def repo_root(cwd: Path | None = None) -> Path | None:
    """Absolute path of the git worktree enclosing `cwd`, or None if outside one."""
    try:
        out = subprocess.run(
            [spawn.git_exe(), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            creationflags=spawn.CREATE_NO_WINDOW,
            cwd=str(cwd) if cwd else None,
        )
    except OSError:
        return None
    if out.returncode != 0:
        return None
    top = out.stdout.strip()
    return Path(top).resolve() if top else None


def project_root(cwd: Path | None = None, warn: bool = True) -> Path:
    """The path a project key is derived from: git toplevel, else cwd.

    Falling back to cwd is legal but noisy on purpose — two different cwds in
    one non-repo tree would otherwise silently get two ledgers.
    """
    root = repo_root(cwd)
    if root is not None:
        return root
    fallback = (cwd or Path.cwd()).resolve()
    if warn:
        print(
            f"xo: warning: not inside a git repository; keying on cwd {fallback}",
            file=sys.stderr,
        )
    return fallback


def key_for(path: Path) -> str:
    """`<folder-name>-<8 hex of sha1(abs path)>`."""
    resolved = Path(path).resolve()
    digest = hashlib.sha1(str(resolved).encode("utf-8")).hexdigest()[:8]
    return f"{resolved.name}-{digest}"


def project_key(cwd: Path | None = None, warn: bool = True) -> str:
    return key_for(project_root(cwd, warn=warn))


def project_dir(key: str | None = None, warn: bool = True) -> Path:
    return xo_home() / PROJECTS_DIRNAME / (key or project_key(warn=warn))


def ledger_path(project: Path) -> Path:
    return project / "ledger.db"


def turns_root(project: Path) -> Path:
    return project / TURNS_DIRNAME


def turn_dirname(turn_id: int, agent: str, kind: str) -> str:
    """`NNNN-<agent>-<kind>` — sorts chronologically, reads as a sentence.

    `agent` and `kind` are validated as path components: they reach here from
    the command line and must not be able to escape the project directory.
    """
    if isinstance(turn_id, bool) or not isinstance(turn_id, int) or turn_id < 1:
        raise ValueError(f"turn id must be a positive integer, got {turn_id!r}")
    safe_component(agent, "agent")
    safe_component(kind, "kind")
    return f"{turn_id:04d}-{agent}-{kind}"


def turn_dir(project: Path, turn_id: int, agent: str, kind: str) -> Path:
    return turns_root(project) / turn_dirname(turn_id, agent, kind)


def config_path() -> Path:
    return xo_home() / "config.json"


def templates_dir() -> Path:
    return xo_home() / "templates"


def roles_dir() -> Path:
    return xo_home() / "roles"


def repo_defaults() -> Path:
    """The installed source tree, which ships templates/ and roles/."""
    return Path(__file__).resolve().parent.parent
