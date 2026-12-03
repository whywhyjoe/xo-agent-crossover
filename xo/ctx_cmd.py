"""`xo ctx <id> [--depth N]` -- assembled context for a follow-up turn.

Context is artifacts, never transcripts (DESIGN.md "Context assembly"):
the parent's `response.md`, plus `git diff <parent_sha>..<sha>` of the
dispatching repo, and nothing else at depth 1. `--depth` widens the
ancestor chain -- more parent responses, still exactly one diff (between
the immediate parent's commit and this turn's) -- and should stay rare:
token cost staying flat as rounds accumulate is the point.

Output goes to stdout, ready to paste into (or redirect toward) the next
request.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from . import db, meta, paths, spawn
from .tail_cmd import _checked_turn_dir

# A recorded sha is what `git rev-parse HEAD` printed at dispatch: exactly
# forty hex digits. Anything else from the (rebuildable, corruptible)
# ledger must not reach git's command line, where a crafted value like
# `--output=...` would become an option and write files.
_SHA = re.compile(r"^[0-9a-f]{40}$")


def _response_text(project: Path, turn: meta.Turn) -> str | None:
    turn_dir = _checked_turn_dir(project, turn)
    if turn_dir is None:
        return None
    response = turn_dir / "response.md"
    if not response.is_file():
        return None
    return response.read_text(encoding="utf-8", errors="replace")


def run(args) -> int:
    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first", file=sys.stderr)
        return 1
    if args.depth < 1:
        print("xo: --depth must be at least 1", file=sys.stderr)
        return 1

    conn = db.connect(paths.ledger_path(project))
    try:
        turn = db.get(conn, args.id)
        if turn is None:
            print(f"xo: no turn {args.id} in this project", file=sys.stderr)
            return 1
        if turn.parent_id is None:
            print(
                f"xo: turn {turn.id} has no parent; ctx assembles a "
                "follow-up's inheritance",
                file=sys.stderr,
            )
            return 1

        ancestors: list[meta.Turn] = []
        current = turn
        for _ in range(args.depth):
            if current.parent_id is None:
                break
            parent = db.get(conn, current.parent_id)
            if parent is None:
                print(
                    f"xo: turn {current.id} names parent {current.parent_id}, "
                    "which is not in the ledger; run `xo reindex`",
                    file=sys.stderr,
                )
                return 1
            ancestors.append(parent)
            current = parent
    finally:
        conn.close()

    complete = True
    for ancestor in ancestors:
        print(f"## turn {ancestor.id} ({ancestor.agent} {ancestor.kind}) response\n")
        text = _response_text(project, ancestor)
        if text is None:
            # Context without the parent's findings is not context; report
            # the gap in-band AND fail the command, so nothing downstream
            # dispatches a rebuttal against a hole.
            print(f"(turn {ancestor.id} has no readable response.md)\n")
            complete = False
        else:
            print(text.rstrip())
            print()

    # A diff captured at dispatch is the turn's actual inheritance and
    # always wins over a recomputation against a tree that has moved on.
    own_dir = _checked_turn_dir(project, turn)
    if own_dir is not None:
        captured = own_dir / "diff.patch"
        if captured.is_file():
            print(f"## diff {turn.parent_sha}..{turn.sha} (captured at dispatch)\n")
            print(
                captured.read_text(encoding="utf-8", errors="replace").rstrip()
                or "(empty diff)"
            )
            return 0 if complete else 1

    # The base is what the CHILD recorded at dispatch (parent_sha); the
    # parent row's sha is only a fallback -- the ledger is rebuildable and
    # the child's record is the one that named its own inheritance.
    base = turn.parent_sha or ancestors[0].sha
    print(f"## diff {base}..{turn.sha} (recomputed now -- no dispatch-time capture)\n")
    if not turn.work_dir or not Path(turn.work_dir).is_dir():
        print("(work_dir is gone; no diff available)")
        return 1
    if not base or not turn.sha:
        print("(one of the turns has no recorded commit; no diff available)")
        return 1
    if not (_SHA.fullmatch(base) and _SHA.fullmatch(turn.sha)):
        print(
            "(recorded shas are not valid commit ids; the ledger may be "
            "corrupt -- run `xo reindex`)"
        )
        return 1
    if base == turn.sha:
        print("(same commit on both turns: showing working tree + index vs "
              "HEAD; untracked files are not included, and this reflects "
              "the tree NOW, not at dispatch)\n")
        diff_args = ["diff", "HEAD"]
    else:
        diff_args = ["diff", f"{base}..{turn.sha}"]
    try:
        out = subprocess.run(
            [spawn.git_exe(), *diff_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=turn.work_dir,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
    except OSError as exc:
        print(f"(git diff failed: {exc})")
        return 1
    if out.returncode != 0:
        print(f"(git diff failed: {out.stderr.strip()})")
        return 1
    print(out.stdout.rstrip() or "(empty diff)")
    return 0 if complete else 1
