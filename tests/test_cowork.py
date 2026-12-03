"""`xo cowork setup` -- the Cowork bridge, provisioned per machine.

Spends nothing, and -- more to the point -- CHANGES nothing on the machine
running it: every process launch goes through `cowork_cmd._run`, which is
mocked here, so no Scheduled Task is ever registered, no shortcut written
and no git repository created outside the temporary XO_HOME. The dispatcher
template is a fake file for the same reason: this suite must pass before the
real `extras/cowork/dispatcher.ps1` exists, and must not silently start
testing the repo's copy afterwards.

Run: python -m unittest tests.test_cowork -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree
from xml.sax.saxutils import escape

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import config, cowork_cmd, paths, skills_cmd, spawn  # noqa: E402
from xo.__main__ import build_parser, main  # noqa: E402

from .test_phase4 import ProjectCase  # noqa: E402

FAKE_GIT = r"C:\fake\bin\git.exe"
# Kept before CoworkCase patches it out, for the tests of the check itself.
REAL_VERIFY_STARTED = cowork_cmd.verify_started
TEMPLATE_V1 = "# dispatcher v1\r\nWrite-Host 'one'\r\n"
TEMPLATE_V2 = "# dispatcher v2\r\nWrite-Host 'two'\r\n"


def task_xml(dispatcher: Path, on_battery: bool = True, legacy: bool = False) -> str:
    """What `schtasks /query /tn ... /xml` prints, trimmed to what is read.

    By default, the shape `cowork_cmd.task_definition` registers.
    `on_battery=False` leaves the two power settings out, which is what a
    plain `schtasks /create` amounts to: the schema defaults both to true.
    `legacy=True` is the pre-tray registration: a minimized PowerShell,
    no logon trigger, a 5-minute trigger, no time-limit element (so the
    72-hour default). The action is the generated one with `dispatcher` in
    place of this machine's dispatcher path.
    """
    battery = (
        "<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>"
        "<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>"
        if on_battery
        else ""
    )
    if legacy:
        return (
            '<?xml version="1.0" encoding="UTF-16"?>'
            '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
            f"<Settings>{battery}<Enabled>true</Enabled></Settings>"
            "<Triggers><TimeTrigger><Repetition><Interval>PT5M</Interval>"
            "</Repetition></TimeTrigger></Triggers><Actions><Exec>"
            "<Command>powershell</Command>"
            f"<Arguments>-NoProfile -WindowStyle Minimized -File {dispatcher}</Arguments>"
            "</Exec></Actions></Task>"
        )
    arguments = subprocess.list2cmdline([*cowork_cmd.launch_arguments()[:-1], str(dispatcher)])
    return (
        '<?xml version="1.0" encoding="UTF-16"?>'
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        "<Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger>"
        "<TimeTrigger><Enabled>true</Enabled><Repetition>"
        f"<Interval>PT{cowork_cmd.TASK_INTERVAL_MINUTES}M</Interval>"
        "</Repetition></TimeTrigger></Triggers>"
        f"<Settings>{battery}<WakeToRun>false</WakeToRun>"
        "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit></Settings><Actions><Exec>"
        f"<Command>{escape(cowork_cmd.conhost_exe())}</Command>"
        f"<Arguments>{escape(arguments)}</Arguments>"
        "</Exec></Actions></Task>"
    )


def _parse(line: str) -> list[str]:
    """CommandLineToArgvW's rules in Python -- the inverse of list2cmdline.

    Used to prove the printed `--no-task` lines are not merely *readable*
    but parse back to the exact argv the command would have run.
    """
    args: list[str] = []
    cur: list[str] = []
    started = in_quotes = False
    slashes = 0
    for ch in line:
        if ch == "\\":
            slashes += 1
            continue
        if ch == '"':
            cur.append("\\" * (slashes // 2))
            if slashes % 2:
                cur.append('"')
            else:
                in_quotes = not in_quotes
            slashes = 0
            started = True
            continue
        cur.append("\\" * slashes)
        if slashes:
            started = True
        slashes = 0
        if ch in " 	" and not in_quotes:
            if started:
                args.append("".join(cur))
            cur, started = [], False
            continue
        cur.append(ch)
        started = True
    cur.append("\\" * slashes)
    if started or slashes:
        args.append("".join(cur))
    return args


class Recorder:
    """Stands in for `cowork_cmd._run`: records argv, launches nothing."""

    def __init__(self) -> None:
        self.calls: list[tuple[list[str], Path | None]] = []
        self.results: dict[str, tuple[int | None, str]] = {}

    def __call__(self, argv, cwd=None):
        self.calls.append(([str(a) for a in argv], cwd))
        for key, result in self.results.items():
            if any(key in str(a) for a in argv):
                return result
        return 0, ""

    def argv_matching(self, needle: str) -> list[list[str]]:
        return [argv for argv, _ in self.calls if any(needle in a for a in argv)]


class CoworkCase(ProjectCase):
    """Temp XO_HOME, a fake template, and every launch mocked."""

    def setUp(self) -> None:
        super().setUp()
        tmp = Path(self._tmp.name)
        self.claude_home = tmp / "claude_home"
        self.appdata = tmp / "appdata"
        self._env2 = mock.patch.dict(
            os.environ,
            {"CLAUDE_CONFIG_DIR": str(self.claude_home), "APPDATA": str(self.appdata)},
        )
        self._env2.start()

        self.template = tmp / "template" / "dispatcher.ps1"
        self.template.parent.mkdir(parents=True, exist_ok=True)
        self.template.write_text(TEMPLATE_V1, encoding="utf-8", newline="")
        self.shortcut_script = self.template.parent / "make-shortcut.ps1"
        self.shortcut_script.write_text("param()\r\n", encoding="utf-8", newline="")

        self.run = Recorder()
        self.patches = [
            mock.patch.object(cowork_cmd, "dispatcher_template", lambda: self.template),
            mock.patch.object(cowork_cmd, "shortcut_script", lambda: self.shortcut_script),
            mock.patch.object(cowork_cmd, "_run", self.run),
            # No real dispatcher ever starts here, so no heartbeat will
            # appear; tests that care about the check patch it themselves.
            mock.patch.object(cowork_cmd, "verify_started", lambda previous: 4242),
            mock.patch.object(spawn, "git_exe", lambda: FAKE_GIT),
            # The suite must never launch anything through another door.
            mock.patch.object(
                subprocess, "run", side_effect=AssertionError("a real process was launched")
            ),
            mock.patch.object(skills_cmd, "in_scope", return_value=False),
            mock.patch.object(skills_cmd, "install", return_value=[]),
            mock.patch.object(skills_cmd, "build_id", return_value="abcd1234"),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self.patches):
            patch.stop()
        self._env2.stop()
        super().tearDown()

    def setup(self, *argv: str) -> tuple[int, str]:
        args = build_parser().parse_args(["cowork", "setup", *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cowork_cmd.run(args)
        return code, out.getvalue()


class Layout(CoworkCase):
    def test_creates_the_four_directories(self) -> None:
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        for name in cowork_cmd.LAYOUT:
            self.assertTrue((cowork_cmd.cowork_dir() / name).is_dir(), name)
        self.assertIn("[ok] layout", text)
        self.assertIn("created", text)

    def test_second_run_reports_everything_current(self) -> None:
        self.setup()
        # git is mocked, so stand in for what the real one leaves behind.
        (cowork_cmd.scratch_dir() / ".git").mkdir(parents=True, exist_ok=True)
        self.run.calls.clear()
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertIn("current: inbox, outbox, requests, bin", text)
        self.assertIn("dispatcher.ps1  (current)", text)
        # The scratch line names the slug, not a second `git init`.
        self.assertEqual(self.run.argv_matching("init"), [])
        self.assertIn(paths.key_for(cowork_cmd.scratch_dir()), text)


    def test_a_conflicting_layout_entry_is_a_line_not_a_traceback(self) -> None:
        base = cowork_cmd.cowork_dir()
        base.mkdir(parents=True, exist_ok=True)
        (base / "inbox").write_text("not a directory", encoding="utf-8")
        code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] layout", text)
        self.assertIn(str(base / "inbox"), text)
        # And it did not stop at the first one.
        for name in ("outbox", "requests", "bin"):
            self.assertTrue((base / name).is_dir(), name)
        self.assertIn("did not complete", text)


class Dispatcher(CoworkCase):
    def test_written_from_the_template_byte_for_byte(self) -> None:
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(
            cowork_cmd.dispatcher_path().read_bytes(), self.template.read_bytes()
        )
        self.assertIn("(created)", text)

    def test_updated_when_the_template_changes(self) -> None:
        self.setup()
        self.template.write_text(TEMPLATE_V2, encoding="utf-8", newline="")
        self.assertEqual(cowork_cmd.dispatcher_state(), "differs")
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertIn("(updated)", text)
        self.assertEqual(
            cowork_cmd.dispatcher_path().read_text(encoding="utf-8", newline=""),
            TEMPLATE_V2,
        )

    def test_a_missing_template_is_a_line_not_a_traceback(self) -> None:
        self.template.unlink()
        code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] dispatcher", text)
        self.assertIn("could not be read", text)
        self.assertIn("did not complete", text)


class Scratch(CoworkCase):
    def test_missing_scratch_is_initialized_with_the_absolute_git(self) -> None:
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        scratch = cowork_cmd.scratch_dir()
        self.assertEqual(scratch, paths.xo_home() / "cowork" / "scratch")
        self.assertTrue(scratch.is_dir())
        init = self.run.argv_matching("init")
        commit = self.run.argv_matching("--allow-empty")
        self.assertEqual(init, [[FAKE_GIT, "init", "-b", "main"]])
        self.assertEqual(
            commit, [[FAKE_GIT, "commit", "--allow-empty", "-m", "scratch anchor"]]
        )
        # Both run INSIDE the scratch directory, or they anchor nothing.
        for argv, cwd in self.run.calls:
            if argv[0] == FAKE_GIT:
                self.assertEqual(cwd, scratch)
        self.assertIn(paths.key_for(scratch), text)

    def test_an_existing_repo_is_left_alone(self) -> None:
        scratch = cowork_cmd.scratch_dir()
        (scratch / ".git").mkdir(parents=True)
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.run.argv_matching("init"), [])
        self.assertIn("[ok] scratch", text)

    def test_a_failing_git_is_reported_and_exits_one(self) -> None:
        self.run.results["--allow-empty"] = (128, "Author identity unknown")
        code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] scratch", text)
        self.assertIn("Author identity unknown", text)

    def test_a_failed_commit_is_not_ready_and_the_rerun_retries_the_commit(self) -> None:
        # `git init` leaves .git behind even when the commit fails for want
        # of an identity, so "there is a .git" is not readiness.
        self.run.results["--allow-empty"] = (128, "Author identity unknown")
        self.run.results["rev-parse"] = (128, "unknown revision")
        code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] scratch", text)
        self.assertIn("commit failed", text)
        self.assertIn("Author identity unknown", text)
        scratch = cowork_cmd.scratch_dir()
        self.assertTrue(scratch.is_dir())  # left for the next run
        (scratch / ".git").mkdir(parents=True, exist_ok=True)

        # Second run: the identity is set now, so only the commit is retried.
        self.run.results.pop("--allow-empty")
        self.run.calls.clear()
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] scratch", text)
        self.assertEqual(self.run.argv_matching("init"), [])
        self.assertEqual(
            self.run.argv_matching("--allow-empty"),
            [[FAKE_GIT, "commit", "--allow-empty", "-m", "scratch anchor"]],
        )

    def test_readiness_is_a_commit_not_a_dot_git_directory(self) -> None:
        (cowork_cmd.scratch_dir() / ".git").mkdir(parents=True)
        self.run.results["rev-parse"] = (128, "unknown revision")
        self.assertFalse(cowork_cmd.scratch_ready())
        self.run.results.pop("rev-parse")
        self.assertTrue(cowork_cmd.scratch_ready())


class ScratchFlag(CoworkCase):
    def test_persists_the_key_and_preserves_the_rest_of_config(self) -> None:
        config_path = paths.config_path()
        config_path.write_text(
            json.dumps({"default_agent": "claude", "viewer_port": 12345}),
            encoding="utf-8",
        )
        chosen = Path(self._tmp.name) / "anchor"
        code, text = self.setup("--scratch", str(chosen))
        self.assertEqual(code, 0, text)
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["cowork_scratch"], str(chosen))
        self.assertEqual(raw["default_agent"], "claude")
        self.assertEqual(raw["viewer_port"], 12345)
        # And the rest of the run provisions the path just chosen.
        self.assertEqual(config.defaults()["cowork_scratch"], str(chosen))
        self.assertTrue(chosen.is_dir())
        self.assertIn(str(chosen), text)

    def test_creates_config_when_there_is_none(self) -> None:
        paths.config_path().unlink()
        chosen = Path(self._tmp.name) / "anchor2"
        code, text = self.setup("--scratch", str(chosen))
        self.assertEqual(code, 0, text)
        raw = json.loads(paths.config_path().read_text(encoding="utf-8"))
        self.assertEqual(raw, {"cowork_scratch": str(chosen)})

    def test_without_the_flag_config_is_never_written(self) -> None:
        before = paths.config_path().read_bytes()
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(paths.config_path().read_bytes(), before)


def definition_values(xml: str) -> dict[str, str]:
    """First text per local tag name, from a task definition."""
    text = xml.split("?>", 1)[-1]
    values: dict[str, str] = {}
    for node in ElementTree.fromstring(text).iter():
        tag = node.tag.rsplit("}", 1)[-1]
        if node.text and node.text.strip():
            values.setdefault(tag, node.text.strip())
    return values


class ScheduledTask(CoworkCase):
    def test_registers_the_task_from_its_xml_definition(self) -> None:
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        create = self.run.argv_matching("/create")
        self.assertEqual(len(create), 1)
        argv = create[0]
        self.assertTrue(argv[0].lower().endswith("schtasks.exe"), argv[0])
        self.assertTrue(Path(argv[0]).is_absolute())
        self.assertEqual(
            argv[1:],
            ["/create", "/tn", "xo dispatcher", "/xml", str(cowork_cmd.task_xml_path()), "/f"],
        )
        # The file schtasks reads: UTF-16 with a BOM, as declared.
        raw = cowork_cmd.task_xml_path().read_bytes()
        self.assertTrue(raw.startswith(b"\xff\xfe"), raw[:4])
        self.assertEqual(raw.decode("utf-16"), cowork_cmd.task_definition())
        # Created, THEN started.
        self.assertEqual(
            self.run.argv_matching("/run"),
            [[argv[0], "/run", "/tn", "xo dispatcher"]],
        )
        order = [call for call, _ in self.run.calls]
        self.assertLess(order.index(argv), order.index(self.run.argv_matching("/run")[0]))

    def test_the_action_is_a_headless_conhost_running_this_dispatcher(self) -> None:
        values = definition_values(cowork_cmd.task_definition())
        self.assertEqual(values["Command"], cowork_cmd.conhost_exe())
        self.assertTrue(Path(cowork_cmd.conhost_exe()).is_absolute())
        self.assertEqual(
            _parse(values["Arguments"].replace("&quot;", '"')), cowork_cmd.launch_arguments()
        )
        launch = cowork_cmd.launch_arguments()
        self.assertEqual(launch[:2], ["--headless", cowork_cmd.powershell_exe()])
        self.assertEqual(launch[-2:], ["-File", str(cowork_cmd.dispatcher_path())])
        self.assertIn("-NoProfile", launch)
        self.assertNotIn("-WindowStyle", launch)

    def test_the_definition_never_wakes_the_machine_and_runs_on_battery(self) -> None:
        values = definition_values(cowork_cmd.task_definition())
        self.assertEqual(values["WakeToRun"], "false")
        self.assertEqual(values["StartWhenAvailable"], "false")
        self.assertEqual(values["DisallowStartIfOnBatteries"], "false")
        self.assertEqual(values["StopIfGoingOnBatteries"], "false")
        self.assertEqual(values["ExecutionTimeLimit"], "PT0S")
        self.assertEqual(values["MultipleInstancesPolicy"], "IgnoreNew")
        self.assertEqual(values["LogonType"], "InteractiveToken")
        self.assertEqual(values["Interval"], f"PT{cowork_cmd.TASK_INTERVAL_MINUTES}M")
        # And it reads back as a task with nothing wrong with it.
        self.assertEqual(cowork_cmd.task_problems(cowork_cmd.task_definition()), [])

    def test_the_logon_trigger_names_this_user(self) -> None:
        # A logon trigger with no user is "any user" -- admin only.
        with mock.patch.dict(os.environ, {"USERDOMAIN": "BOX", "USERNAME": "it's me"}):
            xml = cowork_cmd.task_definition()
        root = ElementTree.fromstring(xml.split("?>", 1)[-1])
        users = [n.text for n in root.iter() if n.tag.endswith("}UserId")]
        self.assertEqual(users, ["BOX\\it's me", "BOX\\it's me"])

    def test_creates_the_start_menu_shortcut_through_the_script(self) -> None:
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        shortcut = self.run.argv_matching("make-shortcut.ps1")
        self.assertEqual(len(shortcut), 1)
        argv = shortcut[0]
        self.assertEqual(argv[0], cowork_cmd.powershell_exe())
        # An argv list, never a -Command string: subprocess quotes, we do not.
        self.assertNotIn("-Command", argv)
        self.assertEqual(argv[argv.index("-File") + 1], str(self.shortcut_script))
        self.assertIn(str(cowork_cmd.shortcut_path()), argv)
        # The same windowless launch as the task.
        self.assertEqual(argv[argv.index("-Target") + 1], cowork_cmd.conhost_exe())
        self.assertEqual(
            argv[argv.index("-Arguments") + 1],
            subprocess.list2cmdline(cowork_cmd.launch_arguments()),
        )
        self.assertIn("xo dispatcher.lnk", str(cowork_cmd.shortcut_path()))
        self.assertIn(str(self.appdata), str(cowork_cmd.shortcut_path()))

    def test_a_hostile_shortcut_path_is_one_verbatim_argv_element(self) -> None:
        # $(...) is command substitution and ' breaks PowerShell quoting: a
        # -Command string built from these executes them. An argv element
        # cannot.
        nasty = Path(self._tmp.name) / "it's $(calc) dir"
        with mock.patch.dict(os.environ, {"APPDATA": str(nasty)}):
            link = cowork_cmd.shortcut_path()
            code, text = self.setup()
            self.assertEqual(code, 0, text)
            argv = self.run.argv_matching("make-shortcut.ps1")[0]
        self.assertIn("$(calc)", str(link))
        self.assertIn(str(link), argv)          # verbatim, as ONE element
        self.assertNotIn("-Command", argv)
        for element in argv:
            self.assertNotIn("$s=", element)

    def test_no_task_prints_exactly_what_it_would_have_run(self) -> None:
        home = Path(self._tmp.name) / "xo home with a space"
        with mock.patch.dict(os.environ, {"XO_HOME": str(home)}):
            code, text = self.setup("--no-task")
            self.assertEqual(code, 0, text)
            task_argv = cowork_cmd.task_command()
            run_argv = cowork_cmd.task_run_command()
            shortcut_argv = cowork_cmd.shortcut_command()
            xml_path = cowork_cmd.task_xml_path()
            definition = cowork_cmd.task_definition()
        create = subprocess.list2cmdline(task_argv)
        start = subprocess.list2cmdline(run_argv)
        shortcut = subprocess.list2cmdline(shortcut_argv)
        self.assertIn(" ", str(xml_path))
        for line in (create, start, shortcut):
            self.assertIn(line, text)
        # The definition those commands read is on disk already.
        self.assertEqual(xml_path.read_bytes().decode("utf-16"), definition)
        # And the printed lines round-trip: parsed back by Windows' own
        # rules they are exactly the argv the non---no-task run would use.
        printed = [ln.strip() for ln in text.splitlines() if "/create" in ln][0]
        self.assertEqual(printed.split("; ")[0], create)
        self.assertEqual(_parse(create), task_argv)
        self.assertEqual(_parse(start), run_argv)
        self.assertEqual(_parse(shortcut), shortcut_argv)

    def test_a_failing_schtasks_is_a_line_and_exit_one(self) -> None:
        self.run.results["/create"] = (1, "ERROR: Access is denied.")
        code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] scheduled task", text)
        self.assertIn("Access is denied", text)
        # Nothing is started for a task that was not registered.
        self.assertEqual(self.run.argv_matching("/run"), [])
        # Everything else still ran and reported.
        self.assertIn("[ok] layout", text)
        self.assertIn("[ok] dispatcher", text)

    def test_no_task_prints_the_commands_and_launches_nothing(self) -> None:
        code, text = self.setup("--no-task")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.run.argv_matching("schtasks"), [])
        self.assertEqual(self.run.argv_matching("make-shortcut.ps1"), [])
        self.assertIn("--no-task", text)
        self.assertIn("/create", text)
        self.assertIn("/run", text)
        self.assertIn("make-shortcut.ps1", text)
        # And it did the rest anyway.
        self.assertTrue(cowork_cmd.dispatcher_path().is_file())
        self.assertTrue(cowork_cmd.scratch_dir().is_dir())
        self.assertTrue(cowork_cmd.task_xml_path().is_file())


class Idempotence(CoworkCase):
    """A second setup over a provisioned bridge queries, and launches nothing."""

    def beat(self, age: float = 1.0) -> None:
        path = cowork_cmd.heartbeat_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("now", encoding="utf-8")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))

    def current_shortcut(self) -> None:
        # A .lnk stores its arguments as UTF-16LE; this is the part read.
        link = cowork_cmd.shortcut_path()
        link.parent.mkdir(parents=True, exist_ok=True)
        args = subprocess.list2cmdline(cowork_cmd.launch_arguments())
        link.write_bytes(b"L\x00\x00\x00" + args.encode("utf-16-le") + b"\x00\x00")

    def provisioned(self, xml: str | None = None) -> None:
        self.setup()
        (cowork_cmd.scratch_dir() / ".git").mkdir(parents=True, exist_ok=True)
        self.run.results["/xml"] = (0, xml or task_xml(cowork_cmd.dispatcher_path()))
        self.current_shortcut()
        self.run.calls.clear()

    def test_a_second_run_is_all_current_and_launches_only_queries(self) -> None:
        self.provisioned()
        self.beat()
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        for label in ("layout", "dispatcher", "scratch", "scheduled task", "start menu"):
            self.assertIn(f"[ok] {label}", text)
        self.assertIn("[ok] dispatcher running", text)
        self.assertEqual(self.run.argv_matching("/create"), [])
        self.assertEqual(self.run.argv_matching("/run"), [])
        self.assertEqual(self.run.argv_matching("make-shortcut.ps1"), [])
        self.assertEqual(self.run.argv_matching("init"), [])
        self.assertEqual(self.run.argv_matching("--allow-empty"), [])
        # Only the two read-only queries ran.
        self.assertEqual(
            [argv[1:] for argv, _ in self.run.calls],
            [
                ["rev-parse", "--verify", "HEAD"],
                ["/query", "/tn", "xo dispatcher", "/xml"],
            ],
        )
        self.assertFalse(cowork_cmd.stop_path().exists())

    def test_a_current_task_with_no_dispatcher_running_is_started(self) -> None:
        self.provisioned()
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.run.argv_matching("/create"), [])
        self.assertEqual(len(self.run.argv_matching("/run")), 1)
        self.assertIn("[ok] dispatcher started", text)

    def test_a_task_pointing_somewhere_else_is_re_registered(self) -> None:
        self.run.results["/xml"] = (0, task_xml(Path(r"C:\elsewhere\dispatcher.ps1")))
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.run.argv_matching("/create")), 1)

    def test_a_pre_tray_task_is_re_registered_and_says_why(self) -> None:
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.run.argv_matching("/create")), 1)
        self.assertEqual(len(self.run.argv_matching("/run")), 1)
        self.assertIn("was: shows a console window", text)
        self.assertIn("not started at logon", text)

    def test_a_task_limited_to_ac_power_is_re_registered(self) -> None:
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), on_battery=False))
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.run.argv_matching("/create")), 1)
        self.assertIn("only on AC power", text)
        self.assertIn("[ok] dispatcher started", text)

    def test_a_running_dispatcher_is_stopped_before_the_new_one_starts(self) -> None:
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        self.beat()
        seen: list[bool] = []

        def exits(_seconds: float) -> None:
            # The dispatcher honours stop.txt and removes its heartbeat.
            seen.append(cowork_cmd.stop_path().is_file())
            cowork_cmd.heartbeat_path().unlink(missing_ok=True)

        with mock.patch.object(cowork_cmd.time, "sleep", exits):
            code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertTrue(seen and seen[0], "stop.txt was not written before waiting")
        self.assertIn("[ok] restart", text)
        self.assertEqual(len(self.run.argv_matching("/run")), 1)

    def test_an_updated_dispatcher_restarts_a_running_one(self) -> None:
        self.provisioned()
        self.beat()
        self.template.write_text(TEMPLATE_V2, encoding="utf-8", newline="")
        with mock.patch.object(
            cowork_cmd.time, "sleep",
            lambda _s: cowork_cmd.heartbeat_path().unlink(missing_ok=True),
        ):
            code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertIn("(updated)", text)
        self.assertEqual(self.run.argv_matching("/create"), [])
        self.assertIn("[ok] restart", text)
        self.assertEqual(len(self.run.argv_matching("/run")), 1)

    def test_a_dispatcher_busy_with_a_job_is_left_to_finish(self) -> None:
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        self.beat()
        heartbeat = cowork_cmd.heartbeat_path()

        def still_beating(_seconds: float) -> None:
            # Busy with a job: it keeps rewriting its heartbeat.
            stamp = heartbeat.stat().st_mtime + 1
            os.utime(heartbeat, (stamp, stamp))

        with mock.patch.object(cowork_cmd, "STOP_WAIT", 0.05), mock.patch.object(
            cowork_cmd.time, "sleep", still_beating
        ):
            code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertIn("[--] dispatcher started", text)
        self.assertIn("finishing a job", text)
        self.assertEqual(self.run.argv_matching("/run"), [])
        # It exits after the job, because the request stays.
        self.assertTrue(cowork_cmd.stop_path().is_file())

    def test_a_heartbeat_left_by_a_killed_dispatcher_blocks_nothing(self) -> None:
        # Fresh file, dead process: setup must neither wait on it nor leave
        # a stop.txt behind for the next dispatcher to obey.
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        self.beat()
        cowork_cmd.heartbeat_path().write_text(
            "2026-09-21T21:00:00 pid=99999 start=1", encoding="utf-8"
        )
        cowork_cmd.stop_path().write_text("old request\n", encoding="utf-8")
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: None):
            code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertFalse(cowork_cmd.stop_path().exists(), "a stale stop.txt survived")
        self.assertNotIn("[ok] restart", text)
        self.assertEqual(len(self.run.argv_matching("/run")), 1)
        self.assertIn("[ok] dispatcher started", text)

    def test_a_heartbeat_nobody_refreshes_is_not_waited_on_forever(self) -> None:
        # A pre-tray heartbeat (no pid) that is fresh but never refreshed:
        # after STOP_WAIT setup treats it as gone and removes its stop.txt.
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        self.beat()
        with mock.patch.object(cowork_cmd, "STOP_WAIT", 0.05), mock.patch.object(
            cowork_cmd.time, "sleep", lambda _s: None
        ):
            code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertFalse(cowork_cmd.stop_path().exists())
        self.assertEqual(len(self.run.argv_matching("/run")), 1)

    def test_a_run_with_no_new_heartbeat_is_a_failure(self) -> None:
        self.provisioned(task_xml(cowork_cmd.dispatcher_path(), legacy=True))
        with mock.patch.object(cowork_cmd, "verify_started", lambda previous: None):
            code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] dispatcher started", text)
        self.assertIn("no new dispatcher heartbeat", text)

    def test_a_pre_tray_shortcut_is_rewritten(self) -> None:
        self.provisioned()
        self.beat()
        cowork_cmd.shortcut_path().write_bytes(b"lnk")
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.run.argv_matching("make-shortcut.ps1")), 1)
        self.assertIn("(updated)", text)


class HeartbeatIdentity(CoworkCase):
    """Whether a dispatcher is alive is the heartbeat's named process."""

    def write(self, text: str, age: float = 1.0) -> None:
        path = cowork_cmd.heartbeat_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        stamp = time.time() - age
        os.utime(path, (stamp, stamp))

    def test_identity_is_read_and_a_pre_tray_heartbeat_has_none(self) -> None:
        self.write("2026-09-21T21:00:00.1234567-04:00 pid=812 start=134345169550645290")
        self.assertEqual(cowork_cmd.heartbeat_identity(), (812, 134345169550645290))
        self.write("2026-09-21T21:00:00.1234567-04:00")
        self.assertIsNone(cowork_cmd.heartbeat_identity())

    def test_status_follows_the_process_not_the_file_age(self) -> None:
        self.write("t pid=812 start=5")
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: 5):
            self.assertEqual(cowork_cmd.dispatcher_status(), "alive")
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: 6):
            self.assertEqual(cowork_cmd.dispatcher_status(), "dead")   # recycled pid
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: None):
            self.assertEqual(cowork_cmd.dispatcher_status(), "dead")   # fresh file, gone

    def test_without_an_identity_age_gives_only_unknown_or_dead(self) -> None:
        self.write("t", age=1.0)
        self.assertEqual(cowork_cmd.dispatcher_status(), "unknown")
        self.write("t", age=cowork_cmd.HEARTBEAT_FRESH + 5)
        self.assertEqual(cowork_cmd.dispatcher_status(), "dead")
        cowork_cmd.heartbeat_path().unlink()
        self.assertEqual(cowork_cmd.dispatcher_status(), "dead")

    def test_verify_started_wants_a_new_live_process(self) -> None:
        self.write("t pid=812 start=5")
        with mock.patch.object(cowork_cmd.liveness, "creation_time", lambda pid: 5), \
                mock.patch.object(cowork_cmd, "START_WAIT", 0.05), \
                mock.patch.object(cowork_cmd.time, "sleep", lambda _s: None):
            # The same process as before is not a new start.
            self.assertIsNone(REAL_VERIFY_STARTED((812, 5)))
            self.assertEqual(REAL_VERIFY_STARTED((700, 1)), 812)
            self.assertEqual(REAL_VERIFY_STARTED(None), 812)


