"""The ledger: a rebuildable SQLite index over turns/*/meta.json.

Nothing here is a source of truth. If the database and a meta.json disagree,
the database is wrong; `reindex` is the cure and losing ledger.db costs
nothing.

Two rules make that claim survivable:

1. **Validate the whole set before touching the ledger.** `reindex` loads and
   checks every turn on disk first. A problem found halfway through must not
   leave the operator with the old index deleted and a partial one committed.
2. **Rebuild in one transaction.** Schema and rows land together or not at all,
   so a stale or half-built table is never observable.

The ledger never repairs what it reads. A `meta.json` that disagrees with its
own directory is an error to report, not a discrepancy to quietly correct --
silently rewriting it would launder real corruption into a plausible row.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from . import meta as meta_mod
from .meta import FIELDS, Turn


class LedgerError(Exception):
    """The turns on disk are not a valid set; the ledger was not touched."""


SCHEMA = """
CREATE TABLE turns (
  id            INTEGER PRIMARY KEY,
  ts            TEXT NOT NULL,
  agent         TEXT NOT NULL,
  agent_version TEXT,
  role          TEXT,
  profile       TEXT,
  kind          TEXT NOT NULL,
  status        TEXT NOT NULL CHECK (status IN
                  ('pending','done','failed','timeout','orphaned')),
  sandbox       TEXT NOT NULL CHECK (sandbox IN
                  ('read-only','workspace-write','danger-full-access')),
  parent_id     INTEGER REFERENCES turns(id),
  branch        TEXT,
  sha           TEXT,
  parent_sha    TEXT,
  work_dir      TEXT,
  session_id    TEXT,
  exit_code     INTEGER,
  input_tokens  INTEGER,
  output_tokens INTEGER,
  waiter_pid    INTEGER,
  agent_pid     INTEGER,
  waiter_start  INTEGER,
  agent_start   INTEGER,
  model         TEXT,
  effort        TEXT,
  author        TEXT,
  turn_dir      TEXT NOT NULL,
  error         TEXT,
  self_review   INTEGER,
  cached_input_tokens INTEGER,
  model_confirmed INTEGER
);
CREATE INDEX turns_status ON turns(status);
CREATE INDEX turns_parent ON turns(parent_id);
"""


def _schema_statements() -> list[str]:
    """SCHEMA split into individual statements.

    `Connection.executescript` issues an implicit COMMIT before it runs, which
    would silently end the rebuild transaction and leave a dropped table
    committed if a later insert failed. Executing statement by statement keeps
    the DDL inside the caller's transaction, where SQLite supports it.
    """
    return [s.strip() for s in SCHEMA.split(";") if s.strip()]


def connect(db_path: Path, ensure: bool = True) -> sqlite3.Connection:
    """Open with WAL, a busy timeout, and explicit transaction control.

    `isolation_level=None` turns off the driver's implicit transaction
    handling so callers use `transaction()` and get one predictable rule:
    a statement outside a transaction autocommits, and everything inside one
    lands together. It also lets DDL participate in a transaction, which the
    rebuild depends on.

    `ensure=False` skips the schema check, for callers that are about to
    replace the schema wholesale.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    if ensure:
        try:
            ensure_schema(conn)
        except BaseException:
            conn.close()  # a refused ledger must not stay open (and locked)
            raise
    return conn


