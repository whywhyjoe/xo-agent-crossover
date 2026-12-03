"""The Turn record and its on-disk form.

`meta.json` is the truth; `ledger.db` is a rebuildable index of it. Every
column the database has, this file has, in the same order — FIELDS below is
the single definition both modules read, so the two cannot drift.

`turn_dir` is stored relative to the project directory (e.g.
`turns/0001-codex-note`) so a ~/.xo tree stays valid if it is moved or if
XO_HOME points somewhere else. Use `resolve_turn_dir` to get an absolute path.

It is *indexed*, never corrected. Because the path is relative, moving the
tree does not invalidate it -- so the only way it can disagree with the
directory it sits in is a rename or an edit, which is exactly when a loud
failure beats a quiet repair. `db.load_turns` refuses the mismatch.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

META_FILENAME = "meta.json"

STATUSES = ("pending", "done", "failed", "timeout", "orphaned")
SANDBOXES = ("read-only", "workspace-write", "danger-full-access")
KINDS = (
    "plan_request",
    "plan",
    "review_request",
    "review",
    "rebuttal",
    "followup",
    "note",
)


def utc_now() -> str:
    """ISO 8601 UTC, second precision, explicit Z."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace(
        "+00:00", "Z"
    )


@dataclass
class Turn:
    """One exchange with one agent. Field order matches the ledger DDL."""

    id: int
    ts: str
    agent: str
    kind: str
    status: str
    sandbox: str
    turn_dir: str
    agent_version: str | None = None
    role: str | None = None
    profile: str | None = None
    parent_id: int | None = None
    branch: str | None = None
    sha: str | None = None
    parent_sha: str | None = None
    work_dir: str | None = None
    session_id: str | None = None
    exit_code: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    waiter_pid: int | None = None
    agent_pid: int | None = None
    # Process identity, not just pids: Windows recycles pids, so a kill or a
    # liveness verdict keyed on pid alone can hit an unrelated process. Each
    # pid is stored with its creation time (FILETIME ticks) taken while the
    # process was provably ours; equality of (pid, creation time) is the
    # identity check.
    waiter_start: int | None = None
    agent_start: int | None = None
    # Model selection as dispatched (role- or flag-supplied), for agents
    # that take it as flags. Recorded because the waiter rebuilds the
    # command from this file, and because "which model actually ran" is
    # exactly the kind of forensics the row exists for. Enriched where the
    # truth is knowable: codex's config-resolved default at dispatch, the
    # vendor-reported model at finalize (fill-only -- a dispatched value is
    # never overwritten).
    model: str | None = None
    effort: str | None = None
    # Who wrote the prompt (`xo ask --from`, XO_AUTHOR, or the CLAUDECODE
    # marker). The other half of the exchange's identity: model says who
    # answered, author says who asked. None means unrecorded.
    author: str | None = None
    # Why a turn ended the way it did, in words. Set for every non-`done`
    # outcome: the agent's own error text, or xo's reading of it. Recorded
    # because the reason used to exist only as a line printed into
    # waiter.log -- a file nothing documents -- so `xo show` on a failed
    # turn could say only "no response.md" and the operator was sent to
    # stderr.log, which on that path is frequently empty.
    error: str | None = None
    # Whether the operator authorised a same-vendor round (`xo ask
    # --self-review`, codex asking codex). Recorded so a ledger can tell an
    # authorised self-review from an unattributed accident later (claude
    # review of turn 9, 2026-09-04). None: predates the field.
    self_review: bool | None = None
    # The part of `input_tokens` that was served FROM the prompt cache
    # (cache READS). `input_tokens` still means the total submitted, so
    # every record written before this field stays true; fresh input is
    # input_tokens - cached_input_tokens, computed where it is displayed
    # and never stored. A cache WRITE is not cached input -- it was read
    # fresh and billed as such -- so it is not counted here. None means
    # the vendor reports no split (antigravity), or the record predates
    # the field. Added because a codex review read as 2.8M input tokens
    # when 2.64M of it was cache reads and ~150k was fresh: the number
    # xo showed was an alarm that was not one (operator, 2026-09-04).
    cached_input_tokens: int | None = None
    # Whether the vendor's OWN record of the run named the model in `model`
    # (claude's and antigravity's init event, codex's session log -- never
    # the model's answer about itself). True: it matched. False: it named a
    # different model; `model` keeps what xo asked for and xo.log says what
    # ran. None: nothing named a model, or the record predates the field.
    # A model xo only GUESSED from codex's config files is replaced by the
    # vendor's record, which is then True. See waiter.reconcile_model.
    model_confirmed: bool | None = None

    def validate(self) -> None:
        # `bool` is a subclass of `int`, and SQLite stores True as 1; reject it
        # explicitly rather than let a typo become a row id. A null id is worse:
        # SQLite would allocate one, so the ledger would disagree with the JSON
        # that is supposed to be authoritative.
        if isinstance(self.id, bool) or not isinstance(self.id, int):
            raise ValueError(f"id must be an integer, got {self.id!r}")
        if self.id < 1:
            raise ValueError(f"id must be positive, got {self.id!r}")
        if self.parent_id is not None:
            if isinstance(self.parent_id, bool) or not isinstance(
                self.parent_id, int
            ):
                raise ValueError(
                    f"parent_id must be an integer or null, got {self.parent_id!r}"
                )
            if self.parent_id >= self.id:
                raise ValueError(
                    f"parent_id {self.parent_id} must be less than id {self.id}; "
                    "a parent turn always precedes its child"
                )
        if not isinstance(self.ts, str) or not self.ts:
            raise ValueError(f"ts must be a non-empty string, got {self.ts!r}")
        if self.status not in STATUSES:
            raise ValueError(f"unknown status {self.status!r}")
        if self.sandbox not in SANDBOXES:
            raise ValueError(f"unknown sandbox {self.sandbox!r}")
        if not self.turn_dir:
            raise ValueError("turn_dir is required")

    def as_dict(self) -> dict:
        return asdict(self)