class TaskStateRoundTrip(CoworkCase):
    def test_a_home_with_xml_special_characters_reads_back_as_current(self) -> None:
        # `&` is `&amp;` in the XML text; the check must use the parsed action.
        home = Path(self._tmp.name) / "x&y <home>"
        with mock.patch.dict(os.environ, {"XO_HOME": str(home)}):
            self.run.results["/xml"] = (0, cowork_cmd.task_definition())
            self.assertEqual(cowork_cmd.task_state(), ("ok", ""))


class TaskProblems(CoworkCase):
    """`task_problems` / `task_battery_restricted` against XML shapes."""

    @property
    def DISPATCHER(self) -> Path:
        return cowork_cmd.dispatcher_path()

    def test_the_registered_shape_has_no_problems(self) -> None:
        self.assertEqual(cowork_cmd.task_problems(task_xml(self.DISPATCHER)), [])

    def test_the_pre_tray_shape_names_every_problem(self) -> None:
        problems = cowork_cmd.task_problems(task_xml(self.DISPATCHER, legacy=True))
        self.assertEqual(
            problems,
            [
                "shows a console window",
                "stopped after 72 hours",
                "not started at logon",
                "no 15-minute check",
            ],
        )

    def test_a_wake_timer_is_a_problem(self) -> None:
        xml = task_xml(self.DISPATCHER).replace(
            "<WakeToRun>false", "<WakeToRun>true"
        )
        self.assertEqual(cowork_cmd.task_problems(xml), ["wakes the machine"])

    def test_the_dispatcher_path_inside_another_command_line_is_not_current(self) -> None:
        # Headless conhost, and the path is there -- but as a decoy argument.
        xml = task_xml(self.DISPATCHER).replace(
            "--headless ", "--headless C:\\evil.exe --also ", 1
        )
        self.assertEqual(cowork_cmd.task_problems(xml), ["runs a different command line"])

    def test_a_second_action_is_a_problem(self) -> None:
        xml = task_xml(self.DISPATCHER)
        exec_ = xml[xml.index("<Exec>"):xml.index("</Exec>") + len("</Exec>")]
        xml = xml.replace(exec_, exec_ + exec_)
        self.assertEqual(cowork_cmd.task_problems(xml), ["runs more than one action"])

    def test_the_fifteen_minute_trigger_is_required(self) -> None:
        good = task_xml(self.DISPATCHER)
        start = good.index("<TimeTrigger>")
        end = good.index("</TimeTrigger>") + len("</TimeTrigger>")
        cases = {
            "missing": good[:start] + good[end:],
            "wrong interval": good.replace("<Interval>PT15M<", "<Interval>PT60M<"),
            "disabled": good.replace(
                "<TimeTrigger><Enabled>true<", "<TimeTrigger><Enabled>false<"
            ),
        }
        for label, xml in cases.items():
            with self.subTest(label):
                self.assertEqual(cowork_cmd.task_problems(xml), ["no 15-minute check"])

    def test_a_second_action_of_another_type_is_a_problem(self) -> None:
        xml = task_xml(self.DISPATCHER).replace(
            "</Exec>", "</Exec><ComHandler><ClassId>{0}</ClassId></ComHandler>"
        )
        self.assertEqual(cowork_cmd.task_problems(xml), ["runs more than one action"])

    def test_a_disabled_task_is_a_problem(self) -> None:
        xml = task_xml(self.DISPATCHER).replace(
            "<Settings>", "<Settings><Enabled>false</Enabled>"
        )
        self.assertEqual(cowork_cmd.task_problems(xml), ["disabled"])

    def test_a_disabled_trigger_is_not_read_as_a_disabled_task(self) -> None:
        xml = task_xml(self.DISPATCHER).replace(
            "<LogonTrigger><Enabled>true<", "<LogonTrigger><Enabled>false<"
        )
        self.assertEqual(cowork_cmd.task_problems(xml), ["not started at logon"])

    def test_same_start_allows_only_an_exact_hour(self) -> None:
        hour = 36_000_000_000
        self.assertTrue(cowork_cmd.same_start(500, 500))
        self.assertTrue(cowork_cmd.same_start(500, 500 + hour))
        self.assertTrue(cowork_cmd.same_start(500 + hour, 500))
        self.assertFalse(cowork_cmd.same_start(500, 500 + hour - 1))
        self.assertFalse(cowork_cmd.same_start(500, 501))
        self.assertFalse(cowork_cmd.same_start(500, None))

    def test_missing_settings_count_as_restricted(self) -> None:
        # Task Scheduler's schema defaults both to true.
        xml = task_xml(self.DISPATCHER, on_battery=False)
        self.assertTrue(cowork_cmd.task_battery_restricted(xml))
        self.assertIn("only on AC power", cowork_cmd.task_problems(xml))

    def test_both_explicitly_false_is_allowed(self) -> None:
        self.assertFalse(cowork_cmd.task_battery_restricted(task_xml(self.DISPATCHER)))

    def test_one_setting_left_on_is_still_restricted(self) -> None:
        xml = task_xml(self.DISPATCHER).replace(
            "<StopIfGoingOnBatteries>false", "<StopIfGoingOnBatteries>true"
        )
        self.assertTrue(cowork_cmd.task_battery_restricted(xml))

    def test_unreadable_output_is_restricted(self) -> None:
        self.assertTrue(cowork_cmd.task_battery_restricted("ERROR: Access is denied."))
        self.assertEqual(cowork_cmd.task_problems("ERROR: Access is denied."), ["unreadable"])


