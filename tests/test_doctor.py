"""`xo doctor` semantics (tranche 2, problems 2 and 3). Spends nothing.

Health used to require EVERY registered agent, contradicting SETUP.md's "you
need at least one"; and the ledger check opened the database read-write,
which created sidecar files on a ledger doctor was only describing and let
`sqlite3.OperationalError` escape as a traceback.

Agents are stand-ins installed into REGISTRY so the outcome does not depend
on which CLIs this machine has. Skills are reported as in sync for the same
reason -- the real skill check has its own tests (test_phase7.InstallSkills)
and the real end-to-end doctor run has test_phase7.Doctor.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import os
import sqlite3
import sys
import time
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import cowork_cmd, db, doctor_cmd, paths, skills_cmd, spawn  # noqa: E402
from xo.__main__ import build_parser  # noqa: E402
from xo.adapters import REGISTRY  # noqa: E402
from xo.adapters.base import DispatchRefused  # noqa: E402

from .test_cowork import task_xml  # noqa: E402
from .test_phase2 import FakeAdapter  # noqa: E402
from .test_phase4 import ProjectCase  # noqa: E402


class MissingAdapter:
    """An agent whose CLI is not installed."""

    def __init__(self, name: str):
        self.name = name

    def locate(self):
        raise DispatchRefused(f"{self.name} not found on PATH")


def sidecars(ledger: Path) -> list[str]:
    return [s for s in ("-wal", "-shm") if Path(str(ledger) + s).exists()]


def digest(path: Path) -> str:
    return hashlib.sha1(path.read_bytes()).hexdigest()


class DoctorCase(ProjectCase):
    """ProjectCase plus a private CODEX_HOME and a controllable REGISTRY."""

    def setUp(self) -> None:
        super().setUp()
        self.codex_home = Path(self._tmp.name) / "codex_home"
        # CLAUDE_CONFIG_DIR too: doctor asks whether an OPTIONAL skill is
        # already installed (skills_cmd.in_scope), and the developer's real
        # ~/.claude must not decide what these tests see.
        self.claude_home = Path(self._tmp.name) / "claude_home"
        self._codex = mock.patch.dict(
            os.environ,
            {
                "CODEX_HOME": str(self.codex_home),
                "CLAUDE_CONFIG_DIR": str(self.claude_home),
            },
        )
        self._codex.start()
        self._skills = mock.patch.object(
            skills_cmd, "status", return_value=(skills_cmd.IN_SYNC, "in sync (test)")
        )
        self._skills.start()

    def tearDown(self) -> None:
        self._skills.stop()
        self._codex.stop()
        super().tearDown()

    def doctor(self, registry: dict, fix: bool = False, agent: str | None = None, host: str | None = None):
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, registry, clear=True):
            with contextlib.redirect_stdout(out):
                code = doctor_cmd.run(argparse.Namespace(fix=fix, agent=agent, host=host))
        return code, out.getvalue()

    def provision_profiles(self) -> None:
        self.codex_home.mkdir(parents=True, exist_ok=True)
        for profile in doctor_cmd.profiles():
            (self.codex_home / f"{profile}.config.toml").write_text("", encoding="utf-8")


CODEX_MISSING = {"codex": MissingAdapter("codex"), "claude": FakeAdapter()}
CODEX_ONLY = {"codex": FakeAdapter(), "claude": MissingAdapter("claude")}
NOTHING = {"codex": MissingAdapter("codex"), "claude": MissingAdapter("claude")}


class OneAgentIsEnough(DoctorCase):
    def test_one_working_agent_is_healthy(self) -> None:
        code, text = self.doctor(CODEX_MISSING)
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] claude", text)
        self.assertIn("[--] codex", text)
        self.assertIn("(optional)", text)
        self.assertEqual(
            [line for line in text.splitlines() if line.startswith("  [!!]")], []
        )
        self.assertIn("healthy", text)
        self.assertNotIn("NOT healthy", text)

    def test_no_working_agent_is_unhealthy(self) -> None:
        code, text = self.doctor(NOTHING)
        self.assertEqual(code, 1)
        self.assertIn("[!!] codex", text)
        self.assertIn("[!!] claude", text)
        self.assertIn("no agent CLI is usable", text)
        self.assertIn("NOT healthy", text)

    def test_agent_flag_requires_that_agent(self) -> None:
        code, text = self.doctor(CODEX_MISSING, agent="codex")
        self.assertEqual(code, 1)
        self.assertIn("[!!] codex", text)
        self.assertIn("required by --agent codex", text)
        self.assertIn("[ok] claude", text)
        self.assertIn("NOT healthy", text)

    def test_agent_flag_passes_when_that_agent_works(self) -> None:
        code, text = self.doctor(CODEX_MISSING, agent="claude")
        self.assertEqual(code, 0, text)
        self.assertIn("[--] codex", text)

    def test_agent_flag_with_nothing_installed_names_the_asked_for_one(self) -> None:
        code, text = self.doctor(NOTHING, agent="claude")
        self.assertEqual(code, 1)
        self.assertIn("[!!] claude", text)
        self.assertIn("[--] codex", text)


class CodexProfiles(DoctorCase):
    def test_missing_profiles_are_fixable_when_codex_is_in_use(self) -> None:
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[fx] xo-reviewer", text)
        self.assertIn("`xo doctor --fix`", text)
        self.assertIn("NOT healthy -- run `xo doctor --fix`", text)

    def test_missing_profiles_are_optional_without_codex(self) -> None:
        code, text = self.doctor(CODEX_MISSING)
        self.assertEqual(code, 0, text)
        self.assertIn("[--] xo-reviewer", text)
        self.assertIn("codex not in use", text)

    def test_missing_profiles_stay_fixable_when_codex_is_installed_but_not_asked_for(self) -> None:
        # `--agent claude` narrows which AGENT is required; it does not
        # hide a repairable codex misconfiguration on a machine that has
        # codex. Reviewed 2026-09-03: an earlier version shrugged here.
        both = {"codex": FakeAdapter(), "claude": FakeAdapter()}
        for agent in ("claude", None):
            code, text = self.doctor(both, agent=agent)
            self.assertEqual(code, 1, (agent, text))
            self.assertIn("[fx] xo-reviewer", text)
        code, text = self.doctor(CODEX_MISSING, agent="claude")
        self.assertEqual(code, 0, text)
        self.assertIn("[--] xo-reviewer", text)

    def test_missing_profiles_are_fixable_when_codex_is_asked_for(self) -> None:
        # Not installed, but named: the profile check is part of "is codex
        # ready", so it fails alongside the missing binary.
        code, text = self.doctor(CODEX_MISSING, agent="codex")
        self.assertEqual(code, 1)
        self.assertIn("[fx] xo-reviewer", text)
        self.assertIn("[!!] codex", text)
        self.assertIn("`xo doctor --fix` repairs the [fx] lines", text)

    def test_fix_creates_them_and_the_run_turns_healthy(self) -> None:
        code, text = self.doctor(CODEX_ONLY, fix=True)
        self.assertEqual(code, 0, text)
        self.assertIn("(created)", text)
        for profile in doctor_cmd.profiles():
            self.assertTrue((self.codex_home / f"{profile}.config.toml").is_file())

    def test_fix_leaves_a_profile_that_appeared_since_the_check_alone(self) -> None:
        # The race the "x" mode exists for: the check said missing, the file
        # exists by the time we write. Declining to clobber the operator's
        # pinned model is the DESIRED outcome, so it is [ok], not a failure.
        self.codex_home.mkdir(parents=True, exist_ok=True)
        pinned = "# operator's own\nmodel = \"pinned\"\n"
        for profile in doctor_cmd.profiles():
            (self.codex_home / f"{profile}.config.toml").write_text(pinned, encoding="utf-8")

        real_is_file = Path.is_file

        def blind_to_profiles(self_path: Path) -> bool:
            if self_path.name.endswith(".config.toml"):
                return False
            return real_is_file(self_path)

        with mock.patch.object(Path, "is_file", blind_to_profiles):
            code, text = self.doctor(CODEX_ONLY, fix=True)
        self.assertNotIn("could not create", text)
        for profile in doctor_cmd.profiles():
            self.assertIn(f"[ok] {profile}", text)
            self.assertEqual(
                (self.codex_home / f"{profile}.config.toml").read_text(encoding="utf-8"),
                pinned,
                "doctor --fix clobbered the operator's profile",
            )
        self.assertIn("already present", text)
        self.assertEqual(code, 0, text)

    def test_provisioned_profiles_are_ok_either_way(self) -> None:
        self.provision_profiles()
        for registry in (CODEX_ONLY, CODEX_MISSING):
            code, text = self.doctor(registry)
            self.assertEqual(code, 0, text)
            self.assertIn("[ok] xo-reviewer", text)


class LedgerInspection(DoctorCase):
    """Doctor inspects the ledger; it never opens it read-write."""

    def setUp(self) -> None:
        super().setUp()
        self.provision_profiles()
        self.ledger = paths.ledger_path(self.project)

    def test_a_valid_ledger_is_inspected_read_only(self) -> None:
        self.make_pending(1)
        self.assertEqual(sidecars(self.ledger), [], "precondition: no live connection")
        before = digest(self.ledger)
        with mock.patch.object(db, "connect", side_effect=AssertionError("doctor opened read-write")):
            code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertIn("(1 pending)", text)
        self.assertEqual(digest(self.ledger), before)
        self.assertEqual(sidecars(self.ledger), [], "doctor left WAL sidecars behind")

    def test_a_ledger_someone_else_holds_open_is_still_read_not_written(self) -> None:
        # A live read-write connection owns the sidecars; doctor must join
        # its locking (mode=ro) rather than read around it, and must not
        # write. The pending row is committed only after doctor opens
        # nothing of its own, which the digest check proves.
        self.make_pending(1)
        holder = db.connect(self.ledger)
        try:
            self.assertEqual(sorted(sidecars(self.ledger)), ["-shm", "-wal"])
            with mock.patch.object(db, "connect", side_effect=AssertionError("doctor opened read-write")):
                code, text = self.doctor(CODEX_ONLY)
        finally:
            holder.close()
        self.assertEqual(code, 0, text)
        self.assertIn("(1 pending)", text)

    def test_a_malformed_ledger_is_a_line_not_a_traceback(self) -> None:
        garbage = b"this is not a database at all " * 64
        self.ledger.write_bytes(garbage)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] ledger", text)
        self.assertIn("file is not a database", text)
        self.assertIn("xo reindex", text)
        self.assertEqual(self.ledger.read_bytes(), garbage, "doctor changed the file")
        self.assertEqual(sidecars(self.ledger), [])

    def test_an_unopenable_ledger_is_a_line_not_a_traceback(self) -> None:
        # The reviewer's sandbox hit exactly this; a locked or unreadable
        # file reaches doctor the same way.
        boom = sqlite3.OperationalError("unable to open database file")
        with mock.patch.object(db, "connect_readonly", side_effect=boom):
            code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] ledger", text)
        self.assertIn("unable to open database file", text)

    def test_a_stale_schema_is_reported_read_only(self) -> None:
        conn = sqlite3.connect(self.ledger)
        try:
            conn.execute("DROP TABLE turns")
            conn.execute("CREATE TABLE turns (id INTEGER PRIMARY KEY)")
            conn.commit()
        finally:
            conn.close()
        before = digest(self.ledger)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] ledger", text)
        self.assertIn("stale", text)
        self.assertEqual(digest(self.ledger), before)


class CoworkSection(DoctorCase):
    """The `cowork` section: present only when `xo-cowork` is installed.

    Every launch goes through the mocked `cowork_cmd._run` and the
    dispatcher template is a fake file, so nothing here queries or
    registers a Scheduled Task on the machine running the suite.
    """

    def setUp(self) -> None:
        super().setUp()
        self.provision_profiles()
        self.template = Path(self._tmp.name) / "template" / "dispatcher.ps1"
        self.template.parent.mkdir(parents=True, exist_ok=True)
        self.template.write_text("# dispatcher\r\n", encoding="utf-8", newline="")
        # Every launch is mocked. By default they all succeed, and the
        # `schtasks /query ... /xml` one answers with a task that runs THIS
        # machine's dispatcher -- what a provisioned bridge looks like.
        self.results: dict[str, tuple[int | None, str]] = {}

        def launch(argv, cwd=None):
            argv = [str(a) for a in argv]
            for key, result in self.results.items():
                if any(key in a for a in argv):
                    return result
            if "/xml" in argv:
                return 0, task_xml(cowork_cmd.dispatcher_path())
            return 0, ""

        self.run = mock.MagicMock(side_effect=launch)
        self.scope = mock.patch.object(skills_cmd, "in_scope", return_value=True)
        self.patches = [
            self.scope,
            mock.patch.object(cowork_cmd, "dispatcher_template", lambda: self.template),
            mock.patch.object(cowork_cmd, "_run", self.run),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        super().tearDown()

    def provision_bridge(self) -> None:
        """Everything the [fx] lines check, present and current."""
        cowork_cmd.ensure_layout()
        cowork_cmd.ensure_dispatcher()
        (cowork_cmd.scratch_dir() / ".git").mkdir(parents=True, exist_ok=True)

    def beat(self, age: float) -> None:
        path = cowork_cmd.heartbeat_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("now", encoding="utf-8")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))

    def launched(self) -> list[list[str]]:
        return [list(call.args[0]) for call in self.run.call_args_list]

    def test_section_is_absent_when_the_skill_is_not_installed(self) -> None:
        # The real in_scope: nothing is installed under this test's temp
        # CLAUDE_CONFIG_DIR, so the opt-in was never made.
        self.scope.stop()
        try:
            code, text = self.doctor(CODEX_ONLY)
        finally:
            self.scope.start()
        self.assertEqual(code, 0, text)
        for label in ("scheduled task", "heartbeat", "dispatcher"):
            self.assertNotIn(label, text)
        self.run.assert_not_called()

    def test_a_provisioned_bridge_is_all_ok(self) -> None:
        self.provision_bridge()
        self.beat(2)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertIn("cowork", text)
        for label in ("layout", "dispatcher", "scheduled task", "heartbeat", "scratch"):
            self.assertIn(f"[ok] {label}", text)
        self.assertIn(paths.key_for(cowork_cmd.scratch_dir()), text)

    def test_missing_pieces_are_fixable(self) -> None:
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[fx] layout", text)
        self.assertIn("[fx] dispatcher", text)
        self.assertIn("[fx] scratch", text)
        self.assertIn("`xo doctor --fix`", text)

    def test_a_stale_dispatcher_is_fixable(self) -> None:
        self.provision_bridge()
        cowork_cmd.dispatcher_path().write_text(
            "# an older build\r\n", encoding="utf-8", newline=""
        )
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[fx] dispatcher", text)
        self.assertIn("differs", text)

    def test_a_missing_template_is_a_line_not_a_traceback(self) -> None:
        self.provision_bridge()
        self.template.unlink()
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] dispatcher", text)
        self.assertIn("could not be read", text)

    def test_fix_repairs_layout_dispatcher_and_scratch(self) -> None:
        code, text = self.doctor(CODEX_ONLY, fix=True)
        self.assertEqual(code, 0, text)
        for name in cowork_cmd.LAYOUT:
            self.assertTrue((cowork_cmd.cowork_dir() / name).is_dir(), name)
        self.assertEqual(
            cowork_cmd.dispatcher_path().read_bytes(), self.template.read_bytes()
        )
        self.assertIn("[ok] layout", text)
        self.assertIn("[ok] dispatcher", text)
        # git is mocked, so what is asserted is that --fix RAN it, with the
        # absolute path spawn.git_exe resolves.
        git = spawn.git_exe()
        self.assertTrue(Path(git).is_absolute(), git)
        self.assertIn([git, "init", "-b", "main"], self.launched())
        self.assertIn(
            [git, "commit", "--allow-empty", "-m", "scratch anchor"], self.launched()
        )

    def test_fix_never_registers_the_scheduled_task(self) -> None:
        # Every launch fails, the task query included: nothing is registered.
        self.run.side_effect = lambda argv, cwd=None: (
            1,
            "ERROR: cannot find the file specified.",
        )
        code, text = self.doctor(CODEX_ONLY, fix=True)
        self.assertEqual(code, 1)
        self.assertIn("[!!] scheduled task", text)
        self.assertIn("xo cowork setup", text)
        for argv in self.launched():
            self.assertNotIn("/create", argv)
            self.assertNotIn("/run", argv)

    def test_a_task_that_runs_something_else_is_named_and_unhealthy(self) -> None:
        self.provision_bridge()
        self.beat(2)
        self.results["/xml"] = (0, task_xml(Path(r"C:\elsewhere\dispatcher.ps1")))
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] scheduled task", text)
        self.assertIn("registered but runs", text)
        self.assertIn("elsewhere", text)
        self.assertIn("xo cowork setup", text)

    def test_a_task_limited_to_ac_power_is_named_and_unhealthy(self) -> None:
        self.provision_bridge()
        self.beat(2)
        self.results["/xml"] = (
            0,
            task_xml(cowork_cmd.dispatcher_path(), on_battery=False),
        )
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] scheduled task", text)
        self.assertIn("only on AC power", text)
        self.assertIn("xo cowork setup", text)

    def test_a_pre_tray_task_is_named_out_of_date(self) -> None:
        self.provision_bridge()
        self.beat(2)
        self.results["/xml"] = (0, task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] scheduled task", text)
        self.assertIn("out of date", text)
        self.assertIn("shows a console window", text)
        self.assertIn("xo cowork setup", text)

    def test_a_fresh_heartbeat_from_a_dead_process_is_not_running(self) -> None:
        self.provision_bridge()
        self.beat(1)
        cowork_cmd.heartbeat_path().write_text("t pid=99999 start=1", encoding="utf-8")
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: None):
            code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertIn("[--] heartbeat", text)

    def test_a_live_heartbeat_names_its_pid(self) -> None:
        self.provision_bridge()
        cowork_cmd.heartbeat_path().write_text("t pid=812 start=5", encoding="utf-8")
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: 5):
            code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] heartbeat", text)
        self.assertIn("pid 812", text)

    def test_a_pause_is_reported_and_never_unhealthy(self) -> None:
        self.provision_bridge()
        self.beat(2)
        cowork_cmd.paused_path().write_text("paused", encoding="utf-8")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertIn("[--] paused", text)
        self.assertIn("Resume", text)

    def test_a_failing_query_is_not_registered(self) -> None:
        self.provision_bridge()
        self.results["/xml"] = (1, "ERROR: The system cannot find the file specified.")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[!!] scheduled task", text)
        self.assertIn("not registered", text)
        # The query is machine-readable, not the localized table.
        self.assertIn(
            ["/query", "/tn", "xo dispatcher", "/xml"],
            [argv[1:] for argv in self.launched()],
        )

    def test_a_scratch_without_a_commit_is_fixable(self) -> None:
        self.provision_bridge()  # leaves a .git and nothing else
        self.results["rev-parse"] = (128, "fatal: unknown revision 'HEAD'")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("[fx] scratch", text)
        self.assertIn("`xo doctor --fix`", text)

    def test_fix_reports_a_conflicting_layout_entry_and_keeps_going(self) -> None:
        base = cowork_cmd.cowork_dir()
        base.mkdir(parents=True, exist_ok=True)
        (base / "inbox").write_text("not a directory", encoding="utf-8")
        code, text = self.doctor(CODEX_ONLY, fix=True)
        self.assertEqual(code, 1)
        self.assertIn("[!!] layout", text)
        self.assertIn(str(base / "inbox"), text)
        for name in ("outbox", "requests", "bin"):
            self.assertTrue((base / name).is_dir(), name)

    def test_an_idle_heartbeat_is_optional_never_unhealthy(self) -> None:
        self.provision_bridge()
        for age in (cowork_cmd.HEARTBEAT_FRESH + 60, None):
            with self.subTest(age=age):
                if age is None:
                    cowork_cmd.heartbeat_path().unlink(missing_ok=True)
                else:
                    self.beat(age)
                code, text = self.doctor(CODEX_ONLY)
                self.assertEqual(code, 0, text)
                self.assertIn("[--] heartbeat", text)
                self.assertIn("Start -> xo dispatcher", text)


class ReadOnlyConnection(ProjectCase):
    """`db.connect_readonly` on its own."""

    def test_refuses_writes(self) -> None:
        conn = db.connect_readonly(paths.ledger_path(self.project))
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("INSERT INTO turns (id) VALUES (1)")
        finally:
            conn.close()

    def test_does_not_create_a_missing_ledger(self) -> None:
        missing = Path(self._tmp.name) / "nowhere" / "ledger.db"
        with self.assertRaises(sqlite3.OperationalError):
            db.connect_readonly(missing)
        self.assertFalse(missing.exists())
        self.assertFalse(missing.parent.exists())


class CliSurface(ProjectCase):
    def test_agent_choices_and_no_viewer_on_both_sides(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["--no-viewer", "doctor", "--agent", "codex"])
        self.assertEqual((args.command, args.agent, args.no_viewer), ("doctor", "codex", True))
        args = parser.parse_args(["doctor", "--agent", "claude", "--no-viewer"])
        self.assertEqual((args.agent, args.no_viewer), ("claude", True))
        args = parser.parse_args(["doctor", "--fix"])
        self.assertEqual((args.agent, args.fix), (None, True))
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["doctor", "--agent", "copilot"])


# The shape of $CODEX_HOME/models_cache.json, trimmed from the real file
# (2026-10-09).
CATALOG = {"models": [
    {"slug": "gpt-6.1-sol", "description": "Latest workhorse model.", "visibility": "list", "priority": 1},
    {"slug": "gpt-6-sol", "description": "Previous generation workhorse model.", "visibility": "list", "priority": 3},
    {"slug": "gpt-6-luna", "description": "Fast and affordable model for easier tasks.", "visibility": "list", "priority": 4},
    {"slug": "gpt-5.6-terra", "description": "Older balanced model for straightforward work.", "visibility": "list", "priority": 8},
    {"slug": "gpt-5.5", "description": "Legacy coding model.", "visibility": "hide", "priority": 13},
    {"slug": "memory4-dream", "description": "Background model.", "visibility": "hide", "priority": 3},
]}


class CodexModelPins(DoctorCase):
    """Advisory lines when a codex profile's pin has aged, judged by Codex's
    own model list. Never unhealthy: an aged pin still runs."""

    def setUp(self) -> None:
        super().setUp()
        self.provision_profiles()
        (self.codex_home / "config.toml").write_text('model = "gpt-6-astra"\n', encoding="utf-8")
        import json
        (self.codex_home / "models_cache.json").write_text(json.dumps(CATALOG), encoding="utf-8")

    def pin(self, profile: str, model: str) -> None:
        (self.codex_home / f"{profile}.config.toml").write_text(
            f'model = "{model}"\n', encoding="utf-8")

    def pin_all(self, model: str) -> None:
        for profile in doctor_cmd.profiles():
            self.pin(profile, model)

    def test_current_pins_say_nothing_extra_and_show_their_model(self) -> None:
        self.pin_all("gpt-6-sol")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertNotIn("pins ", text)
        self.assertIn("(gpt-6-sol)", text)

    def test_an_older_model_is_named_with_codexs_words_and_the_current_ones(self) -> None:
        self.pin_all("gpt-6-sol")
        self.pin("xo-admin", "gpt-5.6-terra")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        line = next(ln for ln in text.splitlines() if "pins gpt-5.6-terra" in ln)
        self.assertTrue(line.startswith("  [--] xo-admin"), line)
        self.assertIn("Older balanced model", line)
        self.assertIn("current: gpt-6.1-sol, gpt-6-sol, gpt-6-luna", line)

    def test_hidden_and_unlisted_models_are_named(self) -> None:
        self.pin_all("gpt-6-sol")
        self.pin("xo-admin", "gpt-5.5")
        self.pin("xo-executor", "gpt-4-ancient")
        _, text = self.doctor(CODEX_ONLY)
        self.assertIn("pins gpt-5.5: Codex hides it", text)
        self.assertIn("pins gpt-4-ancient: Codex no longer lists it", text)

    def test_a_profile_with_no_pin_follows_codex_desktop(self) -> None:
        self.pin_all("gpt-6-sol")
        (self.codex_home / "xo-executor.config.toml").write_text("# no pin\n", encoding="utf-8")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertIn("pins no model, so it runs whatever Codex Desktop last picked "
                      "(config.toml: gpt-6-astra)", text)

    def test_the_default_profile_is_checked_too(self) -> None:
        import json
        self.pin_all("gpt-6-sol")
        self.pin("xo-default", "gpt-5.6-terra")
        config_path = paths.config_path()
        data = json.loads(config_path.read_text(encoding="utf-8"))
        data["default_profiles"] = {"codex": "xo-default"}
        config_path.write_text(json.dumps(data), encoding="utf-8")
        _, text = self.doctor(CODEX_ONLY)
        self.assertIn("[--] xo-default", text)

    def test_no_catalog_means_no_age_claims(self) -> None:
        (self.codex_home / "models_cache.json").unlink()
        self.pin_all("gpt-5.6-terra")
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        self.assertNotIn("pins gpt-5.6-terra", text)

    def test_nothing_is_said_when_codex_is_not_in_play(self) -> None:
        self.pin_all("gpt-5.6-terra")
        _, text = self.doctor(CODEX_MISSING)
        self.assertNotIn("pins gpt-5.6-terra", text)
