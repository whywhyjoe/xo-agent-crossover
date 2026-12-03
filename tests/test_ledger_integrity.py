"""Regression tests for the Phase 1 review findings.

Every test here corresponds to a defect an adversarial review reproduced
against the first cut of Phase 1. The theme is one rule:

    reindex validates the entire set of turns on disk before it touches the
    ledger, and rebuilds in a single transaction that either lands whole or
    not at all.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import db, meta, paths  # noqa: E402


def base_payload(turn_id: int, name: str) -> dict:
    return {
        "id": turn_id,
        "ts": "2026-08-29T12:00:00Z",
        "agent": "codex",
        "agent_version": None,
        "role": None,
        "profile": None,
        "kind": "note",
        "status": "done",
        "sandbox": "read-only",
        "parent_id": None,
        "branch": None,
        "sha": None,
        "parent_sha": None,
        "work_dir": None,
        "session_id": None,
        "exit_code": None,
        "input_tokens": None,
        "output_tokens": None,
        "waiter_pid": None,
        "agent_pid": None,
        "turn_dir": "turns/" + name,
    }


class ReindexIntegrity(unittest.TestCase):
    """C1-C5 and M1: nothing reaches the ledger until the set is known good."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.project = Path(self._tmp.name) / "proj"
        (self.project / "turns").mkdir(parents=True)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def put(self, name: str, turn_id: int, **over) -> Path:
        d = self.project / "turns" / name
        d.mkdir(parents=True, exist_ok=True)
        payload = base_payload(turn_id, name)
        payload.update(over)
        (d / "meta.json").write_text(json.dumps(payload), encoding="utf-8")
        return d

    def ledger_rows(self) -> list[tuple]:
        path = self.project / "ledger.db"
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        try:
            return conn.execute("SELECT id, turn_dir FROM turns ORDER BY id").fetchall()
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()

    def seed_good_ledger(self) -> None:
        """A populated, correct ledger, so a later failure has something to lose."""
        self.put("0050-codex-note", 50)
        self.assertEqual(db.reindex(self.project), 1)
        self.assertEqual(self.ledger_rows(), [(50, "turns/0050-codex-note")])
        (self.project / "turns" / "0050-codex-note" / "meta.json").unlink()
        (self.project / "turns" / "0050-codex-note").rmdir()

    # --- C1 ----------------------------------------------------------
    def test_failed_rebuild_leaves_the_previous_ledger_intact(self) -> None:
        self.seed_good_ledger()
        self.put("0001-codex-note", 1)
        self.put("0002-codex-note", 2, parent_id=99)

        with self.assertRaises(db.LedgerError):
            db.reindex(self.project)

        self.assertEqual(
            self.ledger_rows(),
            [(50, "turns/0050-codex-note")],
            "a refused rebuild must not delete or partially replace the ledger",
        )

    def test_unresolvable_parent_is_named_in_the_error(self) -> None:
        """parent_id lower than id, so per-turn validation passes and this
        reaches the whole-set check -- the only place it can be caught."""
        self.seed_good_ledger()
        self.put("0005-codex-note", 5, parent_id=3)

        with self.assertRaises(db.LedgerError) as ctx:
            db.reindex(self.project)
        self.assertIn("3", str(ctx.exception))
        self.assertEqual(self.ledger_rows(), [(50, "turns/0050-codex-note")])

    def test_rebuild_rolls_back_if_a_write_fails_midway(self) -> None:
        """The transaction itself must hold, not just the validation ahead of it.

        Validation now catches every input defect we know of, so this forces a
        failure during insertion to prove the rollback path is real: the schema
        drop and the rows land together or not at all.
        """
        self.seed_good_ledger()
        self.put("0001-codex-note", 1)
        self.put("0002-codex-note", 2)
        self.put("0003-codex-note", 3)

        real_write_row = db.write_row
        calls = {"n": 0}

        def exploding_write_row(conn, turn):
            calls["n"] += 1
            if calls["n"] == 3:
                raise sqlite3.OperationalError("disk I/O error (simulated)")
            return real_write_row(conn, turn)

        db.write_row = exploding_write_row
        try:
            with self.assertRaises(sqlite3.OperationalError):
                db.reindex(self.project)
        finally:
            db.write_row = real_write_row

        self.assertEqual(
            self.ledger_rows(),
            [(50, "turns/0050-codex-note")],
            "a mid-rebuild failure must roll back the drop and every insert",
        )

    # --- C2 ----------------------------------------------------------
    def test_duplicate_ids_are_refused(self) -> None:
        self.seed_good_ledger()
        self.put("0001-codex-note", 1)
        self.put("0001-codex-review", 1, kind="review")

        with self.assertRaises(db.LedgerError) as ctx:
            db.reindex(self.project)
        self.assertIn("duplicate", str(ctx.exception).lower())
        self.assertEqual(self.ledger_rows(), [(50, "turns/0050-codex-note")])

    # --- C3 ----------------------------------------------------------
    def test_null_id_is_refused(self) -> None:
        self.put("0001-codex-note", 1, id=None)
        with self.assertRaises((db.LedgerError, ValueError)):
            db.reindex(self.project)
        self.assertEqual(self.ledger_rows(), [])

    def test_non_positive_and_bool_ids_are_refused(self) -> None:
        for bad in (0, -1, True, "1", 1.0):
            with self.subTest(bad=bad):
                d = self.put("0001-codex-note", 1, id=bad)
                with self.assertRaises((db.LedgerError, ValueError)):
                    db.reindex(self.project)
                (d / "meta.json").unlink()

    # --- C4 ----------------------------------------------------------
    def test_turn_dir_disagreeing_with_its_location_is_refused(self) -> None:
        self.put("0009-codex-note", 9, turn_dir="turns/claimed-elsewhere")
        with self.assertRaises(db.LedgerError) as ctx:
            db.reindex(self.project)
        self.assertIn("claimed-elsewhere", str(ctx.exception))
        self.assertEqual(self.ledger_rows(), [])

    def test_turn_dir_is_indexed_not_rewritten(self) -> None:
        self.put("0009-codex-note", 9)
        db.reindex(self.project)
        self.assertEqual(self.ledger_rows(), [(9, "turns/0009-codex-note")])

    # --- C5 ----------------------------------------------------------
    def test_turn_directory_without_meta_is_refused(self) -> None:
        self.seed_good_ledger()
        orphan = self.project / "turns" / "0001-codex-note"
        orphan.mkdir(parents=True)
        (orphan / "response.md").write_text("real agent output", encoding="utf-8")

        with self.assertRaises(db.LedgerError) as ctx:
            db.reindex(self.project)
        self.assertIn("0001-codex-note", str(ctx.exception))
        self.assertEqual(self.ledger_rows(), [(50, "turns/0050-codex-note")])
        self.assertTrue((orphan / "response.md").is_file())

    def test_corrupt_meta_is_refused(self) -> None:
        d = self.project / "turns" / "0001-codex-note"
        d.mkdir(parents=True)
        (d / "meta.json").write_text('{"id": 1, "ts":', encoding="utf-8")
        with self.assertRaises(db.LedgerError):
            db.reindex(self.project)

    def test_stray_file_under_turns_is_ignored(self) -> None:
        self.put("0001-codex-note", 1)
        (self.project / "turns" / "notes.txt").write_text("x", encoding="utf-8")
        self.assertEqual(db.reindex(self.project), 1)

    # --- M1 ----------------------------------------------------------
    def test_stale_schema_is_rebuilt_not_reused(self) -> None:
        conn = sqlite3.connect(self.project / "ledger.db")
        conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY, turn_dir TEXT)")
        conn.execute("INSERT INTO turns VALUES (77, 'stale')")
        conn.commit()
        conn.close()

        self.put("0001-codex-note", 1)
        self.assertEqual(db.reindex(self.project), 1)
        self.assertEqual(self.ledger_rows(), [(1, "turns/0001-codex-note")])

        conn = db.connect(self.project / "ledger.db")
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(turns)")]
        finally:
            conn.close()
        self.assertEqual(tuple(cols), meta.FIELDS)

    def test_reindex_carries_the_cache_split_and_tolerates_its_absence(self) -> None:
        """`cached_input_tokens` was appended after turns existed on disk:
        the rebuild must carry it where meta.json has it and leave it null
        (never 0) where a record predates the field."""
        self.put("0001-codex-note", 1, input_tokens=2797412,
                 cached_input_tokens=2644864, output_tokens=22232)
        self.put("0002-codex-note", 2, input_tokens=100)  # base_payload: no split
        self.assertEqual(db.reindex(self.project), 2)
        conn = db.connect(self.project / "ledger.db")
        try:
            first, second = db.get(conn, 1), db.get(conn, 2)
        finally:
            conn.close()
        self.assertEqual(first.input_tokens, 2797412)
        self.assertEqual(first.cached_input_tokens, 2644864)
        self.assertEqual(second.input_tokens, 100)
        self.assertIsNone(second.cached_input_tokens)

    def test_reindex_reports_what_it_wrote(self) -> None:
        self.put("0001-codex-note", 1)
        self.put("0002-codex-note", 2, parent_id=1)
        self.assertEqual(db.reindex(self.project), len(self.ledger_rows()))


