"""Model ids on the command line, and codex taking `-m` / `-c`.

Two things, both free (fakes whose agent is python.exe, no vendor CLI):

- **One model-id shape everywhere** (`adapters.base.check_model_id`). An id
  becomes an argv word, and claude and codex start through npm `.cmd` shims
  that hand the command line to cmd.exe -- `x&calc` would run calc outside
  the agent sandbox. `ask` refuses a bad id before anything is written,
  whichever layer supplied it, and every build_command refuses it again.
- **Codex takes model flags** (probed on 0.156.1: the flags override the
  profile). Only what xo PASSED rides the rebuilt command line; a value
  read from codex's own toml is recorded, never handed back as `-m`.

Run: python -m unittest tests.test_model_flags -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, meta, paths, spawn, waiter  # noqa: E402
from xo.adapters import REGISTRY, antigravity, claude, codex  # noqa: E402
from xo.adapters.base import (  # noqa: E402
    PASSED_FLAGS,
    DispatchRefused,
    Spec,
    check_model_id,
)

from .test_phase2 import RESPONSE_SCRIPT, FakeAdapter, make_args  # noqa: E402
from .test_phase4 import ProjectCase  # noqa: E402
from .test_phase6 import write_role  # noqa: E402

HOSTILE = ("x&calc", "x|whoami", "%PATH%", 'a"b', "a^b", "a>b", "a<b",
           "a;b", "a!b", "$(x)", "-oh", " gpt", "gpt 6", "gpt\n-m\nx", "")
REAL = ("gpt-6-sol", "gpt-5.6-terra", "claude-opus-5[1m]", "claude-sonnet-5-5",
        "gemini-3.7-flash-high", "vendor/model:tag", "a@b+c", "x_y.z")


def spec(agent: str, **over) -> Spec:
    fields = dict(
        agent=agent, kind="note", sandbox="read-only", work_dir=Path(r"C:\w"),
        timeout=9, prompt_path=Path(r"C:\t\p.md"), turn_dir=Path(r"C:\t"),
    )
    fields.update(over)
    return Spec(**fields)


class ModelIdShape(unittest.TestCase):
    def test_real_ids_pass(self) -> None:
        for good in REAL:
            self.assertIsNone(check_model_id(good), good)

    def test_shell_syntax_and_flag_shapes_are_refused(self) -> None:
        for bad in (*HOSTILE, "m" * 201, None, 7):
            self.assertIsNotNone(check_model_id(bad), repr(bad))

    def test_every_adapter_refuses_a_bad_id_in_build_command(self) -> None:
        """The backstop: whatever bypassed ask's preflight (a waiter rebuild,
        a future caller) still cannot put shell syntax on a command line."""
        for adapter in (codex, claude, antigravity):
            for bad in ("x&calc", "-oh", "a b"):
                with self.subTest(agent=adapter.NAME, model=bad):
                    with self.assertRaises(DispatchRefused):
                        adapter.build_command(
                            spec(adapter.NAME, model=bad), Path(r"C:\bin\x.CMD")
                        )

    def test_every_adapter_refuses_an_effort_outside_the_set(self) -> None:
        for adapter in (codex, claude, antigravity):
            with self.subTest(agent=adapter.NAME):
                with self.assertRaises(DispatchRefused):
                    adapter.build_command(
                        spec(adapter.NAME, effort='high" sandbox_mode="x'),
                        Path(r"C:\bin\x.CMD"),
                    )


class CodexFlags(unittest.TestCase):
    def test_model_and_effort_ride_flags_after_the_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "xo-admin.config.toml").write_text("x", encoding="utf-8")
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
                argv = codex.build_command(
                    spec("codex", profile="xo-admin", model="gpt-6-sol", effort="low"),
                    Path(r"C:\bin\codex.CMD"),
                )
        self.assertEqual(
            argv[-6:],
            ["-p", "xo-admin", "-m", "gpt-6-sol", "-c", 'model_reasoning_effort="low"'],
        )

    def test_nothing_chosen_adds_neither_flag(self) -> None:
        argv = codex.build_command(spec("codex"), Path(r"C:\bin\codex.CMD"))
        self.assertNotIn("-m", argv)
        self.assertNotIn("-c", argv)

    def test_missing_profile_still_refuses_with_a_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"CODEX_HOME": tmp}):
                with self.assertRaises(DispatchRefused):
                    codex.build_command(
                        spec("codex", profile="ghost", model="gpt-6-sol"),
                        Path(r"C:\bin\codex.CMD"),
                    )


class Recording(FakeAdapter):
    """A fake that takes model flags and keeps the Specs it was given."""

    TAKES_MODEL = True

    def __init__(self, script: str = RESPONSE_SCRIPT):
        super().__init__(script)
        self.specs: list[Spec] = []

    def build_command(self, spec, binary):
        self.specs.append(spec)
        return super().build_command(spec, binary)


class RoleModelRecording(Recording):
    USES_ROLE_MODEL = True


class CodexShaped(Recording):
    """Profiles, plus a toml-read model for the record (codex's posture)."""

    def __init__(self, profile_root: Path):
        super().__init__()
        self.profile_root = profile_root

    def profile_path(self, name: str) -> Path:
        return self.profile_root / f"{name}.toml"

    def resolved_model(self, profile):
        return "toml-model", "high"


class AskCase(ProjectCase):
    def dispatch(self, adapter, **over):
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), **over)
        with mock.patch.dict(REGISTRY, {"fake": adapter}):
            with contextlib.redirect_stdout(io.StringIO()):
                with contextlib.redirect_stderr(io.StringIO()):
                    return ask_cmd.run(args)

    def assert_nothing_recorded(self) -> None:
        self.assertIsNone(self.row(1))
        self.assertEqual(list(paths.turns_root(self.project).iterdir()), [])

    def turn_dir(self, turn_id: int = 1) -> Path:
        return meta.resolve_turn_dir(self.project, self.row(turn_id))


