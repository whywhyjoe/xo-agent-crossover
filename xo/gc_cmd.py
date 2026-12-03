"""`xo gc [--days N]` -- remove stale pinned worktrees.

Worktrees are infrastructure; turn directories are the record. gc removes
only `wt/<sha>` checkouts that are old enough AND not referenced by any
pending turn, then asks git to prune its bookkeeping. It never touches
`turns/` or the ledger -- there is nothing to collect there, ever.

Two disciplines, both post-review:

- **Pending state comes from meta.json, the record of truth** -- never
  from the rebuildable index, which can be stale, deleted, or empty. A
  missing or invalid record set refuses the whole run; gc must not
  create a ledger as a side effect of reading one.
- **Each deletion decides under the ledger's write lock**, the same
  BEGIN IMMEDIATE a dispatch holds while it materializes a worktree and
  commits its pending row -- so gc can never harvest a checkout whose
  turn is a moment from existing. Protection is by path ANCESTRY, not
  equality: a pending turn running anywhere below a worktree protects it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import db, paths, spawn, worktree


def _age_days(path: Path) -> float:
    try:
        return (time.time() - path.stat().st_mtime) / 86400.0
    except OSError:
        return 0.0


def _pending_paths(project: Path) -> set[str]:
    """Normalized work_dirs of every pending turn, from meta.json."""
    return {
        os.path.normcase(str(Path(t.work_dir).resolve()))
        for t in db.load_turns(project)
        if t.status == "pending" and t.work_dir
    }


def _protected(candidate: Path, pending: set[str]) -> bool:
    root = os.path.normcase(str(candidate.resolve()))
    for pending_dir in pending:
        if pending_dir == root or pending_dir.startswith(root + os.sep):
            return True
    return False


def run(args) -> int:
    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first", file=sys.stderr)
        return 1

    root = worktree.wt_root(project)
    if not root.is_dir():
        print("no worktrees")
        return 0

    ledger = paths.ledger_path(project)
    if not ledger.is_file():
        print(
            "xo: this project has no ledger.db; run `xo reindex` first -- "
            "gc will not create one",
            file=sys.stderr,
        )
        return 1

    conn = db.connect(ledger)
    try:
        removed = kept = 0
        for candidate in sorted(root.iterdir()):
            if not candidate.is_dir():
                continue
            age = _age_days(candidate)
            if age < args.days:
                print(f"kept {candidate.name}: {age:.1f} days old (< {args.days})")
                kept += 1
                continue

            with db.transaction(conn):
                try:
                    pending = _pending_paths(project)
                except db.LedgerError as exc:
                    print(f"xo: {exc}", file=sys.stderr)
                    print("xo: gc refuses to guess; nothing removed", file=sys.stderr)
                    return 1
                if _protected(candidate, pending):
                    print(f"kept {candidate.name}: a pending turn runs there")
                    kept += 1
                    continue
                repo = worktree.repo_of(candidate)
                try:
                    shutil.rmtree(candidate)
                except OSError as exc:
                    print(f"xo: could not remove {candidate}: {exc}", file=sys.stderr)
                    kept += 1
                    continue
            if repo is not None and repo.is_dir():
                # Best effort: clear git's stale bookkeeping for the
                # removed checkout so a future ensure of the same sha is
                # not refused by a phantom registration.
                try:
                    subprocess.run(
                        [spawn.git_exe(), "worktree", "prune"],
                        capture_output=True,
                        cwd=str(repo),
                        creationflags=spawn.CREATE_NO_WINDOW,
                    )
                except OSError:
                    pass
            print(f"removed {candidate.name}")
            removed += 1

        print(f"gc: removed {removed}, kept {kept}")
        return 0
    finally:
        conn.close()