class Allocation(unittest.TestCase):
    """H1: next_id must reserve, not merely observe."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "ledger.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_immediate_transaction_serializes_allocation(self) -> None:
        a = db.connect(self.path)
        b = db.connect(self.path)
        b.execute("PRAGMA busy_timeout=100")
        try:
            with db.transaction(a):
                first = db.next_id(a)
                self.assertEqual(first, 1)
                with self.assertRaises(sqlite3.OperationalError):
                    with db.transaction(b):
                        db.next_id(b)
                db.write_row(a, self.turn(first))
            self.assertEqual(db.next_id(b), 2)
        finally:
            a.close()
            b.close()

    def test_rollback_releases_the_id(self) -> None:
        conn = db.connect(self.path)
        try:
            with self.assertRaises(RuntimeError):
                with db.transaction(conn):
                    db.write_row(conn, self.turn(1))
                    raise RuntimeError("boom")
            self.assertEqual(db.next_id(conn), 1)
        finally:
            conn.close()

    def test_a_failing_commit_still_ends_the_transaction(self) -> None:
        """Claude review, turn 8 (adjacent note): if `commit()` itself
        raises (WAL busy), the transaction must be rolled back, or every
        later `BEGIN` on the connection fails with "cannot start a
        transaction within a transaction" until the waiter's bounded
        retry loop gives up."""
        db.connect(self.path).close()  # schema in place

        class FlakyCommit(sqlite3.Connection):
            fail_next = True

            def commit(self):
                if self.fail_next:
                    self.fail_next = False
                    raise sqlite3.OperationalError("database is locked")
                super().commit()

        conn = sqlite3.connect(self.path, factory=FlakyCommit)
        conn.row_factory = sqlite3.Row
        try:
            with self.assertRaises(sqlite3.OperationalError):
                with db.transaction(conn):
                    db.write_row(conn, self.turn(1))
            self.assertFalse(conn.in_transaction)
            with db.transaction(conn):  # the retry must be able to BEGIN again
                self.assertEqual(db.next_id(conn), 1)  # and the failed write is gone
                db.write_row(conn, self.turn(1))
            self.assertEqual(db.next_id(conn), 2)
        finally:
            conn.close()

    def turn(self, turn_id: int) -> meta.Turn:
        return meta.Turn(
            id=turn_id,
            ts=meta.utc_now(),
            agent="codex",
            kind="note",
            status="pending",
            sandbox="read-only",
            turn_dir="turns/%04d-codex-note" % turn_id,
        )


class PathSafety(unittest.TestCase):
    """H2: agent and kind are path components and must be treated as hostile."""

    def test_traversal_in_kind_is_refused(self) -> None:
        for bad in (
            r"x\..\..\escaped",
            "x/../escaped",
            "..",
            ".",
            "C:evil",
            "a:b",
            "with space/../x",
            "",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    paths.turn_dirname(1, "codex", bad)

    def test_traversal_in_agent_is_refused(self) -> None:
        with self.assertRaises(ValueError):
            paths.turn_dirname(1, r"..\..\evil", "note")

    def test_turn_dir_stays_inside_the_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "home" / "projects" / "demo"
            (project / "turns").mkdir(parents=True)
            with self.assertRaises(ValueError):
                paths.turn_dir(project, 1, "codex", r"x\..\..\..\..\escaped")

    def test_ordinary_kinds_are_accepted(self) -> None:
        for kind in meta.KINDS:
            self.assertTrue(paths.turn_dirname(1, "codex", kind).endswith(kind))


class ConcurrentMetaWrites(unittest.TestCase):
    """C6: two writers to one turn dir must not collide on a temp name."""

    def test_racing_writes_both_survive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp) / "turns" / "0001-codex-note"
            barrier = threading.Barrier(2)
            errors: list[BaseException] = []

            def write(status: str) -> None:
                turn = meta.Turn(
                    id=1,
                    ts=meta.utc_now(),
                    agent="codex",
                    kind="note",
                    status=status,
                    sandbox="read-only",
                    turn_dir="turns/0001-codex-note",
                )
                d.mkdir(parents=True, exist_ok=True)
                try:
                    barrier.wait(timeout=5)
                    for _ in range(20):
                        meta.write(d, turn)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [
                threading.Thread(target=write, args=(s,))
                for s in ("done", "failed")
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [], f"racing writers raised: {errors}")
            self.assertIn(meta.read(d).status, ("done", "failed"))
            leftovers = [p.name for p in d.iterdir() if p.name != "meta.json"]
            self.assertEqual(leftovers, [], f"temp files left behind: {leftovers}")


class ProjectRootArgument(unittest.TestCase):
    """M2: the documented cwd argument must actually be used."""

    def test_project_root_honors_cwd_outside_a_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            elsewhere = Path(tmp) / "elsewhere"
            elsewhere.mkdir()
            got = paths.project_root(elsewhere, warn=False)
            self.assertEqual(got, elsewhere.resolve())

    def test_project_key_honors_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            elsewhere = Path(tmp) / "elsewhere"
            elsewhere.mkdir()
            self.assertEqual(
                paths.project_key(elsewhere, warn=False),
                paths.key_for(elsewhere),
            )


def schema_without(*names: str) -> str:
    """db.SCHEMA as an older xo built it: the named trailing columns absent."""
    lines = [ln for ln in db.SCHEMA.splitlines()
             if not any(ln.strip().startswith(n + " ") for n in names)]
    text = "\n".join(lines)
    return text.replace(",\n);", "\n);")


class AppendedColumns(unittest.TestCase):
    """A field appended after a ledger was built is added in place by the
    next read-write connection -- no `xo reindex` on every machine."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "ledger.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def old_ledger(self, *missing: str) -> None:
        conn = sqlite3.connect(self.path)
        conn.executescript(schema_without(*missing))
        cols = [r[1] for r in conn.execute("PRAGMA table_info(turns)")]
        conn.execute(
            f"INSERT INTO turns ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [{"id": 1, "ts": "2026-09-01T00:00:00Z", "agent": "codex", "kind": "note",
              "status": "done", "sandbox": "read-only",
              "turn_dir": "turns/0001-codex-note"}.get(c) for c in cols],
        )
        conn.commit()
        conn.close()

    def test_missing_trailing_columns_are_added_and_old_rows_read_none(self) -> None:
        self.old_ledger("cached_input_tokens", "model_confirmed")
        conn = db.connect(self.path)
        try:
            self.assertTrue(db.schema_is_current(conn))
            turn = db.get(conn, 1)
        finally:
            conn.close()
        self.assertEqual(turn.agent, "codex")
        self.assertIsNone(turn.cached_input_tokens)
        self.assertIsNone(turn.model_confirmed)

    def test_a_read_only_connection_reports_without_writing(self) -> None:
        self.old_ledger("model_confirmed")
        before = self.path.read_bytes()
        conn = db.connect_readonly(self.path)
        try:
            self.assertEqual(db.missing_added_columns(conn), ["model_confirmed"])
            with self.assertRaises(db.LedgerError):
                db.check_schema(conn)
        finally:
            conn.close()
        self.assertEqual(self.path.read_bytes(), before)

    def test_other_drift_still_refuses(self) -> None:
        """A missing column in the MIDDLE is not an append; only reindex
        knows how to rebuild that."""
        self.old_ledger("author")
        with self.assertRaises(db.LedgerError):
            db.connect(self.path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
