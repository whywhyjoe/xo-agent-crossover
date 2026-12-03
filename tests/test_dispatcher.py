"""Real runs of extras/cowork/dispatcher.ps1 and make-shortcut.ps1.

The dispatcher is a tray app: each test that starts one shows its icon in
the notification area for a few seconds. Teardown stops it through
stop.txt, which removes the icon; a killed one leaves a ghost icon until
the pointer passes over it.

These start Windows PowerShell for real against a temp XO_HOME -- never the
operator's ~/.xo, never a scheduled task, never the real Start Menu. Every
wait is bounded and every process this module starts is killed in teardown,
because a leaked dispatcher would hold the single-instance mutex for the
next test.

There is no self-skip. This is a Windows-only project; a missing
powershell.exe is a failure, not a reason to pass.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

from xo import cowork_cmd, liveness, spawn

REPO = Path(__file__).resolve().parent.parent
DISPATCHER = REPO / "extras" / "cowork" / "dispatcher.ps1"
MAKE_SHORTCUT = REPO / "extras" / "cowork" / "make-shortcut.ps1"

POWERSHELL = spawn.system_directory() / "WindowsPowerShell" / "v1.0" / "powershell.exe"
CONHOST = spawn.system_directory() / "conhost.exe"

# One test deliberately runs a job longer than the old 10 s heartbeat
# window; everything else finishes in a couple of seconds.
DEADLINE = 20.0
POLL = 0.2


def powershell(*args: str) -> list[str]:
    return [str(POWERSHELL), "-NoProfile", "-ExecutionPolicy", "Bypass", *args]


class DispatcherTestCase(unittest.TestCase):
    """A temp XO_HOME whose path contains a space and an apostrophe, so the
    quoting hazard is exercised by every test rather than only one."""

    def setUp(self) -> None:
        self.assertTrue(POWERSHELL.is_file(), f"no powershell.exe at {POWERSHELL}")
        self.assertTrue(DISPATCHER.is_file(), f"no dispatcher at {DISPATCHER}")
        self._tmp = tempfile.mkdtemp(prefix="xo-disp-")
        self.home = Path(self._tmp) / "xo ho'me"
        self.base = self.home / "cowork"
        self.inbox = self.base / "inbox"
        self.outbox = self.base / "outbox"
        self.running = self.base / "running"
        self.inbox.mkdir(parents=True)
        self.outbox.mkdir(parents=True)
        self.procs: list[subprocess.Popen] = []

    def tearDown(self) -> None:
        # Ask nicely first so the mutex is released, then insist.
        (self.base / "stop.txt").write_text("stop\n", encoding="utf-8")
        for proc in self.procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                spawn.kill_tree(proc.pid)
                try:
                    proc.wait(timeout=spawn.KILL_GRACE)
                except subprocess.TimeoutExpired:
                    pass
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    pipe.close()
        shutil.rmtree(self._tmp, ignore_errors=True)

    # -- helpers ----------------------------------------------------------

    def start_dispatcher(self, **overrides: str) -> subprocess.Popen:
        env = dict(os.environ)
        env["XO_HOME"] = str(self.home)
        # The grace periods are minutes in normal use; a test that has to
        # wait one out sets it to a second or two instead.
        env.update(overrides)
        proc = subprocess.Popen(
            powershell("-File", str(DISPATCHER)),
            env=env,
            cwd=self._tmp,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
        self.procs.append(proc)
        return proc

    def write_job(self, name: str, body: str) -> Path:
        path = self.inbox / f"{name}.cmd"
        path.write_bytes(body.replace("\n", "\r\n").encode("ascii"))
        return path

    def wait_for(self, predicate, what: str, deadline: float = DEADLINE):
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(POLL)
        self.fail(f"timed out after {deadline:.0f}s waiting for {what}")

    def wait_for_exit_file(self, name: str) -> str:
        path = self.outbox / f"{name}.exit.txt"
        self.wait_for(lambda: path.is_file(), f"{name}.exit.txt")
        return path.read_text(encoding="utf-8", errors="replace").strip()

    def wait_for_process(self, proc: subprocess.Popen, deadline: float) -> int:
        try:
            return proc.wait(timeout=deadline)
        except subprocess.TimeoutExpired:
            self.fail(f"dispatcher pid {proc.pid} did not exit within {deadline:.0f}s")

    # -- tests ------------------------------------------------------------

    def test_job_output_exit_code_and_move_to_outbox(self):
        self.write_job("alpha", "@echo off\necho hello\nexit /b 3\n")
        self.start_dispatcher()

        self.assertEqual(self.wait_for_exit_file("alpha"), "3")
        out = (self.outbox / "alpha.out.txt").read_text(encoding="utf-8", errors="replace")
        self.assertIn("hello", out)
        self.assertTrue((self.outbox / "alpha.cmd").is_file())
        self.assertFalse((self.inbox / "alpha.cmd").exists())
        self.assertFalse((self.running / "alpha.cmd").exists())

    def test_job_path_with_space_and_apostrophe(self):
        # The home already carries both; the job name adds them again, so
        # the full path is "...xo ho'me\cowork\running\it's a job.cmd".
        marker = self.home / "mark er's.txt"
        self.write_job("it's a job", f'@echo off\necho ok>> "{marker}"\nexit /b 0\n')
        self.start_dispatcher()

        self.assertEqual(self.wait_for_exit_file("it's a job"), "0")
        self.assertTrue(marker.is_file(), "job with a quoted path never ran")
        self.assertTrue((self.outbox / "it's a job.cmd").is_file())

    def test_two_simultaneous_instances_run_the_job_once(self):
        marker = self.home / "once.txt"
        self.write_job(
            "solo",
            f'@echo off\necho x>> "{marker}"\nping -n 4 127.0.0.1 >nul\nexit /b 0\n',
        )
        first = self.start_dispatcher()
        second = self.start_dispatcher()

        # Whichever loses the mutex must give up at once, not idle.
        losers = [p for p in (first, second) if p.poll() is not None]
        end = time.monotonic() + 10.0
        while not losers and time.monotonic() < end:
            time.sleep(POLL)
            losers = [p for p in (first, second) if p.poll() is not None]
        self.assertTrue(losers, "neither instance stepped aside within 10s")
        self.assertEqual(losers[0].returncode, 0)

        self.assertEqual(self.wait_for_exit_file("solo"), "0")
        self.assertEqual(marker.read_text(encoding="utf-8").split(), ["x"])

    def test_long_job_survives_a_second_start_after_the_heartbeat_window(self):
        # ~12 s: longer than the 10 s window the old heartbeat guard used,
        # so the old code would have let the second start pick it up again.
        marker = self.home / "long.txt"
        self.write_job(
            "long",
            f'@echo off\necho x>> "{marker}"\nping -n 13 127.0.0.1 >nul\nexit /b 0\n',
        )
        self.start_dispatcher()
        self.wait_for(lambda: (self.running / "long.cmd").is_file(), "the job to be claimed", 10.0)

        time.sleep(10.5)
        intruder = self.start_dispatcher()
        self.assertEqual(self.wait_for_process(intruder, 10.0), 0)
        # Still ours: nobody else took it out of running/.
        self.assertFalse((self.inbox / "long.cmd").exists())

        self.assertEqual(self.wait_for_exit_file("long"), "0")
        self.assertEqual(marker.read_text(encoding="utf-8").split(), ["x"])
        self.assertTrue((self.outbox / "long.cmd").is_file())

    def test_a_job_dropped_later_is_picked_up_by_the_watcher(self):
        # The backstop tick is 10 s; well inside that proves the inbox
        # change notification, not the timer, started the job.
        heartbeat = self.base / "heartbeat.txt"
        self.start_dispatcher()
        self.wait_for(lambda: heartbeat.is_file(), "a heartbeat", 10.0)
        time.sleep(1.0)
        started = time.monotonic()
        self.write_job("late", "@echo off\necho late\nexit /b 0\n")
        self.assertEqual(self.wait_for_exit_file("late"), "0")
        self.assertLess(time.monotonic() - started, 5.0)

    def test_paused_leaves_jobs_queued_until_resumed(self):
        paused = self.base / "paused.txt"
        paused.write_text("paused\n", encoding="utf-8")
        self.write_job("held", "@echo off\nexit /b 0\n")
        self.start_dispatcher()
        self.wait_for(lambda: (self.base / "heartbeat.txt").is_file(), "a heartbeat", 10.0)
        time.sleep(2.0)
        self.assertTrue((self.inbox / "held.cmd").is_file(), "a paused dispatcher ran a job")

        paused.unlink()
        started = time.monotonic()
        self.assertEqual(self.wait_for_exit_file("held"), "0")
        self.assertLess(time.monotonic() - started, 5.0)

    def test_stop_during_a_job_waits_for_it_then_exits(self):
        marker = self.home / "finished.txt"
        self.write_job(
            "busy",
            f'@echo off\nping -n 4 127.0.0.1 >nul\necho done>> "{marker}"\nexit /b 0\n',
        )
        proc = self.start_dispatcher()
        self.wait_for(lambda: (self.running / "busy.cmd").is_file(), "the job to be claimed", 10.0)
        (self.base / "stop.txt").write_text("stop\n", encoding="utf-8")

        self.assertEqual(self.wait_for_process(proc, 15.0), 0)
        self.assertTrue(marker.is_file(), "stop cut the running job short")
        self.assertEqual(
            (self.outbox / "busy.exit.txt").read_text(encoding="utf-8").strip(), "0"
        )

    def test_a_withdrawn_stop_leaves_the_dispatcher_working(self):
        # stop.txt appears during a job and is deleted before the job ends:
        # the dispatcher must neither exit nor go on refusing new jobs.
        self.write_job("first", "@echo off\nping -n 4 127.0.0.1 >nul\nexit /b 0\n")
        proc = self.start_dispatcher()
        self.wait_for(lambda: (self.running / "first.cmd").is_file(), "the job to be claimed", 10.0)
        stop = self.base / "stop.txt"
        stop.write_text("stop\n", encoding="utf-8")
        time.sleep(1.0)
        stop.unlink()

        self.assertEqual(self.wait_for_exit_file("first"), "0")
        self.write_job("second", "@echo off\nexit /b 4\n")
        self.assertEqual(self.wait_for_exit_file("second"), "4")
        self.assertIsNone(proc.poll(), "the dispatcher exited on a withdrawn stop")

    def test_wreckage_in_running_is_retired_not_re_run(self):
        marker = self.home / "rerun.txt"
        self.running.mkdir(parents=True, exist_ok=True)
        (self.running / "old.cmd").write_bytes(
            f'@echo off\r\necho x>> "{marker}"\r\n'.encode("ascii")
        )
        self.start_dispatcher()

        self.assertEqual(self.wait_for_exit_file("old"), "127")
        self.assertTrue((self.outbox / "old.cmd").is_file())
        self.assertIn(
            "not re-run",
            (self.outbox / "old.out.txt").read_text(encoding="utf-8", errors="replace"),
        )
        self.assertFalse(marker.exists(), "an orphaned job was run again")

    def test_a_locked_stray_does_not_stop_the_dispatcher(self):
        # Python's open() does not share delete access, so while this handle
        # is open the stray cannot be moved -- the case that must be survived.
        self.running.mkdir(parents=True, exist_ok=True)
        stray = self.running / "locked.cmd"
        stray.write_bytes(b"@echo off\r\n")
        handle = open(stray, "rb")
        try:
            self.write_job("fresh", "@echo off\nexit /b 0\n")
            self.start_dispatcher()
            self.assertEqual(self.wait_for_exit_file("fresh"), "0")
            self.assertTrue(stray.is_file(), "a locked stray was reported moved")
            self.assertFalse((self.outbox / "locked.exit.txt").exists())
        finally:
            handle.close()
        # Unlocked, it is retired on a later tick (the backstop is 10 s).
        self.assertEqual(self.wait_for_exit_file("locked"), "127")

    def test_a_stray_still_executing_is_left_until_its_process_ends(self):
        # A killed dispatcher leaves its job's cmd.exe running. That job is
        # not dead and must not be marked 127 while it runs.
        self.running.mkdir(parents=True, exist_ok=True)
        stray = self.running / "alive.cmd"
        stray.write_bytes(b"@echo off\r\nping -n 9 127.0.0.1 >nul\r\n")
        cmd = subprocess.Popen(
            [spawn.system_exe("cmd"), "/d", "/c", str(stray)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
        # What the dispatcher that died would have recorded for it.
        (self.running / "alive.pid").write_text(
            f"{cmd.pid} {liveness.creation_time(cmd.pid)}", encoding="ascii"
        )
        try:
            self.start_dispatcher()
            self.wait_for(lambda: (self.base / "heartbeat.txt").is_file(), "a heartbeat", 10.0)
            time.sleep(1.5)
            self.assertTrue(stray.is_file(), "a live job was retired")
            self.assertFalse((self.outbox / "alive.exit.txt").exists())
        finally:
            cmd.wait(timeout=DEADLINE)
        self.assertEqual(self.wait_for_exit_file("alive"), "127")

    def test_a_stray_whose_pid_was_recycled_is_retired(self):
        # A live process with the recorded pid but another creation time is
        # not the job: the pid was reused.
        self.running.mkdir(parents=True, exist_ok=True)
        (self.running / "reused.cmd").write_bytes(b"@echo off\r\n")
        (self.running / "reused.pid").write_text(f"{os.getpid()} 1", encoding="ascii")
        self.start_dispatcher()
        self.assertEqual(self.wait_for_exit_file("reused"), "127")
        self.assertFalse((self.running / "reused.pid").exists())

    def test_heartbeat_names_the_dispatcher_process(self):
        proc = self.start_dispatcher()
        heartbeat = self.base / "heartbeat.txt"
        self.wait_for(lambda: heartbeat.is_file(), "a heartbeat", 10.0)
        with unittest.mock.patch.object(cowork_cmd.paths, "xo_home", lambda: self.home):
            identity = self.wait_for(cowork_cmd.heartbeat_identity, "an identity", 5.0)
            self.assertEqual(identity[0], proc.pid)
            self.assertTrue(
                cowork_cmd.same_start(identity[1], liveness.creation_time(proc.pid)),
                "the recorded creation time does not match the process",
            )
            self.assertEqual(cowork_cmd.dispatcher_status(), "alive")

    def test_a_running_job_records_its_process_and_clears_it_after(self):
        self.write_job("tracked", "@echo off\nping -n 4 127.0.0.1 >nul\nexit /b 0\n")
        self.start_dispatcher()
        pid_file = self.running / "tracked.pid"

        def identity() -> str | None:
            # It says "starting" until the process exists; then the identity.
            if not pid_file.is_file():
                return None
            text = pid_file.read_text(encoding="ascii").strip()
            return None if text == "starting" else text

        pid, start = (int(x) for x in self.wait_for(identity, "the job's identity", 10.0).split())
        self.assertTrue(cowork_cmd.same_start(start, liveness.creation_time(pid)))
        self.assertEqual(self.wait_for_exit_file("tracked"), "0")
        self.assertFalse(pid_file.exists())

    def test_stderr_is_appended_to_out_txt(self):
        self.write_job("noisy", "@echo off\necho fine\necho oops 1>&2\nexit /b 0\n")
        self.start_dispatcher()
        self.assertEqual(self.wait_for_exit_file("noisy"), "0")
        out = (self.outbox / "noisy.out.txt").read_text(encoding="utf-8", errors="replace")
        self.assertIn("fine", out)
        self.assertLess(out.index("fine"), out.index("--- stderr ---"))
        self.assertIn("oops", out[out.index("--- stderr ---"):])

    def test_done_is_never_published_before_the_job_file_moves(self):
        # Hold the job's outbox destination open (no delete sharing), so
        # the move -- step 3 of completion -- fails. exit.txt must not
        # appear until it succeeds, and then it must carry the real code.
        self.outbox.mkdir(parents=True, exist_ok=True)
        blocker = self.outbox / "held.cmd"
        blocker.write_bytes(b"placeholder")
        handle = open(blocker, "rb")
        try:
            self.write_job("held", "@echo off\nexit /b 5\n")
            self.start_dispatcher()
            self.wait_for(
                lambda: (self.outbox / "held.exit.tmp").is_file(), "the recorded exit code", 10.0
            )
            time.sleep(2.0)
            self.assertFalse((self.outbox / "held.exit.txt").exists(), "done before the move")
            self.assertTrue((self.running / "held.cmd").is_file())
        finally:
            handle.close()
        self.assertEqual(self.wait_for_exit_file("held"), "5")
        self.assertFalse((self.running / "held.cmd").exists())

    def test_a_publication_cut_off_by_a_death_is_finished_at_startup(self):
        # Died between moving the job file and renaming exit.tmp.
        self.outbox.mkdir(parents=True, exist_ok=True)
        (self.outbox / "cut.cmd").write_bytes(b"@echo off\r\n")
        (self.outbox / "cut.exit.tmp").write_text("6\r\n", encoding="ascii")
        self.start_dispatcher()
        self.assertEqual(self.wait_for_exit_file("cut"), "6")
        self.assertFalse((self.outbox / "cut.exit.tmp").exists())

    def test_a_stray_with_a_recorded_code_keeps_it(self):
        # Died after recording the exit code, before moving the job file.
        self.running.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        (self.running / "late.cmd").write_bytes(b"@echo off\r\n")
        (self.outbox / "late.exit.tmp").write_text("3\r\n", encoding="ascii")
        self.start_dispatcher()
        self.assertEqual(self.wait_for_exit_file("late"), "3")
        out = self.outbox / "late.out.txt"
        self.assertFalse(
            out.exists() and "not re-run" in out.read_text(encoding="utf-8", errors="replace")
        )

    def test_a_stop_waits_for_an_exit_code_that_is_not_on_disk(self):
        # A directory in the way of <name>.exit.tmp makes step 1 of the
        # completion fail, so the exit code exists only in memory. A stop
        # must not throw it away.
        self.outbox.mkdir(parents=True, exist_ok=True)
        blocker = self.outbox / "stuck.exit.tmp"
        blocker.mkdir()
        self.write_job("stuck", "@echo off\nexit /b 7\n")
        proc = self.start_dispatcher(XO_DISPATCHER_STOP_GRACE="60")
        self.wait_for(lambda: (self.running / "stuck.cmd").is_file(), "the claim", 10.0)
        (self.base / "stop.txt").write_text("stop\n", encoding="utf-8")
        time.sleep(4.0)
        self.assertIsNone(proc.poll(), "the dispatcher exited with an unrecorded exit code")
        self.assertFalse((self.outbox / "stuck.exit.txt").exists())

        blocker.rmdir()
        self.assertEqual(self.wait_for_exit_file("stuck"), "7")
        self.assertEqual(self.wait_for_process(proc, 15.0), 0)

    def test_a_stop_gives_up_on_an_outbox_that_never_accepts_the_code(self):
        self.outbox.mkdir(parents=True, exist_ok=True)
        (self.outbox / "doomed.exit.tmp").mkdir()
        self.write_job("doomed", "@echo off\nexit /b 7\n")
        proc = self.start_dispatcher(XO_DISPATCHER_STOP_GRACE="2")
        self.wait_for(lambda: (self.running / "doomed.cmd").is_file(), "the claim", 10.0)
        (self.base / "stop.txt").write_text("stop\n", encoding="utf-8")
        self.assertEqual(self.wait_for_process(proc, 20.0), 0)
        self.assertIn(
            "unrecorded",
            (self.base / "dispatcher.log").read_text(encoding="utf-8", errors="replace"),
        )

    def test_a_job_claimed_but_not_yet_started_is_not_retired_at_once(self):
        # The marker a dispatcher writes before Start-Process: its job may
        # be running even though no identity was recorded.
        self.running.mkdir(parents=True, exist_ok=True)
        (self.running / "fresh.cmd").write_bytes(b"@echo off\r\n")
        (self.running / "fresh.pid").write_text("starting", encoding="ascii")
        proc = self.start_dispatcher(XO_DISPATCHER_STARTING_GRACE="60")
        self.wait_for(lambda: (self.base / "heartbeat.txt").is_file(), "a heartbeat", 10.0)
        time.sleep(2.0)
        self.assertTrue((self.running / "fresh.cmd").is_file(), "retired inside the grace")
        self.assertFalse((self.outbox / "fresh.exit.txt").exists())
        (self.base / "stop.txt").write_text("stop\n", encoding="utf-8")
        self.wait_for_process(proc, 15.0)

        # Past the grace, it is wreckage like any other.
        self.start_dispatcher(XO_DISPATCHER_STARTING_GRACE="0")
        self.assertEqual(self.wait_for_exit_file("fresh"), "127")

    def test_stderr_already_appended_is_not_appended_again(self):
        # Died after the stderr append (its marker is on disk) and before
        # the job file moved.
        self.running.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        (self.running / "said.cmd").write_bytes(b"@echo off\r\n")
        (self.outbox / "said.err.txt").write_text("oops\r\n", encoding="ascii")
        (self.outbox / "said.out.txt").write_text(
            "fine\r\n--- stderr ---\r\noops\r\n", encoding="ascii"
        )
        (self.outbox / "said.stderr.done").write_text("", encoding="ascii")
        self.start_dispatcher()

        self.assertEqual(self.wait_for_exit_file("said"), "127")
        out = (self.outbox / "said.out.txt").read_text(encoding="utf-8", errors="replace")
        self.assertEqual(out.count("--- stderr ---"), 1)
        self.assertEqual(out.count("oops"), 1)
        self.assertFalse((self.outbox / "said.stderr.done").exists(), "marker left behind")

    def test_a_large_stderr_is_copied_across_ticks(self):
        # Chunked: the copy must finish, whole, without the tray thread
        # doing it in one go.
        self.running.mkdir(parents=True, exist_ok=True)
        self.outbox.mkdir(parents=True, exist_ok=True)
        payload = b"x" * 400_000
        (self.running / "loud.cmd").write_bytes(b"@echo off\r\n")
        (self.outbox / "loud.err.txt").write_bytes(payload)
        self.start_dispatcher(XO_DISPATCHER_STDERR_CHUNK="100000")

        self.assertEqual(self.wait_for_exit_file("loud"), "127")
        out = (self.outbox / "loud.out.txt").read_bytes()
        self.assertEqual(out.count(b"--- stderr ---"), 1)
        self.assertTrue(out.endswith(payload), "the copy is short")
        # Nothing before the payload but the note and the marker line.
        self.assertLess(len(out) - len(payload), 200, "the copy is duplicated")

    def test_stop_file_ends_the_loop_and_clears_the_heartbeat(self):
        heartbeat = self.base / "heartbeat.txt"
        proc = self.start_dispatcher()
        self.wait_for(lambda: heartbeat.is_file(), "a heartbeat", 10.0)

        (self.base / "stop.txt").write_text("stop\n", encoding="utf-8")
        self.assertEqual(self.wait_for_process(proc, 10.0), 0)
        self.assertFalse(heartbeat.exists(), "heartbeat outlived the dispatcher")
        self.assertFalse((self.base / "stop.txt").exists(), "stop.txt was not consumed")


class MakeShortcutTestCase(unittest.TestCase):
    """A .lnk written into a temp directory -- never the real Start Menu."""

    def setUp(self) -> None:
        self.assertTrue(POWERSHELL.is_file(), f"no powershell.exe at {POWERSHELL}")
        self.assertTrue(MAKE_SHORTCUT.is_file(), f"no script at {MAKE_SHORTCUT}")
        self._tmp = tempfile.mkdtemp(prefix="xo-lnk-")
        self.tmp = Path(self._tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_shortcut_target_and_arguments_read_back_exactly(self):
        link = self.tmp / "xo dis'patcher.lnk"
        dispatcher = self.tmp / "it's a dir" / "dispatcher.ps1"
        # The shape `xo cowork setup` passes: conhost, headless, PowerShell.
        arguments = subprocess.list2cmdline(
            ["--headless", str(POWERSHELL), "-NoProfile", "-STA", "-File", str(dispatcher)]
        )
        created = subprocess.run(
            powershell(
                "-File",
                str(MAKE_SHORTCUT),
                "-LinkPath",
                str(link),
                "-Target",
                str(CONHOST),
                "-Arguments",
                arguments,
                "-WorkingDirectory",
                str(self.tmp),
            ),
            capture_output=True,
            text=True,
            timeout=DEADLINE,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertTrue(link.is_file(), f"no .lnk at {link}")

        # Read it back through COM in a separate powershell run: the only
        # way to prove what actually landed in the file.
        reader = self.tmp / "read-shortcut.ps1"
        reader.write_text(
            "param([string]$LinkPath)\n"
            "$s=(New-Object -ComObject WScript.Shell).CreateShortcut($LinkPath)\n"
            "Write-Output $s.TargetPath\n"
            "Write-Output $s.Arguments\n"
            "Write-Output $s.WorkingDirectory\n",
            encoding="utf-8",
        )
        read = subprocess.run(
            powershell("-File", str(reader), "-LinkPath", str(link)),
            capture_output=True,
            text=True,
            timeout=DEADLINE,
            creationflags=spawn.CREATE_NO_WINDOW,
        )
        self.assertEqual(read.returncode, 0, read.stderr)
        lines = read.stdout.splitlines()
        # COM normalises the case of paths it stores; the argument string
        # it does not touch, and that is the one that had to survive.
        self.assertEqual(lines[0].lower(), str(CONHOST).lower())
        self.assertEqual(lines[1], arguments)
        self.assertEqual(lines[2].lower(), str(self.tmp).lower())


if __name__ == "__main__":
    unittest.main()