def connect_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an EXISTING ledger for inspection only (`xo doctor`).

    Nothing here can write: no directory is created, no journal-mode pragma
    is issued, and SQLite itself refuses writes on the connection. A
    missing file raises `sqlite3.OperationalError` rather than appearing.

    Two URI flavours, chosen by what is on disk, because a plain `mode=ro`
    connection on a WAL-mode database creates the `-wal`/`-shm` sidecars
    and -- unlike a read-write connection -- can never remove them, so it
    would leave a trace on every ledger it inspected (verified 2026-09-03):

    - No sidecars present: no connection is open, so nothing can be
      mid-write. `immutable=1` reads the file with no locking and creates
      nothing. (A writer that opens in the same instant makes this read at
      worst stale, never harmful: immutable never writes.)
    - Sidecars present: some connection is live (or died mid-write) and
      owns them. `mode=ro` takes part in WAL locking properly and sees the
      committed rows in the WAL; the sidecars were not ours to begin with.

    Callers still handle `sqlite3.Error`: a file that is not a database
    opens fine and fails on the first query.
    """
    db_path = Path(db_path).resolve()
    sidecars = any(
        Path(str(db_path) + suffix).exists() for suffix in ("-wal", "-shm")
    )
    query = "?mode=ro" if sidecars else "?mode=ro&immutable=1"
    conn = sqlite3.connect(
        db_path.as_uri() + query, uri=True, timeout=5.0, isolation_level=None
    )
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = True):
    """Run a block in one transaction; roll back entirely on any exception.

    `BEGIN IMMEDIATE` by default: it takes the write lock up front, so two
    processes cannot both read `MAX(id)` and allocate the same turn id. A
    deferred BEGIN would let exactly that happen.
    """
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield conn
        # The commit is inside the guard on purpose: under WAL contention
        # `commit()` itself can raise, and a transaction left open here
        # makes every later BEGIN on this connection fail ("cannot start
        # a transaction within a transaction") until the caller's bounded
        # retry gives up (claude review, turn 8).
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def table_columns(conn: sqlite3.Connection) -> tuple[str, ...]:
    return tuple(r[1] for r in conn.execute("PRAGMA table_info(turns)"))


def schema_is_current(conn: sqlite3.Connection) -> bool:
    return table_columns(conn) == FIELDS


def _has_turns_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='turns'"
    ).fetchone()
    return row is not None


def check_schema(conn: sqlite3.Connection) -> None:
    """Raise LedgerError unless `turns` exists with the current columns.

    Read-only: the inspection half of `ensure_schema`, for connections
    that must not (or cannot) create anything.
    """
    if not _has_turns_table(conn):
        raise LedgerError(
            "ledger.db has no 'turns' table; run `xo reindex` to rebuild it "
            "from meta.json"
        )
    if not schema_is_current(conn):
        raise LedgerError(
            "ledger.db has a stale 'turns' schema "
            f"({', '.join(table_columns(conn)) or 'no columns'}); "
            "run `xo reindex` to rebuild it from meta.json"
        )


def _column_types() -> dict[str, str]:
    """name -> declared type, read from SCHEMA so the two cannot drift."""
    types: dict[str, str] = {}
    for line in SCHEMA.splitlines():
        parts = line.strip().rstrip(",").split()
        if len(parts) >= 2 and parts[0] in FIELDS:
            types[parts[0]] = parts[1]
    return types


def missing_added_columns(conn: sqlite3.Connection) -> list[str]:
    """The columns a ledger lacks when its schema is the current one minus
    fields appended later (meta.ADDED_FIELDS), else []. Only that exact
    shape is migrated in place; any other drift still needs `xo reindex`."""
    have = table_columns(conn)
    if len(have) >= len(FIELDS) or have != FIELDS[: len(have)]:
        return []
    missing = list(FIELDS[len(have):])
    return missing if all(n in meta_mod.ADDED_FIELDS for n in missing) else []


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the schema if absent; add columns appended since it was built;
    refuse to use one that has drifted any other way.

    A new field used to make every existing ledger refuse every command
    until `xo reindex` ran there -- on every machine, after every update.
    An appended column needs no rebuild: old rows read NULL, which is what
    their meta.json says (the field is absent there too, and `meta.read`
    defaults ADDED_FIELDS to None). Done under the write lock and re-checked
    there, so two processes upgrading one ledger cannot both ALTER.
    """
    if not _has_turns_table(conn):
        with transaction(conn):
            for statement in _schema_statements():
                conn.execute(statement)
        return
    if missing_added_columns(conn):
        types = _column_types()
        with transaction(conn):
            for name in missing_added_columns(conn):
                conn.execute(f"ALTER TABLE turns ADD COLUMN {name} {types[name]}")
    check_schema(conn)


def rebuild_schema(conn: sqlite3.Connection) -> None:
    """Drop and recreate the table. Call inside a transaction."""
    conn.execute("DROP TABLE IF EXISTS turns")
    for statement in _schema_statements():
        conn.execute(statement)


def write_row(conn: sqlite3.Connection, turn: Turn) -> None:
    """Insert or replace one row. Does not commit -- the caller owns the txn."""
    turn.validate()
    columns = ", ".join(FIELDS)
    placeholders = ", ".join("?" for _ in FIELDS)
    updates = ", ".join(f"{name}=excluded.{name}" for name in FIELDS if name != "id")
    conn.execute(
        f"INSERT INTO turns ({columns}) VALUES ({placeholders}) "
        f"ON CONFLICT(id) DO UPDATE SET {updates}",
        [getattr(turn, name) for name in FIELDS],
    )


def upsert(conn: sqlite3.Connection, turn: Turn) -> None:
    """write_row in its own transaction, for callers writing a single row."""
    with transaction(conn):
        write_row(conn, turn)


def get(conn: sqlite3.Connection, turn_id: int) -> Turn | None:
    row = conn.execute("SELECT * FROM turns WHERE id=?", (turn_id,)).fetchone()
    return Turn(**dict(row)) if row else None