class AskPreflight(AskCase):
    def test_a_hostile_model_flag_refuses_before_any_state(self) -> None:
        adapter = Recording()
        with self.assertRaises(DispatchRefused) as caught:
            self.dispatch(adapter, model="gpt&calc")
        self.assertIn("no shell syntax", str(caught.exception))
        self.assertEqual(adapter.specs, [])
        self.assert_nothing_recorded()

    def test_a_hostile_role_model_refuses_before_any_state(self) -> None:
        write_role(paths.roles_dir(), "t-bad",
                   "---\nsandbox: read-only\nmodel: m&calc\n---\nP.\n")
        with self.assertRaises(DispatchRefused):
            self.dispatch(RoleModelRecording(), role="t-bad")
        self.assert_nothing_recorded()

    def test_a_hostile_config_default_refuses_before_any_state(self) -> None:
        path = paths.config_path()
        data = json.loads(path.read_text(encoding="utf-8"))
        data["default_models"] = {"fake": "m|x"}
        path.write_text(json.dumps(data), encoding="utf-8")
        with self.assertRaises(DispatchRefused):
            self.dispatch(Recording())
        self.assert_nothing_recorded()


class PassedFlags(AskCase):
    def test_a_passed_model_is_written_for_the_waiter(self) -> None:
        self.assertEqual(self.dispatch(Recording(), model="m-1", effort="low"), 0)
        data = json.loads((self.turn_dir() / PASSED_FLAGS).read_text(encoding="utf-8"))
        self.assertEqual(data, {"model": "m-1", "effort": "low"})

    def test_nothing_passed_writes_no_file(self) -> None:
        self.assertEqual(self.dispatch(Recording()), 0)
        self.assertFalse((self.turn_dir() / PASSED_FLAGS).exists())

    def test_a_toml_read_model_is_recorded_not_passed(self) -> None:
        profiles = Path(self._tmp.name) / "profiles"
        profiles.mkdir()
        (profiles / "xo-x.toml").write_text("# p", encoding="utf-8")
        adapter = CodexShaped(profiles)
        self.assertEqual(self.dispatch(adapter, profile="xo-x"), 0)
        row = self.row(1)
        self.assertEqual((row.model, row.effort), ("toml-model", "high"))
        self.assertIsNone(adapter.specs[0].model)
        self.assertFalse((self.turn_dir() / PASSED_FLAGS).exists())

    def test_a_passed_model_keeps_the_profiles_effort_on_the_record(self) -> None:
        """`-m` overrides only the model; the profile's effort still runs."""
        profiles = Path(self._tmp.name) / "profiles"
        profiles.mkdir()
        (profiles / "xo-x.toml").write_text("# p", encoding="utf-8")
        adapter = CodexShaped(profiles)
        self.assertEqual(self.dispatch(adapter, profile="xo-x", model="flag-m"), 0)
        row = self.row(1)
        self.assertEqual((row.model, row.effort), ("flag-m", "high"))
        self.assertEqual((adapter.specs[0].model, adapter.specs[0].effort), ("flag-m", None))

    def test_config_default_models_never_reaches_an_agent_with_profiles(self) -> None:
        """A `default_models.codex` key was inert while codex refused `-m`;
        it must not start overriding every codex profile now."""
        path = paths.config_path()
        data = json.loads(path.read_text(encoding="utf-8"))
        data["default_models"] = {"fake": "cfg-m"}
        path.write_text(json.dumps(data), encoding="utf-8")
        profiles = Path(self._tmp.name) / "profiles"
        profiles.mkdir()
        adapter = CodexShaped(profiles)
        self.assertEqual(self.dispatch(adapter), 0)
        self.assertIsNone(adapter.specs[0].model)
        self.assertEqual(self.row(1).model, "toml-model")