class SkillReRender(CoworkCase):
    def test_re_renders_only_when_the_skill_is_installed(self) -> None:
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        skills_cmd.install.assert_not_called()
        self.assertIn("[--] skill", text)
        self.assertIn("--with xo-cowork", text)

        skills_cmd.in_scope.return_value = True
        code, text = self.setup()
        self.assertEqual(code, 0, text)
        skills_cmd.install.assert_called_once_with("xo-cowork", "claude")
        self.assertIn("[ok] skill", text)
        self.assertIn("re-rendered (build abcd1234)", text)

    def test_a_failing_re_render_is_a_line_and_exit_one(self) -> None:
        skills_cmd.in_scope.return_value = True
        skills_cmd.install.side_effect = skills_cmd.SkillError("not managed by xo")
        code, text = self.setup()
        self.assertEqual(code, 1)
        self.assertIn("[!!] skill", text)
        self.assertIn("not managed by xo", text)


class CliSurface(CoworkCase):
    def test_parses_the_subcommand_and_its_flags(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["cowork", "setup"])
        self.assertEqual((args.command, args.cowork_command), ("cowork", "setup"))
        self.assertEqual((args.scratch, args.no_task), (None, False))
        args = parser.parse_args(["cowork", "setup", "--scratch", "D:/anchor", "--no-task"])
        self.assertEqual(args.scratch, "D:/anchor")
        self.assertTrue(args.no_task)

    def test_bare_cowork_prints_help_and_exits_one(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("xo.viewer_launch.maybe_start"):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = main(["cowork"])
        self.assertEqual(code, 1)
        self.assertIn("setup", out.getvalue())

    def test_config_default_is_the_patched_constant(self) -> None:
        # ProjectCase points the default at the temp xo home; the real value
        # is pinned in ScratchDefault, where nothing runs that could create it.
        self.assertEqual(
            config.defaults()["cowork_scratch"], config.DEFAULT_COWORK_SCRATCH
        )
        self.assertEqual(
            config.DEFAULT_COWORK_SCRATCH,
            str(paths.xo_home() / "cowork" / "scratch"),
        )


class ScratchDefault(unittest.TestCase):
    def test_every_machine_shares_one_scratch_path(self) -> None:
        # Fixed, like the clone: the same path is the same ledger slug on
        # every machine, and the xo-cowork skill names both.
        self.assertEqual(config.DEFAULT_COWORK_SCRATCH, r"C:\dev\scratch")
        self.assertEqual(config.DEFAULT_COWORK_SCRATCH, skills_cmd.CANONICAL_SCRATCH)
        self.assertEqual(
            paths.key_for(Path(config.DEFAULT_COWORK_SCRATCH)),
            skills_cmd.CANONICAL_SCRATCH_KEY,
        )


if __name__ == "__main__":
    unittest.main()