def recent(conn: sqlite3.Connection, limit: int = 10) -> list[Turn]:
    rows = conn.execute(
        "SELECT * FROM turns ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [Turn(**dict(r)) for r in rows]


def by_status(conn: sqlite3.Connection, status: str) -> list[Turn]:
    rows = conn.execute(
        "SELECT * FROM turns WHERE status=? ORDER BY id", (status,)
    ).fetchall()
    return [Turn(**dict(r)) for r in rows]


_TURN_ID_PREFIX = re.compile(r"^(\d+)")


def max_turn_id_on_disk(project: Path) -> int:
    """Highest turn id present as a directory under `turns/`, or 0.

    Read straight from directory names, not meta.json, so a corrupt or
    half-written turn still counts. Allocation must never hand out an id that
    already names a directory on disk -- even one the ledger has lost track
    of, which is exactly the state a deleted ledger leaves behind.
    """
    root = Path(project) / "turns"
    if not root.is_dir():
        return 0
    best = 0
    for child in root.iterdir():
        if not child.is_dir():
            continue
        match = _TURN_ID_PREFIX.match(child.name)
        if match:
            best = max(best, int(match.group(1)))
    return best


def next_id(conn: sqlite3.Connection) -> int:
    """The next free turn id, from the ledger alone.

    Only a reservation when called inside `transaction(conn, immediate=True)`:
    the write lock is what stops a second caller reading the same MAX(id).
    Outside one this is a hint that a concurrent process can invalidate.

    This trusts the ledger. When the ledger might be stale or missing -- e.g.
    it was deleted without a reindex -- allocation must also consult
    `max_turn_id_on_disk`; see `allocate_id`.
    """
    row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM turns").fetchone()
    return int(row[0]) + 1


def allocate_id(conn: sqlite3.Connection, project: Path) -> int:
    """Reserve the next turn id against BOTH the ledger and the disk.

    The ledger is a rebuildable index; deleting it is supposed to be
    harmless. But if `xo ask` allocated from the ledger alone, deleting it
    would reset the counter and mint an id that already names a directory --
    two `meta.json` files claiming the same id, which is the source of truth
    corrupting itself. Taking the max of both closes that. Call inside
    `transaction(conn, immediate=True)` so the write lock serializes callers.
    """
    return max(next_id(conn), max_turn_id_on_disk(project) + 1)


def load_turns(project: Path) -> list[Turn]:
    """Every turn on disk, read from meta.json, ordered by id.

    Strict on purpose. Every directory under `turns/` must carry a readable,
    complete `meta.json` whose `turn_dir` matches where it actually lives.
    `xo ask` writes `meta.json` as the first file in a new turn directory, so
    a directory without one is corrupt rather than mid-flight, and skipping it
    would silently drop a turn that still has agent output on disk.

    Plain files under `turns/` are ignored; only directories are turns.
    """
    project = Path(project)
    turns_root = project / "turns"
    if not turns_root.is_dir():
        return []

    turns: list[Turn] = []
    for child in sorted(turns_root.iterdir()):
        if not child.is_dir():
            continue
        meta_file = child / meta_mod.META_FILENAME
        if not meta_file.is_file():
            raise LedgerError(
                f"turn directory {child.name!r} has no {meta_mod.META_FILENAME}; "
                "it is corrupt or was written by something other than xo. "
                "Inspect it and remove it, or restore its metadata."
            )
        try:
            turn = meta_mod.read(child)
        except json.JSONDecodeError as exc:
            raise LedgerError(f"{meta_file}: invalid JSON: {exc}") from exc
        except ValueError as exc:
            raise LedgerError(f"{meta_file}: {exc}") from exc

        actual = meta_mod.relative_turn_dir(project, child)
        if turn.turn_dir != actual:
            raise LedgerError(
                f"{meta_file}: turn_dir says {turn.turn_dir!r} but the file is "
                f"in {actual!r}. The ledger indexes meta.json, it does not "
                "correct it -- fix the file or move the directory."
            )
        turns.append(turn)

    turns.sort(key=lambda t: t.id)
    return turns


def validate_set(turns: list[Turn]) -> None:
    """Whole-set checks that no single meta.json can make on its own."""
    seen: dict[int, str] = {}
    for turn in turns:
        if turn.id in seen:
            raise LedgerError(
                f"duplicate turn id {turn.id}: claimed by both "
                f"{seen[turn.id]!r} and {turn.turn_dir!r}. One would silently "
                "overwrite the other."
            )
        seen[turn.id] = turn.turn_dir

    for turn in turns:
        if turn.parent_id is not None and turn.parent_id not in seen:
            raise LedgerError(
                f"turn {turn.id} ({turn.turn_dir!r}) names parent_id "
                f"{turn.parent_id}, which is not on disk"
            )


def reindex(project: Path) -> int:
    """Rebuild the ledger from meta.json. Returns the row count written.

    Everything is read and validated before the ledger is opened for writing,
    so a bad set of turns leaves the existing index exactly as it was. Schema
    and rows are replaced in one transaction: no partial rebuild is observable,
    and a stale schema is replaced rather than reused.

    Turns are inserted in ascending id order and `Turn.validate` requires
    `parent_id < id`, so every parent row exists before its child references it.
    """
    from .paths import ledger_path

    project = Path(project)
    turns = load_turns(project)
    validate_set(turns)

    conn = connect(ledger_path(project), ensure=False)
    try:
        with transaction(conn):
            rebuild_schema(conn)
            for turn in turns:
                write_row(conn, turn)
        return len(turns)
    finally:
        conn.close()