class ShimArguments(AskCase):
    """Any argument reaching a .cmd shim is cmd.exe input: model ids,
    --allow-cmd patterns, paths. One backstop in spawn.launch."""

    def test_a_hostile_allow_cmd_pattern_refuses_before_any_state(self) -> None:
        for pattern in ("git status&calc", "x|whoami", "echo %PATH%", "a>b"):
            with self.subTest(pattern=pattern):
                with self.assertRaises(DispatchRefused) as caught:
                    self.dispatch(Recording(), agent="claude", allow_cmd=[pattern])
                self.assertIn("shell syntax", str(caught.exception))
                self.assert_nothing_recorded()

    def test_a_work_dir_cmd_cannot_carry_refuses_before_it_is_recorded(self) -> None:
        """Codex review, turn 72: `C:\\Work\\R&D` used to pass preflight,
        get recorded, then fail at launch."""

        class ShimAgent(Recording):
            def locate(self):
                return Path(r"C:\bin\fake.CMD"), "9.9.9"

            def build_command(self, spec, binary):
                self.specs.append(spec)
                return [str(binary), "-C", str(spec.work_dir)]

        work = Path(self._tmp.name) / "R&D"
        work.mkdir()
        with self.assertRaises(DispatchRefused) as caught:
            self.dispatch(ShimAgent(), work_dir=str(work))
        self.assertIn("'&'", str(caught.exception))
        self.assert_nothing_recorded()

    def test_an_ordinary_pattern_is_not_a_hazard(self) -> None:
        self.assertIsNone(spawn.shim_hazard("python -m unittest:*"))
        self.assertIsNone(spawn.shim_hazard('model_reasoning_effort="low"'))

    def test_launch_refuses_cmd_syntax_through_a_shim_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for shim in ("claude.CMD", "x.bat"):
                with self.assertRaises(ValueError):
                    spawn.launch([shim, "--model", "x&calc"], Path(tmp), Path(tmp), None)
            self.assertEqual(list(Path(tmp).iterdir()), [])  # nothing opened
        # A real exe gets its argv verbatim (CreateProcess, no cmd.exe).
        spawn.check_shim_args(["agy.exe", "a&b"])

    def test_every_normal_command_passes_the_backstop(self) -> None:
        for adapter in (codex, claude, antigravity):
            for sandbox in ("read-only", "workspace-write"):
                argv = adapter.build_command(
                    spec(adapter.NAME, sandbox=sandbox, model="m-1",
                         effort=None if adapter is antigravity else "low",
                         allow_cmds=["python -m unittest:*"] if adapter is claude else None),
                    Path(r"C:\bin\x.CMD"),
                )
                spawn.check_shim_args(argv)


class WaiterRebuild(ProjectCase):
    def rebuild(self, agent: str, flags: dict | None, **over) -> Spec:
        adapter = Recording()
        _, turn_dir = self.make_pending(agent=agent, **over)
        (turn_dir / "prompt.md").write_text("pong?", encoding="utf-8")
        if flags is not None:
            (turn_dir / PASSED_FLAGS).write_text(json.dumps(flags), encoding="utf-8")
        with mock.patch.dict(REGISTRY, {agent: adapter}):
            with contextlib.redirect_stderr(io.StringIO()):
                waiter.run(self.project, turn_dir, 30)
        self.assertEqual(len(adapter.specs), 1)
        return adapter.specs[0]

    def test_the_passed_values_are_what_is_rebuilt(self) -> None:
        spec = self.rebuild("codex", {"model": "gpt-6-sol", "effort": "low"},
                            model="gpt-6-sol", effort="high")
        self.assertEqual((spec.model, spec.effort), ("gpt-6-sol", "low"))

    def test_a_codex_toml_read_model_is_withheld(self) -> None:
        """Regression (2026-08-30, and again now that codex takes `-m`): the
        recorded model was never a flag and must not become one."""
        spec = self.rebuild("codex", None, model="toml-model", effort="high")
        self.assertEqual((spec.model, spec.effort), (None, None))

    def test_an_older_claude_turn_still_passes_its_recorded_model(self) -> None:
        spec = self.rebuild("claude", None, model="claude-opus-5", effort="high")
        self.assertEqual((spec.model, spec.effort), ("claude-opus-5", "high"))


if __name__ == "__main__":
    unittest.main()
