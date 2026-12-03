"""`xo reindex` — rebuild ledger.db from turns/*/meta.json.

This is the command that makes "meta.json is the truth" a fact rather than a
claim: deleting the database and running this must lose nothing.
"""

from __future__ import annotations

from . import db, paths


def run() -> int:
    project = paths.project_dir()
    if not project.is_dir():
        print(f"xo: no project at {project}; run `xo init` first")
        return 1
    count = db.reindex(project)
    print(f"reindexed {count} turn(s) from {paths.turns_root(project)}")
    return 0
