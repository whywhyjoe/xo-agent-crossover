"""Phase 1 acceptance tests.

Run: python -m unittest discover -s tests -t . -v

Every test points XO_HOME at a temp dir, so nothing here can touch the real
~/.xo -- which is itself acceptance criterion 3.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import db, meta, paths  # noqa: E402


def run_xo(*args: str, cwd: Path, home: Path) -> subprocess.CompletedProcess:
    env = dict(
        os.environ, XO_HOME=str(home), PYTHONPATH=str(REPO), XO_NO_VIEWER="1"
    )
    return subprocess.run(
        [sys.executable, "-m", "xo", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )


class Phase1(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "xo_home"
        self.repo = root / "proj"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        self._prev = os.environ.get("XO_HOME")
        os.environ["XO_HOME"] = str(self.home)

    def tearDown(self) -> None:
        if self._prev is None:
            os.environ.pop("XO_HOME", None)
        else:
            os.environ["XO_HOME"] = self._prev
        self._tmp.cleanup()

    def project_dir(self) -> Path:
        return self.home / "projects" / paths.key_for(self.repo)

    # --- criterion 1: init is idempotent --------------------------------
    def test_init_twice_is_a_noop(self) -> None:
        first = run_xo("init", cwd=self.repo, home=self.home)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("config.json", first.stdout)

        project = self.project_dir()
        self.assertTrue((project / "ledger.db").is_file())
        self.assertTrue((project / "turns").is_dir())
        self.assertTrue((self.home / "templates" / "review_request.md").is_file())

        # Compare contents, not just the set of paths: init could overwrite
        # config.json or truncate a populated ledger without changing a name.
        before = self.snapshot(self.home)
        second = run_xo("init", cwd=self.repo, home=self.home)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("nothing (already initialized)", second.stdout)
        self.assertEqual(before, self.snapshot(self.home))

    @staticmethod
    def snapshot(root: Path) -> dict[str, str]:
        """Relative path -> sha256 of contents, for every file under root.

        Skips SQLite's transient -wal/-shm sidecars, which appear and vanish
        with any connection and say nothing about whether data changed. Also
        skips `cowork/` at the top of the tree: a running Cowork dispatcher
        rewrites its heartbeat there every few seconds -- and when the suite
        is itself a dispatcher job, its own output grows in `outbox/` -- so
        that directory changes under every test, whatever xo does.
        """
        out: dict[str, str] = {}
        if not root.exists():
            return out
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if path.relative_to(root).parts[0] == "cowork":
                continue
            if path.suffix in (".db-wal", ".db-shm") or path.name.endswith(
                ("-wal", "-shm")
            ):
                continue
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            out[str(path.relative_to(root))] = digest
        return out

    def test_init_does_not_disturb_a_populated_ledger(self) -> None:
        run_xo("init", cwd=self.repo, home=self.home)
        conn = db.connect(self.project_dir() / "ledger.db")
        try:
            db.upsert(
                conn,
                meta.Turn(
                    id=1,
                    ts=meta.utc_now(),
                    agent="codex",
                    kind="note",
                    status="done",
                    sandbox="read-only",
                    turn_dir="turns/0001-codex-note",
                ),
            )
        finally:
            conn.close()

        run_xo("init", cwd=self.repo, home=self.home)

        conn = db.connect(self.project_dir() / "ledger.db")
        try:
            self.assertEqual([t.id for t in db.recent(conn, 10)], [1])
        finally:
            conn.close()

    def test_init_does_not_overwrite_edited_template(self) -> None:
        run_xo("init", cwd=self.repo, home=self.home)
        edited = self.home / "templates" / "review_request.md"
        edited.write_text("my own template\n", encoding="utf-8")
        run_xo("init", cwd=self.repo, home=self.home)
        self.assertEqual(edited.read_text(encoding="utf-8"), "my own template\n")

    # --- criterion 2: meta.json is the truth ----------------------------
    def _handwrite(self, turn_id: int, kind: str, parent_id: int | None) -> Path:
        name = paths.turn_dirname(turn_id, "codex", kind)
        d = self.project_dir() / "turns" / name
        d.mkdir(parents=True)
        payload = {
            "id": turn_id,
            "ts": "2026-08-29T12:00:00Z",
            "agent": "codex",
            "agent_version": "0.151.0",
            "role": "reviewer",
            "profile": None,
            "kind": kind,
            "status": "done",
            "sandbox": "read-only",
            "parent_id": parent_id,
            "branch": "master",
            "sha": "a" * 40,
            "parent_sha": None,
            "work_dir": str(self.repo),
            "session_id": "thread_123",
            "exit_code": 0,
            "input_tokens": 100,
            "output_tokens": 20,
            "cached_input_tokens": 60,
            "waiter_pid": None,
            "agent_pid": None,
            "turn_dir": "turns/" + name,
        }
        (d / "meta.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return d

    def test_reindex_rebuilds_from_meta_json(self) -> None:
        run_xo("init", cwd=self.repo, home=self.home)
        project = self.project_dir()
        self._handwrite(1, "review_request", None)
        self._handwrite(2, "rebuttal", 1)

        ledger = project / "ledger.db"
        ledger.unlink()
        for stray in project.glob("ledger.db-*"):
            stray.unlink()
        self.assertFalse(ledger.exists())

        result = run_xo("reindex", cwd=self.repo, home=self.home)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reindexed 2 turn(s)", result.stdout)

        conn = db.connect(ledger)
        try:
            self.assertEqual([r.id for r in db.recent(conn, 10)], [2, 1])
            child = db.get(conn, 2)
            self.assertEqual(child.parent_id, 1)
            self.assertEqual(child.kind, "rebuttal")
            self.assertEqual(child.turn_dir, "turns/0002-codex-rebuttal")
            parent = db.get(conn, 1)
            self.assertEqual(parent.session_id, "thread_123")
            self.assertEqual(parent.input_tokens, 100)
            # the cache split survives the rebuild: input_tokens is still
            # the total submitted, 60 of it served from the prompt cache
            self.assertEqual(parent.cached_input_tokens, 60)
            self.assertEqual(parent.agent_version, "0.151.0")
        finally:
            conn.close()

    def test_reindex_is_lossless_for_every_field(self) -> None:
        run_xo("init", cwd=self.repo, home=self.home)
        d = self._handwrite(1, "review", None)
        on_disk = meta.read(d)
        run_xo("reindex", cwd=self.repo, home=self.home)
        conn = db.connect(self.project_dir() / "ledger.db")
        try:
            in_db = db.get(conn, 1)
        finally:
            conn.close()
        self.assertEqual(on_disk.as_dict(), in_db.as_dict())

    def test_reindex_twice_is_stable(self) -> None:
        run_xo("init", cwd=self.repo, home=self.home)
        self._handwrite(1, "review_request", None)
        self._handwrite(2, "rebuttal", 1)

        run_xo("reindex", cwd=self.repo, home=self.home)
        conn = db.connect(self.project_dir() / "ledger.db")
        first = [t.as_dict() for t in db.recent(conn, 100)]
        conn.close()

        run_xo("reindex", cwd=self.repo, home=self.home)
        conn = db.connect(self.project_dir() / "ledger.db")
        second = [t.as_dict() for t in db.recent(conn, 100)]
        conn.close()

        self.assertEqual(first, second)

    # --- criterion 3: XO_HOME isolates ----------------------------------
    def test_xo_home_isolates(self) -> None:
        """Nothing may land in the real ~/.xo or in the project being managed.

        Checking where xo_home() points is not enough -- that is the claim
        under test, not evidence for it. Snapshot both trees instead.
        """
        real = (Path.home() / ".xo").resolve()
        real_before = self.snapshot(real)
        repo_before = self.snapshot(self.repo)

        result = run_xo("init", cwd=self.repo, home=self.home)
        self.assertEqual(result.returncode, 0, result.stderr)

        self.assertTrue((self.home / "config.json").is_file())
        self.assertEqual(paths.xo_home(), self.home.resolve())
        self.assertNotEqual(paths.xo_home(), real)
        self.assertEqual(real_before, self.snapshot(real), "wrote into real ~/.xo")
        self.assertEqual(
            repo_before, self.snapshot(self.repo), "wrote into the managed project"
        )

    def test_project_key_is_stable_and_path_derived(self) -> None:
        key = paths.key_for(self.repo)
        self.assertEqual(key, paths.key_for(self.repo))
        self.assertEqual(key.rsplit("-", 1)[0], self.repo.name)
        self.assertEqual(len(key.rsplit("-", 1)[1]), 8)
        other = Path(self._tmp.name) / "proj2"
        other.mkdir()
        self.assertNotEqual(key, paths.key_for(other))

    def test_identically_named_clones_get_separate_ledgers(self) -> None:
        """Two clones of one repo, same folder name, different paths.

        The earlier version of this test used differently-named folders, so an
        implementation keyed on folder name alone would have passed it. The
        path hash is the whole point, so the names must collide.
        """
        clone = Path(self._tmp.name) / "elsewhere" / self.repo.name
        clone.mkdir(parents=True)
        subprocess.run(["git", "init", "-q"], cwd=clone, check=True)
        self.assertEqual(clone.name, self.repo.name)

        run_xo("init", cwd=self.repo, home=self.home)
        run_xo("init", cwd=clone, home=self.home)

        projects = sorted(p.name for p in (self.home / "projects").iterdir())
        self.assertEqual(len(projects), 2, projects)
        self.assertNotEqual(paths.key_for(self.repo), paths.key_for(clone))
        self.assertTrue(all(p.startswith(self.repo.name + "-") for p in projects))

    def test_outside_a_repo_warns_and_falls_back_to_cwd(self) -> None:
        loose = Path(self._tmp.name) / "loose"
        loose.mkdir()
        result = run_xo("init", cwd=loose, home=self.home)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("not inside a git repository", result.stderr)
        self.assertIn(paths.key_for(loose), result.stdout)


class Ledger(unittest.TestCase):
    """Unit-level checks on db/meta that do not need a project on disk."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "ledger.db"
        self.conn = db.connect(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()

    def turn(self, turn_id: int = 1, **kw) -> meta.Turn:
        base = dict(
            id=turn_id,
            ts=meta.utc_now(),
            agent="codex",
            kind="note",
            status="pending",
            sandbox="read-only",
            turn_dir="turns/%04d-codex-note" % turn_id,
        )
        base.update(kw)
        return meta.Turn(**base)

    def test_wal_and_busy_timeout(self) -> None:
        mode = self.conn.execute("PRAGMA journal_mode").fetchone()[0]
        self.assertEqual(mode.lower(), "wal")
        self.assertEqual(self.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)

    def test_schema_columns_match_meta_fields(self) -> None:
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(turns)")]
        self.assertEqual(tuple(cols), meta.FIELDS)

    def test_meta_json_predating_the_error_field_still_reads(self) -> None:
        """`error` was added after turns existed on disk. ADDED_FIELDS is the
        forward-compat hook: an old meta.json reads with error=None rather
        than blowing up the whole ledger."""
        self.assertIn("error", meta.ADDED_FIELDS)
        turn_dir = Path(self._tmp.name) / "0001-codex-note"
        turn_dir.mkdir()
        payload = self.turn().as_dict()
        del payload["error"]
        (turn_dir / meta.META_FILENAME).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        self.assertIsNone(meta.read(turn_dir).error)

    def test_a_ledger_without_the_error_column_is_refused_not_used(self) -> None:
        """Adding a column drifts every existing ledger. The designed cure is
        `xo reindex`, rebuilding from meta.json -- and the error must say so
        rather than letting a stale schema serve half a record."""
        stale = Path(self._tmp.name) / "stale.db"
        conn = db.connect(stale, ensure=False)
        try:
            with db.transaction(conn):
                for statement in db._schema_statements():
                    conn.execute(
                        statement.replace(
                            "," + chr(10) + "  error         TEXT", ""
                        )
                    )
        finally:
            conn.close()
        conn = db.connect(stale, ensure=False)
        try:
            with self.assertRaises(db.LedgerError) as caught:
                db.ensure_schema(conn)
        finally:
            conn.close()
        self.assertIn("reindex", str(caught.exception))

    def test_indexes_exist(self) -> None:
        names = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        self.assertIn("turns_status", names)
        self.assertIn("turns_parent", names)

    def test_upsert_updates_in_place(self) -> None:
        t = self.turn()
        db.upsert(self.conn, t)
        t.status = "done"
        t.output_tokens = 42
        db.upsert(self.conn, t)
        self.assertEqual(len(db.recent(self.conn, 10)), 1)
        self.assertEqual(db.get(self.conn, 1).status, "done")
        self.assertEqual(db.get(self.conn, 1).output_tokens, 42)

    def test_next_id_increments(self) -> None:
        self.assertEqual(db.next_id(self.conn), 1)
        db.upsert(self.conn, self.turn(1))
        self.assertEqual(db.next_id(self.conn), 2)

    def test_status_and_sandbox_are_constrained(self) -> None:
        with self.assertRaises(ValueError):
            db.upsert(self.conn, self.turn(status="nonsense"))
        with self.assertRaises(ValueError):
            db.upsert(self.conn, self.turn(sandbox="wide-open"))

    def test_by_status(self) -> None:
        db.upsert(self.conn, self.turn(1, status="pending"))
        db.upsert(self.conn, self.turn(2, status="done"))
        self.assertEqual([t.id for t in db.by_status(self.conn, "pending")], [1])

    def test_meta_roundtrip_is_exact(self) -> None:
        d = Path(self._tmp.name) / "turns" / "0001-codex-note"
        t = self.turn(session_id="thread_x", input_tokens=5)
        meta.write(d, t)
        self.assertEqual(meta.read(d).as_dict(), t.as_dict())

    def test_meta_rejects_unknown_fields(self) -> None:
        d = Path(self._tmp.name) / "turns" / "0002-codex-note"
        d.mkdir(parents=True)
        (d / "meta.json").write_text(
            json.dumps({"id": 2, "surprise": 1}), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            meta.read(d)

    def test_added_fields_are_appended_last_everywhere(self) -> None:
        """A field added after turns exist must be genuinely additive:
        appended last in FIELDS, appended last in the DDL, and in
        ADDED_FIELDS so an old meta.json still reads. `cached_input_tokens`
        (every earlier record stays true: `input_tokens` keeps meaning the
        total) and then `model_confirmed` are the newest, in that order."""
        newest = ("cached_input_tokens", "model_confirmed")
        self.assertEqual(meta.FIELDS[-2:], newest)
        for name in newest:
            self.assertIn(name, meta.ADDED_FIELDS)
        cols = [r[1] for r in self.conn.execute("PRAGMA table_info(turns)")]
        self.assertEqual(tuple(cols[-2:]), newest)
        self.assertEqual(tuple(cols), meta.FIELDS)

    def test_meta_json_predating_cached_input_tokens_reads_as_none(self) -> None:
        """None, not 0: a record from before the field does not get to claim
        that nothing was cached."""
        turn_dir = Path(self._tmp.name) / "0009-codex-note"
        turn_dir.mkdir()
        payload = self.turn(9, input_tokens=2797412).as_dict()
        del payload["cached_input_tokens"]
        (turn_dir / meta.META_FILENAME).write_text(
            json.dumps(payload), encoding="utf-8"
        )
        recovered = meta.read(turn_dir)
        self.assertIsNone(recovered.cached_input_tokens)
        self.assertEqual(recovered.input_tokens, 2797412)

    def test_cached_input_tokens_round_trips_through_meta_and_the_ledger(self) -> None:
        d = Path(self._tmp.name) / "turns" / "0004-codex-note"
        t = self.turn(4, input_tokens=2797412, cached_input_tokens=2644864)
        meta.write(d, t)
        self.assertEqual(meta.read(d).cached_input_tokens, 2644864)
        db.write_row(self.conn, t)
        row = db.get(self.conn, 4)
        self.assertEqual(row.cached_input_tokens, 2644864)
        # the total is untouched; fresh is derived, never stored
        self.assertEqual(row.input_tokens, 2797412)
        self.assertEqual(row.as_dict(), t.as_dict())
        # a turn that never learned a split stays null, not zero
        db.write_row(self.conn, self.turn(5, input_tokens=100))
        self.assertIsNone(db.get(self.conn, 5).cached_input_tokens)

    def test_meta_write_leaves_no_temp_file(self) -> None:
        d = Path(self._tmp.name) / "turns" / "0003-codex-note"
        meta.write(d, self.turn(3))
        self.assertEqual([p.name for p in d.iterdir()], ["meta.json"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
