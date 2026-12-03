"""Detached worktrees for pinned dispatches (DESIGN.md "Worktree discipline").

A pinned turn runs against `~/.xo/projects/<key>/wt/<sha>` — a detached
checkout of exactly that commit — instead of the live tree. Two reviewers
on one round get the same SHA, so disagreement is about the code, not
about what they were looking at; and a write-granted agent (agy with
--add-dir, an executor) mutates a copy that doesn't matter.

Worktrees are infrastructure, not record: they live outside `turns/`, are
reused when present, and `xo gc` may remove them. The one thing xo writes
near the project is git's own worktree bookkeeping under `.git/worktrees/`
— git plumbing, invisible to `git status`, pruned on gc.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from . import spawn
from .adapters.base import DispatchRefused

# A pin is hex only, 4..40 chars, before it goes anywhere near a git
# command line: anything else could parse as an option or a refname trick.
_PIN = re.compile(r"^[0-9a-f]{4,40}$")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")

WT_DIRNAME = "wt"


def _git(repo: Path, *argv: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [spawn.git_exe(), *argv],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(repo),
            creationflags=spawn.CREATE_NO_WINDOW,
        )
    except OSError as exc:
        raise DispatchRefused(f"cannot run git: {exc}") from exc


def resolve_pin(repo: Path, pin: str) -> str:
    """The full 40-hex sha the pin names in `repo`, or DispatchRefused."""
    pin = (pin or "").strip().lower()
    if not _PIN.fullmatch(pin):
        raise DispatchRefused(
            f"--pin {pin!r} is not a commit id prefix (hex, 4-40 chars); "
            "pins are shas, not refs"
        )
    out = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{pin}^{{commit}}")
    if out.returncode != 0:
        raise DispatchRefused(
            f"--pin {pin!r} does not name a commit in {repo}: "
            f"{out.stderr.strip() or 'rev-parse failed'}"
        )
    sha = out.stdout.strip()
    if not _FULL_SHA.fullmatch(sha):
        raise DispatchRefused(f"--pin resolved to {sha!r}, which is not a sha")
    return sha


def wt_root(project: Path) -> Path:
    return Path(project) / WT_DIRNAME


def head_of(worktree: Path) -> str | None:
    out = _git(worktree, "rev-parse", "HEAD")
    line = out.stdout.strip()
    return line if out.returncode == 0 and line else None


def _is_clean(worktree: Path) -> bool:
    out = _git(worktree, "status", "--porcelain")
    return out.returncode == 0 and not out.stdout.strip()


def ensure(project: Path, repo: Path, sha: str) -> Path:
    """The worktree for `sha`, created from `repo` if absent, reused if not.

    Reuse is verified, not assumed: an existing directory must be a CLEAN
    checkout of exactly that sha, or the dispatch is refused for the
    operator to inspect — a reviewer silently reading a contaminated or
    wrong tree is the exact failure worktrees exist to prevent. Reuse also
    bumps the directory's mtime, so gc's age gate sees recent use.

    A create that fails because git still remembers a manually deleted
    checkout at this path is retried once after `git worktree prune`.
    """
    if not _FULL_SHA.fullmatch(sha):
        raise DispatchRefused(f"worktree sha {sha!r} is not a full commit id")
    path = wt_root(project) / sha
    if path.is_dir():
        if head_of(path) != sha:
            raise DispatchRefused(
                f"worktree {path} exists but is not at {sha}; inspect it and "
                "remove it (or run `xo gc`)"
            )
        if not _is_clean(path):
            raise DispatchRefused(
                f"worktree {path} has local modifications; a pinned dispatch "
                "must see the pristine commit -- inspect it, or remove it "
                "and re-dispatch"
            )
        try:
            os.utime(path)
        except OSError:
            pass
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    out = _git(repo, "worktree", "add", "--detach", str(path), sha)
    if out.returncode != 0 and not path.is_dir():
        # git may still have bookkeeping for a checkout that was deleted
        # from disk without `worktree remove`; prune and try once more.
        _git(repo, "worktree", "prune")
        out = _git(repo, "worktree", "add", "--detach", str(path), sha)
    if out.returncode != 0:
        # A concurrent dispatch may have won the race; a now-valid tree is
        # exactly what we wanted.
        if path.is_dir() and head_of(path) == sha:
            return path
        raise DispatchRefused(
            f"could not create worktree at {path}: "
            f"{out.stderr.strip() or 'git worktree add failed'}"
        )
    return path


def repo_of(worktree: Path) -> Path | None:
    """The main repository a worktree belongs to, from its .git pointer.

    A linked worktree's `.git` is a FILE reading
    `gitdir: <repo>/.git/worktrees/<name>`; walking three parents up from
    that target lands on the repo root.
    """
    pointer = Path(worktree) / ".git"
    if not pointer.is_file():
        return None
    try:
        text = pointer.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text.startswith("gitdir:"):
        return None
    gitdir = Path(text[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        # worktree.useRelativePaths writes the pointer relative to the
        # worktree directory.
        gitdir = (Path(worktree) / gitdir).resolve()
    # <repo>/.git/worktrees/<name> -> <repo>
    if gitdir.parent.name != "worktrees" or gitdir.parent.parent.name != ".git":
        return None
    return gitdir.parent.parent.parent
