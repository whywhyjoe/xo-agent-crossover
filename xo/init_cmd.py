"""`xo init` — create the ~/.xo layout and this project's ledger.

Idempotent by construction: every step is "create if absent". User copies of
templates and roles always win over the repo defaults, so re-running init
after editing one never clobbers the edit.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from . import config, db, paths

# The file init writes is the operator's copy of every default xo has, not a
# subset of them: a key absent from config.json is invisible, so `default_models`
# and the viewer settings used to be un-discoverable and un-editable without
# reading the source -- while the skill told the operator they lived here.
# config.BUILTIN stays the single definition; this adds only the file version.
DEFAULT_CONFIG = {"version": 1, **config.BUILTIN}


def _copy_defaults(src: Path, dst: Path) -> list[str]:
    """Copy *.md from a repo default dir, skipping any name already present."""
    dst.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    if not src.is_dir():
        return copied
    for item in sorted(src.glob("*.md")):
        target = dst / item.name
        if target.exists():
            continue
        shutil.copy2(item, target)
        copied.append(item.name)
    return copied


def run(argv_key: str | None = None) -> int:
    home = paths.xo_home()
    home.mkdir(parents=True, exist_ok=True)

    created: list[str] = []

    config = paths.config_path()
    if not config.exists():
        config.write_text(json.dumps(DEFAULT_CONFIG, indent=2) + "\n", encoding="utf-8")
        created.append("config.json")

    defaults = paths.repo_defaults()
    for name, dst in (
        ("templates", paths.templates_dir()),
        ("roles", paths.roles_dir()),
    ):
        existed = dst.is_dir()
        copied = _copy_defaults(defaults / name, dst)
        if not existed:
            created.append(f"{name}/")
        created.extend(f"{name}/{c}" for c in copied)

    key = argv_key or paths.project_key()
    project = paths.project_dir(key)
    turns = paths.turns_root(project)
    if not project.is_dir():
        created.append(f"projects/{key}/")
    turns.mkdir(parents=True, exist_ok=True)

    ledger = paths.ledger_path(project)
    if not ledger.exists():
        created.append(f"projects/{key}/ledger.db")
    db.connect(ledger).close()

    print(f"xo home:     {home}")
    print(f"project key: {key}")
    print(f"project dir: {project}")
    if created:
        print("created:     " + ", ".join(created))
    else:
        print("created:     nothing (already initialized)")
    return 0
