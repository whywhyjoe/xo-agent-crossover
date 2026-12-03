"""`xo show <id>` -- print a turn's response, or its metadata with --meta."""

from __future__ import annotations

import sys
from pathlib import Path

from . import db, meta, paths


def run(args) -> int:
    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first", file=sys.stderr)
        return 1

    conn = db.connect(paths.ledger_path(project))
    try:
        turn = db.get(conn, args.id)
    finally:
        conn.close()
    if turn is None:
        print(f"xo: no turn {args.id} in this project", file=sys.stderr)
        return 1

    turn_dir = meta.resolve_turn_dir(project, turn)

    # The ledger is a rebuildable index and can be stale or corrupt; its
    # turn_dir is not to be trusted as a filesystem path. A row pointing at
    # `../../../leak` must not make `show` read outside the project state tree.
    turns_root = paths.turns_root(project).resolve()
    if turns_root not in turn_dir.parents:
        print(
            f"xo: turn {turn.id} has a turn_dir outside the project's turns "
            f"directory ({turn.turn_dir!r}); the ledger may be corrupt. "
            "Run `xo reindex`.",
            file=sys.stderr,
        )
        return 1

    # And confirm the directory it points at actually belongs to this turn,
    # so a rewritten row cannot redirect `show` at another turn's files.
    meta_file = turn_dir / meta.META_FILENAME
    if meta_file.is_file():
        on_disk = meta.read(turn_dir)
        if on_disk.id != turn.id or on_disk.turn_dir != turn.turn_dir:
            print(
                f"xo: turn {turn.id} disagrees with the meta.json at {turn_dir} "
                f"(found id {on_disk.id}); the ledger is stale. Run `xo reindex`.",
                file=sys.stderr,
            )
            return 1

    if args.meta:
        print(meta_file.read_text(encoding="utf-8"), end="")
        return 0

    response = turn_dir / "response.md"
    if not response.is_file():
        # Say why, not just that. The reason is on the record precisely so
        # this path does not have to send the reader to the turn directory
        # to guess which of raw.jsonl / stderr.log / waiter.log holds it.
        reason = f": {turn.error}" if turn.error else ""
        print(
            f"xo: turn {turn.id} is {turn.status} and has no response.md"
            f"{reason} (see {turn_dir})",
            file=sys.stderr,
        )
        return 1
    print(response.read_text(encoding="utf-8"), end="")
    return 0