# Column order for the ledger. Declaration order of the dataclass is grouped
# for ergonomics (required first); the DDL order is canonical, so state it.
FIELDS = (
    "id",
    "ts",
    "agent",
    "agent_version",
    "role",
    "profile",
    "kind",
    "status",
    "sandbox",
    "parent_id",
    "branch",
    "sha",
    "parent_sha",
    "work_dir",
    "session_id",
    "exit_code",
    "input_tokens",
    "output_tokens",
    "waiter_pid",
    "agent_pid",
    "waiter_start",
    "agent_start",
    "model",
    "effort",
    "author",
    "turn_dir",
    "error",
    "self_review",
    "cached_input_tokens",
    "model_confirmed",
)

assert set(FIELDS) == {f.name for f in fields(Turn)}, "FIELDS drifted from Turn"

# Fields added after a release. `read` defaults these to None when a
# meta.json predates them, so old turns stay readable; everything else is
# still strictly required. Unknown fields are still rejected -- additions
# come from newer xo versions, not from arbitrary editing.
ADDED_FIELDS = frozenset(
    {
        "waiter_start",
        "agent_start",
        "model",
        "effort",
        "author",
        "error",
        "self_review",
        "cached_input_tokens",
        "model_confirmed",
    }
)


def relative_turn_dir(project: Path, path: Path) -> str:
    """Project-relative, forward slashes, for portability across machines."""
    rel = Path(path).resolve().relative_to(Path(project).resolve())
    return rel.as_posix()


def resolve_turn_dir(project: Path, turn: "Turn") -> Path:
    return (Path(project) / turn.turn_dir).resolve()


_REPLACE_ATTEMPTS = 10
_REPLACE_BACKOFF = 0.01


def _replace_with_retry(tmp: Path, target: Path) -> None:
    """os.replace, retried past transient Windows sharing errors.

    Windows `MoveFileEx` fails with ACCESS_DENIED when another handle to the
    destination is open -- including the brief window when a second writer is
    replacing the same file, or a reader has it open. The replace stays atomic;
    it just occasionally has to wait its turn. Reproduced with two threads
    writing one turn's meta.json.
    """
    for attempt in range(_REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            if attempt == _REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(_REPLACE_BACKOFF * (attempt + 1))


def write(turn_dir: Path, turn: Turn) -> Path:
    """Write meta.json atomically.

    The temp file gets a unique name in the same directory. A fixed name lets
    two concurrent writers -- a background waiter and the operator's process,
    say -- clobber each other's temp file, so one `os.replace` fails with
    FileNotFoundError while the other silently publishes the loser's payload.
    Same directory matters too: `os.replace` is only atomic within a volume.
    """
    turn.validate()
    turn_dir = Path(turn_dir)
    turn_dir.mkdir(parents=True, exist_ok=True)
    target = turn_dir / META_FILENAME
    payload = {name: getattr(turn, name) for name in FIELDS}
    fd, tmp_name = tempfile.mkstemp(
        dir=turn_dir, prefix=f".{META_FILENAME}.", suffix=".tmp"
    )
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, indent=2) + "\n")
        _replace_with_retry(tmp, target)
    finally:
        # Only reachable when the write or the replace failed; a successful
        # os.replace consumes the temp file.
        if tmp.exists():
            tmp.unlink()
    return target


def read(turn_dir: Path) -> Turn:
    data = json.loads((Path(turn_dir) / META_FILENAME).read_text(encoding="utf-8"))
    unknown = set(data) - set(FIELDS)
    if unknown:
        raise ValueError(f"{turn_dir}: unknown meta fields {sorted(unknown)}")
    missing = set(FIELDS) - set(data) - ADDED_FIELDS
    if missing:
        raise ValueError(f"{turn_dir}: missing meta fields {sorted(missing)}")
    for name in ADDED_FIELDS - set(data):
        data[name] = None
    turn = Turn(**data)
    turn.validate()
    return turn
