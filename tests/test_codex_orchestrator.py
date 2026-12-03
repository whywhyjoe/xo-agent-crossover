"""Codex Desktop as a second orchestrator (tranche 3, 2026-09-03). Spends nothing.

Four things, each with its own class:

- One skill source renders for two hosts (`skills_cmd.render_host`), and the
  shipped `skill/xo/SKILL.md` renders cleanly for both with the protocol
  shared and the host-specific passages where they belong.
- `xo install-skills --target claude|codex|all` writes to the right roots,
  honors CLAUDE_CONFIG_DIR / CODEX_HOME, and refuses to delete a skill
  directory it did not write unless `--replace`.
- `xo doctor` reports both installs: the Codex one is optional when absent
  and a failure when stale or foreign; the Claude one is unchanged.
- Attribution and recursion: a Codex session without `--from` is recorded
  as unrecorded, never `claude-code`; a recipient (XO_DISPATCHED_TURN set by
  the waiter) cannot dispatch.

Every filesystem test runs against temporary config roots; the developer's
real ~/.claude and ~/.codex are never read or written.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import json  # noqa: E402

from xo import ask_cmd, config, db, doctor_cmd, paths, skills_cmd, waiter  # noqa: E402
from xo.__main__ import build_parser  # noqa: E402
from xo.adapters import REGISTRY  # noqa: E402
from xo.adapters.base import DispatchRefused  # noqa: E402

from .test_doctor import CODEX_ONLY, DoctorCase  # noqa: E402
from .test_phase2 import RESPONSE_SCRIPT, FakeAdapter  # noqa: E402
from .test_phase4 import ProjectCase  # noqa: E402

SOURCE = """shared top
<!-- host:claude -->
claude only
<!-- /host -->
<!-- host:codex -->
codex only
<!-- /host -->
shared bottom
"""


class Rendering(unittest.TestCase):
    def test_text_without_directives_is_untouched(self) -> None:
        text = "plain\n\nmarkdown <!-- an ordinary comment --> here\n"
        for host in skills_cmd.HOSTS:
            self.assertEqual(skills_cmd.render_host(text, host), text)

    def test_each_host_keeps_its_block_and_drops_the_other(self) -> None:
        claude = skills_cmd.render_host(SOURCE, "claude")
        codex = skills_cmd.render_host(SOURCE, "codex")
        self.assertEqual(claude, "shared top\nclaude only\nshared bottom\n")
        self.assertEqual(codex, "shared top\ncodex only\nshared bottom\n")

    def test_indented_directives_inside_a_list_item_vanish_whole_line(self) -> None:
        text = "1. step\n   <!-- host:codex -->\n   codex detail\n   <!-- /host -->\n2. next\n"
        self.assertEqual(skills_cmd.render_host(text, "claude"), "1. step\n2. next\n")
        self.assertEqual(
            skills_cmd.render_host(text, "codex"), "1. step\n   codex detail\n2. next\n"
        )

    def test_malformed_directives_are_errors_not_half_renderings(self) -> None:
        bad = {
            "unknown host": "<!-- host:gemini -->\nx\n<!-- /host -->\n",
            "unclosed": "<!-- host:codex -->\nx\n",
            "stray close": "x\n<!-- /host -->\n",
            "nested": "<!-- host:codex -->\n<!-- host:claude -->\nx\n<!-- /host -->\n<!-- /host -->\n",
        }
        for label, text in bad.items():
            with self.subTest(label):
                with self.assertRaises(skills_cmd.SkillError):
                    skills_cmd.render_host(text, "claude")

    def test_unknown_target_host_is_an_error(self) -> None:
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.render_host("x", "gemini")
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.host_root("gemini")
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.host_skills("gemini")


class ShippedSkill(unittest.TestCase):
    """The real skill/ tree, rendered for both hosts."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.claude = skills_cmd.rendered("xo", "claude")["SKILL.md"]
        cls.codex = skills_cmd.rendered("xo", "codex")["SKILL.md"]

    def test_both_renderings_are_clean_and_have_the_frontmatter(self) -> None:
        for host, text in (("claude", self.claude), ("codex", self.codex)):
            with self.subTest(host):
                self.assertNotIn("<!-- host:", text)
                self.assertNotIn("<!-- /host", text)
                self.assertTrue(text.startswith("---\nname: xo\ndescription: "), text[:60])

    def test_the_protocol_is_shared_verbatim(self) -> None:
        for shared in (
            "| `ask <agent>` |",
            "| `install-skills` |",
            "THE VIEWER IS ALWAYS ON.",
            "## The review round",
            "## The parallel review round",
            "## The rebuttal round",
            "may still be running",
            "**Budgets are about millions, not hundreds of thousands.**",
            "**Read-only always**",
            "progress events, agent messages and tool",
            "Streams step events like codex",
            "**Do not run the test suite for a review",
        ):
            with self.subTest(shared):
                self.assertIn(shared, self.claude)
                self.assertIn(shared, self.codex)

    def test_host_specific_passages_land_on_their_host_only(self) -> None:
        codex_only = (
            "## You are Codex",
            "## Codex Desktop permissions",
            "never relocate `XO_HOME` into",
            "## If you are the recipient",
            "XO_DISPATCHED_TURN",
            "`codex-desktop` or `codex-cli`",
            "Never identify Codex as Claude",
            "`--self-review`",
            "is the vendor the operator named, literally",
        )
        claude_only = ("task pane", "`--from claude-fable-5`", "generic `claude-code` marker")
        for phrase in codex_only:
            with self.subTest(phrase):
                self.assertIn(phrase, self.codex)
                self.assertNotIn(phrase, self.claude)
        for phrase in claude_only:
            with self.subTest(phrase):
                self.assertIn(phrase, self.claude)
                self.assertNotIn(phrase, self.codex)

    def test_vocabulary_never_promises_hidden_reasoning(self) -> None:
        for text in (self.claude, self.codex):
            for banned in ("reasoning visibility", "chain-of-thought", "thoughts"):
                self.assertNotIn(banned, text.lower())

    def test_host_neutral_skills_render_identically_and_unchanged(self) -> None:
        for name in ("xo-handoff", "xo-setup"):
            source = (skills_cmd.source_root() / name / "SKILL.md").read_text(encoding="utf-8")
            for host in skills_cmd.HOSTS:
                with self.subTest(name=name, host=host):
                    files = skills_cmd.rendered(name, host)
                    self.assertIn(skills_cmd.MARKER, files)
                    if str(skills_cmd.clone_root()) == skills_cmd.CANONICAL_CLONE:
                        self.assertEqual(skills_cmd.unstamped(files["SKILL.md"]), source)
            # host-neutral: one build id, whichever host reads it
            self.assertEqual(skills_cmd.build_id(name, "claude"), skills_cmd.build_id(name, "codex"))

    def test_the_stamp_sits_under_the_frontmatter_and_names_the_build(self) -> None:
        for host, text in (("claude", self.claude), ("codex", self.codex)):
            with self.subTest(host):
                build = skills_cmd.build_id("xo", host)
                head, _, body = text.partition("\n---\n")
                self.assertTrue(head.startswith("---\nname: xo"))
                self.assertTrue(body.startswith("\n" + skills_cmd.STAMP_PREFIX + build + "`"), body[:120])
                self.assertIn(f"rendered for {host}", body.splitlines()[1])
                self.assertIn("## Which version of this skill you have", text)
        self.assertNotEqual(skills_cmd.build_id("xo", "claude"), skills_cmd.build_id("xo", "codex"))

    def test_which_skills_each_host_receives(self) -> None:
        # Temporary roots: `in_scope` asks whether an optional skill is
        # already installed, and this machine's answer must not decide it.
        # xo-crew is routed only where alpha/room exists (not in the public
        # release), so this real-clone check expects it only then.
        crew = ("xo-crew",) if (skills_cmd.clone_root() / "alpha" / "room").is_dir() else ()
        with tempfile.TemporaryDirectory() as tmp:
            env = {
                "CLAUDE_CONFIG_DIR": str(Path(tmp) / "claude"),
                "CODEX_HOME": str(Path(tmp) / "codex"),
            }
            with mock.patch.dict(os.environ, env):
                self.assertEqual(skills_cmd.host_skills("claude"), skills_cmd.core_skills())
                self.assertEqual(skills_cmd.host_skills("codex"), ("xo",))
                self.assertNotIn("xo-cowork", skills_cmd.host_skills("claude"))
                # ...until it is asked for by name, or by `--with all`.
                for wanted in (("xo-cowork",), ("all",)):
                    self.assertIn("xo-cowork", skills_cmd.host_skills("claude", wanted))
                self.assertEqual(skills_cmd.host_skills("codex", ("all",)), ("xo", *crew))
        # shipped() is "everything under skill/" -- core only, now that the
        # opt-in companions live under extras/. core_skills() is the same
        # set; routed_skills() is the host routing on its own, with the
        # optional ones folded back in.
        self.assertIn("xo-handoff", skills_cmd.shipped())
        self.assertNotIn("xo-cowork", skills_cmd.shipped())
        self.assertEqual(skills_cmd.core_skills(), skills_cmd.shipped())
        self.assertEqual(skills_cmd.OPTIONAL_SKILLS, {"xo-cowork": "extras/cowork",
                                                     "xo-crew": "alpha/room/skill/xo-crew"})
        self.assertEqual(skills_cmd.OPTIONAL_NAMES, ("xo-cowork", "xo-crew"))
        self.assertIn("xo-cowork", skills_cmd.routed_skills("claude"))
        self.assertEqual(
            skills_cmd.routed_skills("claude"),
            tuple(sorted(skills_cmd.shipped() + ("xo-cowork", *crew))),
        )
        self.assertEqual(skills_cmd.routed_skills("codex"), ("xo", *crew))
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.routed_skills("gemini")

    def test_a_skill_source_comes_from_its_own_tree(self) -> None:
        """Core skills render from skill/; the opt-in ones from extras/."""
        clone = skills_cmd.clone_root()
        self.assertEqual(skills_cmd.skill_source("xo"), clone / "skill" / "xo")
        self.assertEqual(skills_cmd.source_label("xo"), "skill/xo")
        self.assertEqual(skills_cmd.skill_source("xo-cowork"), clone / "extras" / "cowork")
        self.assertEqual(skills_cmd.source_label("xo-cowork"), "extras/cowork")
        self.assertEqual(skills_cmd.extras_root(), clone / "extras")
        # It really renders from there -- a build id, and a marker that
        # points an operator at the extras path rather than at skill/.
        self.assertTrue((skills_cmd.skill_source("xo-cowork") / "SKILL.md").is_file())
        files = skills_cmd.rendered("xo-cowork", "claude")
        self.assertRegex(skills_cmd.build_id("xo-cowork"), r"^[0-9a-f]{8}$")
        self.assertIn("edit extras/cowork/ in that clone", files[skills_cmd.MARKER])
        self.assertIn(skills_cmd.STAMP_PREFIX, files["SKILL.md"])
        # A companion with no directory in this clone is not offered at all.
        with mock.patch.object(
            skills_cmd, "OPTIONAL_SKILLS", {"xo-ghost": "extras/ghost"}
        ), mock.patch.object(skills_cmd, "OPTIONAL_NAMES", ("xo-ghost",)):
            self.assertEqual(skills_cmd.present_optional(), ())
            self.assertNotIn("xo-ghost", skills_cmd.routed_skills("claude"))


CANONICAL_SKILL = r"""---
name: xo-cowork
---

Run C:\dev\repos\xo\bin\xo.cmd.
Prompt files: "%XO_HOME%\cowork\requests\q.md"
Scratch project C:\dev\scratch, ledger slug scratch-3747be8a.
"""


class MachineRewrite(unittest.TestCase):
    """The canonical machine baked into skill text -> this machine.

    A skill that drives a local CLI has to print absolute Windows paths, so
    the sources carry one machine's literals and the installer rewrites
    them. Everything here runs against temporary roots with XO_HOME, the
    clone and the config all mocked -- the developer's real home is never
    consulted, let alone written to. No home or xo home is ever rewritten:
    job files reach the xo home through %XO_HOME%.
    """

    CANONICAL = (
        skills_cmd.CANONICAL_CLONE,
        skills_cmd.CANONICAL_SCRATCH,
        skills_cmd.CANONICAL_SCRATCH_KEY,
    )

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        # resolve(): a temp root can arrive as an 8.3 short path, and
        # paths.xo_home() resolves -- the two spellings must not differ.
        self.base = Path(self._tmp.name).resolve()
        self.clone = self.base / "clone"
        (self.clone / "skill" / "xo").mkdir(parents=True)
        (self.clone / "skill" / "xo" / "SKILL.md").write_text("core\n", encoding="utf-8")
        self.cowork = self.clone / "extras" / "cowork"
        self.cowork.mkdir(parents=True)
        (self.cowork / "SKILL.md").write_text(CANONICAL_SKILL, encoding="utf-8")
        (self.cowork / "dispatcher.ps1").write_text("# dispatcher\n", encoding="utf-8")
        self.xo_home = self.base / "xohome"
        self.scratch = self.base / "scratch"
        self._patches = [
            mock.patch.object(skills_cmd, "clone_root", return_value=self.clone),
            mock.patch.dict(
                os.environ,
                {
                    "XO_HOME": str(self.xo_home),
                    "CLAUDE_CONFIG_DIR": str(self.base / "claude"),
                    "CODEX_HOME": str(self.base / "codex"),
                },
            ),
            mock.patch.object(
                config, "defaults", return_value={"cowork_scratch": str(self.scratch)}
            ),
        ]
        for patch in self._patches:
            patch.start()

    def tearDown(self) -> None:
        for patch in reversed(self._patches):
            patch.stop()
        self._tmp.cleanup()

    def test_the_table_maps_every_canonical_value(self) -> None:
        values = skills_cmd.machine_values()
        self.assertEqual(set(values), set(self.CANONICAL))
        self.assertEqual(values[skills_cmd.CANONICAL_CLONE], str(self.clone))
        self.assertEqual(values[skills_cmd.CANONICAL_SCRATCH], str(self.scratch))
        self.assertEqual(
            values[skills_cmd.CANONICAL_SCRATCH_KEY], paths.key_for(self.scratch)
        )
        self.assertRegex(
            values[skills_cmd.CANONICAL_SCRATCH_KEY], r"^scratch-[0-9a-f]{8}$"
        )
        # The scratch path is the config key's, and falls back to the shared
        # default when `defaults()` does not carry the key.
        self.assertEqual(skills_cmd.cowork_scratch(), str(self.scratch))
        with mock.patch.object(config, "defaults", return_value={}):
            self.assertEqual(skills_cmd.cowork_scratch(), config.DEFAULT_COWORK_SCRATCH)

    def test_rendered_says_this_machine_and_never_the_canonical_one(self) -> None:
        text = skills_cmd.rendered("xo-cowork", "claude")["SKILL.md"]
        for actual in skills_cmd.machine_values().values():
            with self.subTest(actual=actual):
                self.assertIn(actual, text)
        for canonical in self.CANONICAL:
            with self.subTest(canonical=canonical):
                self.assertNotIn(canonical, text)
        # No home is baked in: the job path stays the environment variable,
        # whoever the user is and wherever XO_HOME points.
        self.assertIn('"%XO_HOME%\\cowork\\requests\\q.md"', text)
        self.assertNotIn(str(self.xo_home), text)

    def test_the_marker_and_the_stamp_survive_the_rewrite(self) -> None:
        files = skills_cmd.rendered("xo-cowork", "claude")
        self.assertIn(skills_cmd.MARKER, files)
        marker = files[skills_cmd.MARKER]
        self.assertIn(str(self.clone), marker)
        self.assertIn("extras/cowork", marker)
        build = skills_cmd.build_id("xo-cowork", "claude")
        self.assertIn(f"build {build}", marker)
        self.assertIn(skills_cmd.STAMP_PREFIX + build + "`", files["SKILL.md"])

    def test_the_build_id_does_not_move_with_the_machine(self) -> None:
        build = skills_cmd.build_id("xo-cowork", "claude")
        elsewhere = self.base / "someone-else"
        with mock.patch.object(
            config, "defaults", return_value={"cowork_scratch": str(elsewhere / "s")}
        ):
            self.assertEqual(skills_cmd.build_id("xo-cowork", "claude"), build)
            moved = skills_cmd.rendered("xo-cowork", "claude")["SKILL.md"]
            self.assertIn(str(elsewhere), moved)
            self.assertIn(skills_cmd.STAMP_PREFIX + build + "`", moved)

    def test_a_machine_that_already_is_the_canonical_one_is_left_alone(self) -> None:
        """Only values that DIFFER are rewritten -- so on the machine the
        text was written against, the install is the source byte for byte."""
        with mock.patch.object(
            skills_cmd, "clone_root", return_value=Path(skills_cmd.CANONICAL_CLONE)
        ), mock.patch.object(
            # ...still rendering the tiny fixture, not this repo's real
            # extras/cowork, which the canonical clone_root would point at.
            skills_cmd, "skill_source", return_value=self.cowork
        ), mock.patch.object(
            config,
            "defaults",
            return_value={"cowork_scratch": skills_cmd.CANONICAL_SCRATCH},
        ):
            values = skills_cmd.machine_values()
            self.assertEqual(
                [k for k in values if values[k] != k], [], values
            )
            text = skills_cmd.rendered("xo-cowork", "claude")["SKILL.md"]
            self.assertEqual(skills_cmd.unstamped(text), CANONICAL_SKILL)

    # Every canonical string, each in a shape the sequential rewrite used
    # to corrupt: the clone as a path prefix, a longer token that merely
    # STARTS with the canonical clone, the scratch project and its slug --
    # plus a job path through %XO_HOME%, which nothing may touch.
    OVERLAP_SKILL = r"""---
name: xo-cowork
---

Run C:\dev\repos\xo\bin\xo.cmd; the sibling clone is C:\dev\repos\xo-dev.
Prompt file "%XO_HOME%\cowork\requests\x.md".
Scratch C:\dev\scratch\notes.md, ledger slug scratch-3747be8a.
"""

    @contextlib.contextmanager
    def machine(self, *, clone: str, scratch: str):
        """Render OVERLAP_SKILL as a machine whose ACTUAL values are these.

        Deliberately literal strings rather than temp dirs: the whole point
        is an actual value that contains a canonical one, which no path
        under a temp root can be. Nothing is written or read at them --
        `skill_source` still points at the fixture in the temp clone -- so
        no directory has to exist for any of this.
        """
        (self.cowork / "SKILL.md").write_text(self.OVERLAP_SKILL, encoding="utf-8")
        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(skills_cmd, "clone_root", return_value=Path(clone))
            )
            stack.enter_context(
                mock.patch.object(skills_cmd, "skill_source", return_value=self.cowork)
            )
            stack.enter_context(
                mock.patch.object(
                    config, "defaults", return_value={"cowork_scratch": scratch}
                )
            )
            yield skills_cmd.rendered("xo-cowork", "claude")["SKILL.md"]

    def test_an_actual_value_that_contains_a_canonical_one_is_not_rewritten_twice(
        self,
    ) -> None:
        r"""The bug the one-pass rewrite exists for.

        A clone that lives UNDER the canonical scratch path
        (`C:\dev\scratch\xo`) would be rewritten correctly by a clone pass and
        then mangled by a later scratch pass into `D:\scratch\xo`, which is
        nobody's clone. One pass reads only the original text, so it cannot
        happen.
        """
        with self.machine(clone=r"C:\dev\scratch\xo", scratch=r"D:\scratch") as text:
            self.assertIn(r"C:\dev\scratch\xo\bin\xo.cmd", text)
            self.assertNotIn(r"D:\scratch\xo", text)
            # The scratch path itself still IS rewritten where it stands alone.
            self.assertIn(r"Scratch D:\scratch\notes.md", text)

    def test_an_actual_scratch_path_that_contains_the_canonical_clone(self) -> None:
        r"""Same hazard, the other pair: a scratch under `C:\dev\repos\xo`."""
        with self.machine(clone=r"D:\src\xo", scratch=r"C:\dev\repos\xo\scratch") as text:
            self.assertIn(r"Scratch C:\dev\repos\xo\scratch\notes.md", text)
            self.assertNotIn(r"D:\src\xo\scratch", text)
            self.assertIn(r"Run D:\src\xo\bin\xo.cmd", text)

    def test_the_longer_key_wins_where_one_key_is_a_prefix_of_another(self) -> None:
        r"""Python's `|` is first-match, so the rewriter sorts keys longest
        first. No two canonical paths overlap today; the rule has to hold for
        the next one added."""
        rewrite = skills_cmd._rewriter({r"C:\dev": "X", r"C:\dev\scratch": "Y"})
        self.assertEqual(rewrite(r"C:\dev\scratch\a C:\dev\b"), r"Y\a X\b")

    def test_a_canonical_string_is_rewritten_where_it_is_a_prefix(self) -> None:
        r"""Documented and intended: no word boundary.

        The skill text uses these values as path PREFIXES, so a longer
        token that starts with one (`C:\dev\repos\xo-dev`) is rewritten as
        a prefix too, tail kept.
        """
        with self.machine(clone=r"D:\src\xo", scratch=r"D:\scratch") as text:
            self.assertIn(r"D:\src\xo-dev", text)
            for canonical in self.CANONICAL:
                with self.subTest(canonical=canonical):
                    self.assertNotIn(canonical, text)
            # ...and the environment-variable path is left exactly as written.
            self.assertIn(r'"%XO_HOME%\cowork\requests\x.md"', text)

    def test_the_dispatcher_ships_as_a_file_of_the_skill(self) -> None:
        self.assertIn("dispatcher.ps1", skills_cmd.rendered("xo-cowork", "claude"))


class CoworkSkillText(unittest.TestCase):
    """The real extras/cowork/ source, as this clone renders it."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.files = skills_cmd.rendered("xo-cowork", "claude")

    def test_the_dispatcher_is_a_file_beside_the_skill(self) -> None:
        self.assertTrue(
            (skills_cmd.skill_source("xo-cowork") / "dispatcher.ps1").is_file()
        )
        self.assertIn("dispatcher.ps1", self.files)
        script = self.files["dispatcher.ps1"]
        # Machine-neutral: it resolves its own base from the environment, so
        # the rewrite table has nothing to do to it.
        self.assertIn("$env:USERPROFILE", script)
        self.assertIn("$env:XO_HOME", script)
        for canonical in MachineRewrite.CANONICAL:
            self.assertNotIn(canonical, script)

    def test_the_setup_command_replaced_the_pasted_lines(self) -> None:
        text = self.files["SKILL.md"]
        self.assertNotIn("schtasks", text)
        self.assertNotIn("Get-ChildItem", text)
        self.assertIn("cowork setup", text)

    def test_job_paths_name_no_user(self) -> None:
        r"""A different username or a relocated XO_HOME needs no re-render:
        every job reaches the xo home through %XO_HOME%, and sets it first.
        Checked on the SOURCE, so a clone installed under a user profile
        cannot make it look otherwise."""
        source = (skills_cmd.skill_source("xo-cowork") / "SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("C:\\Users", source)
        self.assertIn(r'if not defined XO_HOME set "XO_HOME=%USERPROFILE%\.xo"', source)
        self.assertIn(r'"%XO_HOME%\cowork\requests\<name>.md"', source)


class Targets(unittest.TestCase):
    """`install-skills --target` against temporary roots and a fake clone."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.clone = base / "clone"
        source = self.clone / "skill"
        (source / "xo").mkdir(parents=True)
        (source / "xo" / "SKILL.md").write_text(
            "run " + skills_cmd.CANONICAL_CLONE + "\\bin\\xo.cmd\n" + SOURCE,
            encoding="utf-8",
        )
        (source / "xo-handoff").mkdir()
        (source / "xo-handoff" / "SKILL.md").write_text("neutral\n", encoding="utf-8")
        # The opt-in one: NOT under skill/ -- it lives in extras/, and is
        # installed only when asked for (skills_cmd.OPTIONAL_SKILLS).
        self.cowork = self.clone / "extras" / "cowork"
        self.cowork.mkdir(parents=True)
        (self.cowork / "SKILL.md").write_text("cowork\n", encoding="utf-8")
        # The other opt-in, xo-crew, lives beside its code in alpha/room/.
        crew = self.clone / "alpha" / "room" / "skill" / "xo-crew"
        crew.mkdir(parents=True)
        (crew / "SKILL.md").write_text("crew\n", encoding="utf-8")
        self.claude_home = base / "claude"
        self.codex_home = base / "codex"
        self._env = mock.patch.dict(
            os.environ,
            {"CLAUDE_CONFIG_DIR": str(self.claude_home), "CODEX_HOME": str(self.codex_home)},
        )
        self._env.start()
        self._clone = mock.patch.object(skills_cmd, "clone_root", return_value=self.clone)
        self._clone.start()

    def tearDown(self) -> None:
        self._clone.stop()
        self._env.stop()
        self._tmp.cleanup()

    def run_cmd(self, *argv: str) -> tuple[int, str]:
        args = build_parser().parse_args(["install-skills", *argv])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = skills_cmd.run(args)
        return code, out.getvalue()

    def installed(self, host: str, name: str = "xo") -> Path:
        return skills_cmd.host_root(host) / name

    def test_roots_honor_the_overrides_and_stay_in_the_sandbox(self) -> None:
        self.assertEqual(skills_cmd.host_root("claude"), self.claude_home / "skills")
        self.assertEqual(skills_cmd.host_root("codex"), self.codex_home / "skills")
        for host in skills_cmd.HOSTS:
            self.assertTrue(str(skills_cmd.host_root(host)).startswith(self._tmp.name))

    def test_default_target_is_claude_only(self) -> None:
        code, text = self.run_cmd()
        self.assertEqual(code, 0, text)
        self.assertIn("skills (claude)", text)
        self.assertNotIn("skills (codex)", text)
        self.assertTrue((self.installed("claude") / "SKILL.md").is_file())
        self.assertTrue((self.installed("claude", "xo-handoff") / "SKILL.md").is_file())
        self.assertFalse(self.codex_home.exists(), "default target touched CODEX_HOME")

    HINT = (
        "  [--] xo-cowork    optional; not installed  "
        "(xo install-skills --with xo-cowork adds it; Cowork sessions only)"
    )

    def test_an_optional_skill_is_not_installed_unasked(self) -> None:
        code, text = self.run_cmd()
        self.assertEqual(code, 0, text)
        self.assertIn(self.HINT, text)
        self.assertFalse(self.installed("claude", "xo-cowork").exists())
        # ...and declining it is not drift: --check is clean and says nothing
        # about anything being stale.
        code, text = self.run_cmd("--check")
        self.assertEqual(code, 0, text)
        self.assertIn(self.HINT, text)
        self.assertNotIn("stale", text)

    def test_with_installs_the_optional_skill_and_the_choice_sticks(self) -> None:
        code, text = self.run_cmd("--with", "xo-cowork")
        self.assertEqual(code, 0, text)
        self.assertNotIn(self.HINT, text)
        self.assertIn("[ok] xo-cowork", text)
        target = self.installed("claude", "xo-cowork")
        self.assertTrue((target / "SKILL.md").is_file())
        self.assertTrue((target / skills_cmd.MARKER).is_file())
        # Installed FROM extras/, and the marker says so rather than sending
        # an operator to a skill/ directory that does not exist.
        self.assertEqual(
            skills_cmd.unstamped((target / "SKILL.md").read_text(encoding="utf-8")),
            "cowork\n",
        )
        marker = (target / skills_cmd.MARKER).read_text(encoding="utf-8")
        self.assertIn("edit extras/cowork/ in that clone", marker)
        self.assertIn(f"build {skills_cmd.build_id('xo-cowork')}", marker)
        self.assertNotIn("skill/xo-cowork", marker)
        # ...and once installed, `--check` calls it in sync, not drift.
        code, text = self.run_cmd("--check")
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] xo-cowork    in sync", text)

        # A plain run afterwards keeps it current WITHOUT the flag: it is
        # installed and managed, so it is in scope.
        self.assertTrue(skills_cmd.in_scope("xo-cowork", "claude"))
        code, text = self.run_cmd()
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] xo-cowork    already current", text)
        self.assertNotIn(self.HINT, text)

        # ...and a plain --check reports it stale when the source moves on.
        (self.cowork / "SKILL.md").write_text("v2\n", encoding="utf-8")
        code, text = self.run_cmd("--check")
        self.assertEqual(code, 1)
        self.assertIn("[!!] xo-cowork    stale", text)
        self.assertIn("stale -- run `xo install-skills`", text)
        code, text = self.run_cmd()
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] xo-cowork", text)
        self.assertEqual(
            skills_cmd.unstamped(
                (self.installed("claude", "xo-cowork") / "SKILL.md").read_text(
                    encoding="utf-8"
                )
            ),
            "v2\n",
        )

    def test_with_all_takes_every_optional_skill(self) -> None:
        code, text = self.run_cmd("--with", "all")
        self.assertEqual(code, 0, text)
        for name in skills_cmd.OPTIONAL_NAMES:
            self.assertTrue((self.installed("claude", name) / "SKILL.md").is_file())

    def test_an_optional_skill_codex_does_not_receive_says_so_once(self) -> None:
        code, text = self.run_cmd("--with", "xo-cowork", "--target", "codex")
        self.assertEqual(code, 0, text)
        self.assertIn("[--] xo-cowork    not available for codex", text)
        self.assertFalse(self.installed("codex", "xo-cowork").exists())
        # The codex section lists only what codex receives -- no hint line
        # for a skill that would never go there. (xo-crew does go to codex,
        # so its own hint line is fine.)
        self.assertFalse([l for l in text.splitlines()
                          if "xo-cowork" in l and "optional; not installed" in l])

    def test_with_all_still_installs_the_claude_half(self) -> None:
        code, text = self.run_cmd("--with", "xo-cowork", "--target", "all")
        self.assertEqual(code, 0, text)
        self.assertTrue((self.installed("claude", "xo-cowork") / "SKILL.md").is_file())
        self.assertFalse(self.installed("codex", "xo-cowork").exists())

    def test_in_scope_rule(self) -> None:
        # Core: always in scope for the host that receives it.
        self.assertTrue(skills_cmd.in_scope("xo", "claude"))
        self.assertTrue(skills_cmd.in_scope("xo", "codex"))
        self.assertTrue(skills_cmd.in_scope("xo-handoff", "claude"))
        self.assertFalse(skills_cmd.in_scope("xo-handoff", "codex"))
        # Optional: only when named, or already installed and managed.
        self.assertFalse(skills_cmd.in_scope("xo-cowork", "claude"))
        self.assertTrue(skills_cmd.in_scope("xo-cowork", "claude", ("xo-cowork",)))
        self.assertTrue(skills_cmd.in_scope("xo-cowork", "claude", ("all",)))
        self.assertFalse(skills_cmd.in_scope("xo-cowork", "codex", ("xo-cowork",)))
        # An unmanaged directory at the target is somebody else's, not an
        # opt-in: it must not pull the skill into scope.
        foreign = self.installed("claude", "xo-cowork")
        foreign.mkdir(parents=True)
        (foreign / "SKILL.md").write_text("theirs\n", encoding="utf-8")
        self.assertFalse(skills_cmd.in_scope("xo-cowork", "claude"))
        code, text = self.run_cmd()
        self.assertEqual(code, 0, text)
        self.assertEqual((foreign / "SKILL.md").read_text(encoding="utf-8"), "theirs\n")
        # Named, it is treated like any other skill -- including the refusal
        # to replace a directory xo did not write.
        code, text = self.run_cmd("--with", "xo-cowork")
        self.assertEqual(code, 1)
        self.assertIn("was not installed by xo", text)
        code, text = self.run_cmd("--with", "xo-cowork", "--replace")
        self.assertEqual(code, 0, text)
        self.assertTrue(skills_cmd.managed(foreign))
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.in_scope("xo-cowork", "gemini")

    def test_codex_target_installs_the_codex_rendering_of_xo_only(self) -> None:
        code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 0, text)
        self.assertIn("skills (codex)", text)
        self.assertNotIn("skills (claude)", text)
        skill = (self.installed("codex") / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("codex only", skill)
        self.assertNotIn("claude only", skill)
        self.assertNotIn("<!--", skill)
        self.assertIn(str(self.clone), skill)
        self.assertNotIn(skills_cmd.CANONICAL_CLONE, skill)
        self.assertTrue((self.installed("codex") / skills_cmd.MARKER).is_file())
        self.assertFalse(self.installed("codex", "xo-handoff").exists())
        self.assertFalse(self.claude_home.exists(), "codex target touched the Claude root")

    def test_all_installs_both_and_check_drifts_per_target(self) -> None:
        code, text = self.run_cmd("--target", "all")
        self.assertEqual(code, 0, text)
        self.assertIn("skills (claude)", text)
        self.assertIn("skills (codex)", text)
        claude = (self.installed("claude") / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("claude only", claude)
        self.assertNotIn("codex only", claude)
        self.assertEqual(self.run_cmd("--target", "all", "--check")[0], 0)

        (self.installed("codex") / "SKILL.md").write_text("tampered", encoding="utf-8")
        code, text = self.run_cmd("--target", "all", "--check")
        self.assertEqual(code, 1)
        codex_section = text.split("skills (codex)")[1]
        claude_section = text.split("skills (codex)")[0]
        self.assertIn("[!!] xo           stale", codex_section)
        self.assertIn("[ok] xo           in sync", claude_section)
        # --check never writes
        self.assertEqual(
            (self.installed("codex") / "SKILL.md").read_text(encoding="utf-8"), "tampered"
        )
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    def test_an_unmanaged_directory_is_reported_and_left_alone(self) -> None:
        for host in skills_cmd.HOSTS:
            with self.subTest(host):
                theirs = self.installed(host)
                theirs.mkdir(parents=True)
                (theirs / "SKILL.md").write_text("somebody else's xo skill", encoding="utf-8")
                (theirs / "notes.md").write_text("keep me", encoding="utf-8")

                self.assertEqual(skills_cmd.status("xo", host)[0], skills_cmd.FOREIGN)
                code, text = self.run_cmd("--target", host, "--check")
                self.assertEqual(code, 1)
                self.assertIn("not managed by xo", text)
                self.assertIn("--replace", text)

                code, text = self.run_cmd("--target", host)
                self.assertEqual(code, 1, text)
                self.assertIn("could not install", text)
                self.assertIn("--replace", text)
                self.assertEqual(
                    (theirs / "SKILL.md").read_text(encoding="utf-8"), "somebody else's xo skill"
                )
                self.assertTrue((theirs / "notes.md").is_file())

                code, text = self.run_cmd("--target", host, "--replace")
                self.assertEqual(code, 0, text)
                self.assertIn("not managed by xo before", text)
                self.assertFalse((theirs / "notes.md").exists())
                self.assertTrue((theirs / skills_cmd.MARKER).is_file())
                self.assertEqual(skills_cmd.status("xo", host)[0], skills_cmd.IN_SYNC)

    def test_two_hosts_sharing_one_root_cannot_clobber_each_other(self) -> None:
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.claude_home)}):
            self.assertEqual(skills_cmd.host_root("claude"), skills_cmd.host_root("codex"))
            # --target all refuses before touching anything
            code, text = self.run_cmd("--target", "all")
            self.assertEqual(code, 1)
            self.assertIn("both resolve to", text)
            self.assertFalse(self.installed("claude").exists())
            # one at a time: the second host's install refuses to overwrite the first's
            self.assertEqual(self.run_cmd("--target", "claude")[0], 0)
            self.assertEqual(skills_cmd.marker_host(self.installed("claude")), "claude")
            code, text = self.run_cmd("--target", "codex")
            self.assertEqual(code, 1, text)
            self.assertIn("holds xo's 'claude' rendering", text)
            self.assertIn("claude only", (self.installed("claude") / "SKILL.md").read_text(encoding="utf-8"))
            state, detail = skills_cmd.status("xo", "codex")
            self.assertEqual(state, skills_cmd.FOREIGN)
            self.assertIn("for host 'claude', not 'codex'", detail)
            self.assertEqual(skills_cmd.status("xo", "claude")[0], skills_cmd.IN_SYNC)
            # --replace is the explicit override, as for any foreign directory
            self.assertEqual(self.run_cmd("--target", "codex", "--replace")[0], 0)
            self.assertEqual(skills_cmd.marker_host(self.installed("codex")), "codex")

    def test_a_managed_install_is_replaced_without_the_flag(self) -> None:
        self.run_cmd("--target", "codex")
        orphan = self.installed("codex") / "GONE.md"
        orphan.write_text("from an older version", encoding="utf-8")
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.STALE)
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        self.assertFalse(orphan.exists())

    def test_a_bom_in_the_source_does_not_lift_the_stamp_above_the_frontmatter(self) -> None:
        source = self.clone / "skill" / "xo" / "SKILL.md"
        source.write_bytes(b"\xef\xbb\xbf---\nname: xo\n---\n\n# body\n")
        text = skills_cmd.rendered("xo", "codex")["SKILL.md"]
        self.assertTrue(text.startswith("---\nname: xo\n---\n\n> xo skill build `"), text[:60])
        self.assertNotIn("\ufeff", text)

    def test_a_marker_without_a_host_is_still_ours(self) -> None:
        self.run_cmd("--target", "codex")
        marker = self.installed("codex") / skills_cmd.MARKER
        marker.write_text("installed by an older xo\n", encoding="utf-8")
        self.assertIsNone(skills_cmd.marker_host(self.installed("codex")))
        state, detail = skills_cmd.status("xo", "codex")
        self.assertEqual(state, skills_cmd.STALE)
        self.assertNotIn("None", detail)
        code, text = self.run_cmd("--target", "codex")  # no --replace needed
        self.assertEqual(code, 0, text)
        self.assertEqual(skills_cmd.marker_host(self.installed("codex")), "codex")

    def _tree(self, target: Path) -> dict[str, bytes]:
        # bytes, not text: "the previous install is intact" means byte for
        # byte, and a decode would quietly forgive an encoding change.
        return {
            p.relative_to(target).as_posix(): p.read_bytes()
            for p in sorted(target.rglob("*"))
            if p.is_file()
        }

    def _scratch_names(self, host: str = "codex") -> list[str]:
        return sorted(
            p.name for p in skills_cmd.host_root(host).iterdir() if p.name.startswith(".")
        )

    def test_a_failed_install_leaves_the_previous_one_intact(self) -> None:
        (self.clone / "skill" / "xo" / "extra.md").write_text("first\n", encoding="utf-8")
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        before = self._tree(target)
        self.assertIn(skills_cmd.MARKER, before)

        # the source moves on, so the reinstall has real work to do
        (self.clone / "skill" / "xo" / "extra.md").write_text("second\n", encoding="utf-8")
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.STALE)

        real = Path.write_text
        calls: list[Path] = []

        def flaky(path, *a, **kw):
            calls.append(path)
            if len(calls) == 2:
                raise PermissionError(13, "used by another process")
            return real(path, *a, **kw)

        with mock.patch.object(Path, "write_text", flaky):
            with self.assertRaises(PermissionError):
                skills_cmd.install("xo", "codex")

        self.assertEqual(self._tree(target), before)
        # still ours: the marker survived, so a plain reinstall takes it over
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.STALE)
        self.assertEqual(
            sorted(p.name for p in skills_cmd.host_root("codex").iterdir()), ["xo"]
        )
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    def test_a_successful_install_leaves_no_scratch_directories(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        orphan = self.installed("codex") / "GONE.md"
        orphan.write_text("from an older version", encoding="utf-8")
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        self.assertFalse(orphan.exists())
        self.assertEqual(
            sorted(p.name for p in skills_cmd.host_root("codex").iterdir()), ["xo"]
        )
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    # -- the swap: ownership, scratch directories, and the recovery path ----
    #
    # install() renders into a staging directory, moves the old target aside
    # to `.<name>.xo-old`, renames staging in, and drops the old one. Each
    # test below breaks one step and asserts the same thing: the previous
    # install is never deleted, and the operator gets a line rather than a
    # traceback (codex review of the staged installer, 2026-09-04).

    def test_ownership_is_rechecked_immediately_before_the_swap(self) -> None:
        """Somebody takes the directory over while we are staging."""
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")
        before = self._tree(target)

        real = Path.write_text

        def steal(path, *a, **kw):
            result = real(path, *a, **kw)
            marker = target / skills_cmd.MARKER
            if marker.is_file():  # no longer ours by the time we would swap
                marker.unlink()
            return result

        with mock.patch.object(Path, "write_text", steal):
            with self.assertRaises(skills_cmd.SkillError) as caught:
                skills_cmd.install("xo", "codex")
        self.assertIn("changed", str(caught.exception))
        self.assertFalse((target / "extra.md").exists(), "swapped anyway")
        self.assertEqual(
            self._tree(target), {k: v for k, v in before.items() if k != skills_cmd.MARKER}
        )
        self.assertEqual(self._scratch_names(), [])
        # --replace is still the operator's override, at the recheck too
        with mock.patch.object(Path, "write_text", steal):
            skills_cmd.install("xo", "codex", replace=True)
        self.assertEqual((target / "extra.md").read_text(encoding="utf-8"), "new\n")

    def test_a_leftover_staging_directory_is_never_written_into(self) -> None:
        """A staging directory that cannot be removed must not be reused."""
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        root = skills_cmd.host_root("codex")
        leftover = root / ".xo.xo-staging"
        leftover.mkdir()
        (leftover / "STOWAWAY.md").write_text("from a crashed run\n", encoding="utf-8")
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")

        real = shutil.rmtree

        def stubborn(path, *a, **kw):
            if Path(path) == leftover:  # a handle nobody can drop
                return None
            return real(path, *a, **kw)

        with mock.patch.object(skills_cmd.shutil, "rmtree", stubborn):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 0, text)
        target = self.installed("codex")
        self.assertFalse((target / "STOWAWAY.md").exists(), "staged into a leftover")
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)
        self.assertEqual(
            (leftover / "STOWAWAY.md").read_text(encoding="utf-8"), "from a crashed run\n"
        )

    def test_an_old_directory_that_cannot_be_removed_is_a_note_not_a_failure(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")
        old = skills_cmd.host_root("codex") / ".xo.xo-old"

        real = shutil.rmtree

        def stubborn(path, *a, **kw):
            if Path(path) == old and old.exists():
                raise PermissionError(13, "used by another process")
            return real(path, *a, **kw)

        with mock.patch.object(skills_cmd.shutil, "rmtree", stubborn):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 0, text)
        self.assertIn("[ok] xo", text)
        self.assertIn("note: could not remove", text)
        self.assertIn(str(old), text)
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    def test_a_stale_old_directory_that_cannot_be_removed_fails_cleanly(self) -> None:
        """Failure injected at the initial cleanup: a line, and nothing lost."""
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        before = self._tree(target)
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")
        old = skills_cmd.host_root("codex") / ".xo.xo-old"
        old.mkdir()
        (old / "junk.md").write_text("from a crashed run\n", encoding="utf-8")

        real = shutil.rmtree

        def stubborn(path, *a, **kw):
            if Path(path) == old:
                return None
            return real(path, *a, **kw)

        with mock.patch.object(skills_cmd.shutil, "rmtree", stubborn):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 1, text)
        self.assertIn("[!!] xo", text)
        self.assertIn("could not install", text)
        self.assertEqual(self._tree(target), before)
        self.assertEqual(self._scratch_names(), [".xo.xo-old"])

    def test_a_staging_directory_that_cannot_be_created_leaves_the_install_alone(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        before = self._tree(target)
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")

        real = Path.mkdir

        def flaky(path, *a, **kw):
            if ".xo-staging" in path.name:
                raise PermissionError(13, "used by another process")
            return real(path, *a, **kw)

        with mock.patch.object(Path, "mkdir", flaky):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 1, text)
        self.assertIn("could not install", text)
        self.assertEqual(self._tree(target), before)
        self.assertEqual(self._scratch_names(), [])

    def test_a_failed_move_aside_leaves_the_previous_install_intact(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        before = self._tree(target)
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")

        real = os.replace

        def flaky(src, dst, *a, **kw):
            if Path(dst).name.endswith(".xo-old"):
                raise PermissionError(13, "used by another process")
            return real(src, dst, *a, **kw)

        with mock.patch.object(skills_cmd.os, "replace", flaky):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 1, text)
        self.assertIn("could not install", text)
        self.assertEqual(self._tree(target), before)
        self.assertEqual(self._scratch_names(), [])

    def test_a_failed_swap_puts_the_previous_install_back(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        before = self._tree(target)
        (self.clone / "skill" / "xo" / "extra.md").write_text("new\n", encoding="utf-8")

        real = os.replace

        def flaky(src, dst, *a, **kw):
            if ".xo-staging" in Path(src).name:
                raise PermissionError(13, "used by another process")
            return real(src, dst, *a, **kw)

        with mock.patch.object(skills_cmd.os, "replace", flaky):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 1, text)
        self.assertIn("could not install", text)
        self.assertEqual(self._tree(target), before)  # byte for byte
        self.assertEqual(self._scratch_names(), [])
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    def test_a_double_rename_failure_never_deletes_the_previous_install(self) -> None:
        """The swap fails AND the previous install cannot be put back."""
        (self.clone / "skill" / "xo" / "extra.md").write_text("first\n", encoding="utf-8")
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        before = self._tree(target)
        (self.clone / "skill" / "xo" / "extra.md").write_text("second\n", encoding="utf-8")
        old = skills_cmd.host_root("codex") / ".xo.xo-old"

        real = os.replace

        def never(src, dst, *a, **kw):
            if Path(dst) == target:  # staging -> target AND old -> target
                raise PermissionError(13, "used by another process")
            return real(src, dst, *a, **kw)

        with mock.patch.object(skills_cmd.os, "replace", never):
            with self.assertRaises(skills_cmd.SkillError) as caught:
                skills_cmd.install("xo", "codex")
        self.assertIn(str(old), str(caught.exception))
        self.assertFalse(target.exists())
        self.assertEqual(self._tree(old), before, "the only copy was not kept whole")
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.MISSING)

        # the next run restores it instead of sweeping it away as a leftover
        code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 0, text)
        self.assertIn("restored the previous install", text)
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)
        self.assertEqual((target / "extra.md").read_text(encoding="utf-8"), "second\n")
        self.assertEqual(self._scratch_names(), [])

    def test_a_marker_that_is_not_utf8_is_still_ours(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        target = self.installed("codex")
        (target / skills_cmd.MARKER).write_bytes(
            b"installed by `xo install-skills --target codex` from caf\xe9\n"
        )
        self.assertIsNone(skills_cmd.marker_host(target))
        self.assertTrue(skills_cmd.managed(target))
        state, detail = skills_cmd.status("xo", "codex")
        self.assertEqual(state, skills_cmd.STALE)
        self.assertNotIn("Traceback", detail)
        code, text = self.run_cmd("--target", "codex")  # no --replace needed
        self.assertEqual(code, 0, text)
        self.assertEqual(skills_cmd.marker_host(target), "codex")
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    def test_a_source_that_breaks_after_the_install_is_a_line_not_a_traceback(self) -> None:
        """status() succeeds, the install runs, the verifying status() raises."""
        real = skills_cmd.status
        seen: list[str] = []

        def flaky(name, host=skills_cmd.DEFAULT_HOST):
            seen.append(name)
            if seen.count(name) == 2:
                raise skills_cmd.SkillError(f"skill/{name}/SKILL.md: not utf-8")
            return real(name, host)

        with mock.patch.object(skills_cmd, "status", flaky):
            code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 1, text)
        self.assertIn("[!!] xo", text)
        self.assertIn("not utf-8", text)

    def test_a_source_that_is_not_utf8_is_a_line_not_a_traceback(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        (self.clone / "skill" / "xo" / "SKILL.md").write_bytes(
            b"---\nname: xo\n---\ncaf\xe9\n"
        )
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.status("xo", "codex")
        with self.assertRaises(skills_cmd.SkillError):
            skills_cmd.build_id("xo", "codex")
        code, text = self.run_cmd("--target", "codex", "--check")
        self.assertEqual(code, 1)
        self.assertIn("[!!] xo           cannot render:", text)
        # and the writing path is a line too, not a traceback
        code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 1)
        self.assertIn("[!!] xo", text)

    def test_an_installed_file_that_is_not_utf8_is_stale_not_a_traceback(self) -> None:
        self.assertEqual(self.run_cmd("--target", "codex")[0], 0)
        installed = self.installed("codex")
        (installed / "SKILL.md").write_bytes(b"---\nname: xo\n---\ncaf\xe9\n")
        self.assertIsNone(skills_cmd.installed_build(installed))
        state, _ = skills_cmd.status("xo", "codex")
        self.assertEqual(state, skills_cmd.STALE)
        code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 0, text)
        self.assertEqual(skills_cmd.status("xo", "codex")[0], skills_cmd.IN_SYNC)

    def test_a_source_that_cannot_render_is_a_line_not_a_traceback(self) -> None:
        (self.clone / "skill" / "xo" / "SKILL.md").write_text(
            "<!-- host:gemini -->\nx\n<!-- /host -->\n", encoding="utf-8"
        )
        code, text = self.run_cmd("--target", "all")
        self.assertEqual(code, 1)
        self.assertIn("[!!] xo", text)
        self.assertIn("unknown host 'gemini'", text)
        self.assertFalse(self.installed("codex").exists())
        self.assertFalse(self.installed("claude").exists())
        # the neutral skill still installs; one bad source does not block the rest
        self.assertTrue(self.installed("claude", "xo-handoff").is_dir())

    def test_build_id_is_content_derived_and_clone_path_independent(self) -> None:
        before = skills_cmd.build_id("xo", "codex")
        self.assertRegex(before, r"^[0-9a-f]{8}$")
        elsewhere = self.clone.parent / "elsewhere" / "xo"
        shutil.copytree(self.clone, elsewhere)
        with mock.patch.object(skills_cmd, "clone_root", return_value=elsewhere):
            # the same source in a different clone location renders a different
            # launcher path but the same build id
            self.assertEqual(skills_cmd.build_id("xo", "codex"), before)
            self.assertIn(str(elsewhere), skills_cmd.rendered("xo", "codex")["SKILL.md"])
        self.run_cmd("--target", "codex")
        installed = self.installed("codex")
        self.assertEqual(skills_cmd.installed_build(installed), before)
        self.assertIn(f"build {before}", (installed / skills_cmd.MARKER).read_text(encoding="utf-8"))
        code, text = self.run_cmd("--target", "codex", "--check")
        self.assertEqual(code, 0)
        self.assertIn(f"(build {before})", text)

        (self.clone / "skill" / "xo" / "SKILL.md").write_text("changed\n", encoding="utf-8")
        after = skills_cmd.build_id("xo", "codex")
        self.assertNotEqual(after, before)
        state, detail = skills_cmd.status("xo", "codex")
        self.assertEqual(state, skills_cmd.STALE)
        self.assertIn(f"installed build {before}, clone renders {after}", detail)
        code, text = self.run_cmd("--target", "codex")
        self.assertEqual(code, 0)
        self.assertIn(f"build {after}", text)
        self.assertEqual(skills_cmd.installed_build(installed), after)

    def test_stamp_helpers(self) -> None:
        line = "> xo skill build `deadbeef` (test)\n"
        with_front = skills_cmd.stamp("---\nname: x\n---\n\n# T\nbody\n", line)
        self.assertEqual(with_front, "---\nname: x\n---\n\n" + line + "\n# T\nbody\n")
        self.assertEqual(skills_cmd.unstamped(with_front), "---\nname: x\n---\n\n# T\nbody\n")
        bare = skills_cmd.stamp("body\n", line)
        self.assertEqual(bare, line + "\nbody\n")
        self.assertEqual(skills_cmd.unstamped(bare), "body\n")
        self.assertEqual(skills_cmd.unstamped("no stamp\n"), "no stamp\n")

    def test_parser_surface(self) -> None:
        parser = build_parser()
        args = parser.parse_args(["install-skills"])
        self.assertEqual((args.target, args.check, args.replace), ("claude", False, False))
        self.assertIsNone(args.with_)
        args = parser.parse_args(["install-skills", "--target", "all", "--check", "--replace"])
        self.assertEqual((args.target, args.check, args.replace), ("all", True, True))
        args = parser.parse_args(["install-skills", "--with", "xo-cowork"])
        self.assertEqual(args.with_, ["xo-cowork"])
        args = parser.parse_args(["install-skills", "--with", "xo-cowork", "--with", "all"])
        self.assertEqual(args.with_, ["xo-cowork", "all"])
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                parser.parse_args(["install-skills", "--target", "gemini"])
            # Only an optional skill can be asked for; a core one is not a
            # choice, and a typo is not silently ignored.
            with self.assertRaises(SystemExit):
                parser.parse_args(["install-skills", "--with", "xo"])


class DoctorSkills(DoctorCase):
    """Doctor's two skills sections, with `skills_cmd.status` stubbed per host."""

    def states(self, table: dict) -> None:
        self._skills.stop()

        def fake_status(name, host="claude"):
            return table.get((name, host), (skills_cmd.IN_SYNC, "in sync (test)"))

        self._skills = mock.patch.object(skills_cmd, "status", side_effect=fake_status)
        self._skills.start()

    def sections(self, text: str) -> tuple[str, str]:
        claude, codex = text.split("skills (codex)")
        return claude.split("skills (claude)")[1], codex.split("layout")[0]

    def setUp(self) -> None:
        super().setUp()
        self.provision_profiles()

    def opt_in(self, name: str = "xo-cowork", host: str = "claude") -> Path:
        """Make an xo-managed install of an optional skill exist at the
        target, the way `--with` would -- that is what puts it in scope."""
        target = skills_cmd.host_root(host) / name
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("cowork\n", encoding="utf-8")
        (target / skills_cmd.MARKER).write_text(
            f"installed by `xo install-skills --target {host}` from x\n", encoding="utf-8"
        )
        return target

    def test_an_optional_skill_nobody_asked_for_is_a_hint_not_a_failure(self) -> None:
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        claude, codex = self.sections(text)
        self.assertIn("[--] xo-cowork", claude)
        self.assertIn("optional; not installed (xo install-skills --with xo-cowork)", claude)
        self.assertIn("healthy", text)
        # It is not routed to codex at all, so it gets no line there.
        self.assertNotIn("xo-cowork", codex)

    def test_a_declined_optional_skill_does_not_block_a_complete_install(self) -> None:
        # Claude is complete without it; the Codex install may be missing
        # and still be [--]. (The `complete` computation counts only
        # in-scope skills.)
        self.states({("xo", "codex"): (skills_cmd.MISSING, "/nowhere")})
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        claude, codex = self.sections(text)
        self.assertIn("[--] xo-cowork", claude)
        self.assertIn("[--] xo ", codex)
        self.assertIn("healthy", text)

    def test_an_installed_optional_skill_is_checked_like_the_others(self) -> None:
        self.opt_in()
        code, text = self.doctor(CODEX_ONLY)
        claude, _ = self.sections(text)
        self.assertIn("[ok] xo-cowork", claude)
        # Other optional skills may still say "not installed"; this one mustn't.
        self.assertFalse([l for l in claude.splitlines()
                          if "xo-cowork" in l and "optional; not installed" in l])
        # The skills section is what this test owns, so it is what gets
        # asserted -- not the exit code. Installing the optional skill also
        # brings doctor's `cowork` section into play, and an unconfigured
        # dispatcher on a temporary XO_HOME is that section's finding about
        # the machine, not a statement about the skill install.
        self.assertNotIn("[!!]", claude)

        self.states({("xo-cowork", "claude"): (skills_cmd.STALE, "differs: SKILL.md")})
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        claude, _ = self.sections(text)
        self.assertIn("[!!] xo-cowork", claude)
        self.assertIn("xo install-skills", claude)

    def test_a_missing_codex_skill_is_optional(self) -> None:
        self.states({("xo", "codex"): (skills_cmd.MISSING, "/nowhere")})
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        claude, codex = self.sections(text)
        self.assertIn("  [--] xo", codex)
        self.assertIn("--target codex", codex)
        self.assertIn("  [ok] xo", claude)
        self.assertIn("healthy", text)

    def test_a_stale_codex_skill_is_a_failure(self) -> None:
        self.states({("xo", "codex"): (skills_cmd.STALE, "differs: SKILL.md")})
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        _, codex = self.sections(text)
        self.assertIn("  [!!] xo", codex)
        self.assertIn("xo install-skills --target codex", codex)

    def test_a_foreign_directory_is_a_failure_on_either_host(self) -> None:
        for host in skills_cmd.HOSTS:
            with self.subTest(host):
                self.states({("xo", host): (skills_cmd.FOREIGN, "exists; --replace takes it over")})
                code, text = self.doctor(CODEX_ONLY)
                self.assertEqual(code, 1)
                section = self.sections(text)[skills_cmd.HOSTS.index(host)]
                self.assertIn("  [!!] xo", section)
                self.assertIn("--replace", section)

    def test_a_codex_only_setup_is_healthy(self) -> None:
        # SETUP.md permits installing only --target codex; doctor used to
        # contradict it (codex review of tranche 3, 2026-09-04).
        missing = {(name, "claude"): (skills_cmd.MISSING, "/nowhere") for name in skills_cmd.shipped()}
        self.states(missing)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        claude, codex = self.sections(text)
        self.assertIn("  [--] xo", claude)
        self.assertIn("  [ok] xo", codex)
        self.assertIn("healthy", text)

    def test_nothing_installed_anywhere_is_a_failure(self) -> None:
        missing = {(name, host): (skills_cmd.MISSING, "/nowhere")
                   for host in skills_cmd.HOSTS for name in skills_cmd.host_skills(host)}
        self.states(missing)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        claude, codex = self.sections(text)
        self.assertIn("  [!!] xo", claude)
        self.assertIn("  [!!] xo", codex)
        self.assertIn("no orchestrator has a complete install", text)

    def test_host_flag_holds_that_host_to_a_failure(self) -> None:
        # Finding 7: a Claude Code operator whose Claude skills vanished
        # while a Codex install is complete was told "healthy".
        missing = {(name, "claude"): (skills_cmd.MISSING, "/nowhere") for name in skills_cmd.shipped()}
        self.states(missing)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 0, text)
        code, text = self.doctor(CODEX_ONLY, host="claude")
        self.assertEqual(code, 1)
        claude, _ = self.sections(text)
        self.assertIn("  [!!] xo", claude)
        self.assertIn("required by --host claude", claude)
        code, text = self.doctor(CODEX_ONLY, host="codex")
        self.assertEqual(code, 0, text)
        args = build_parser().parse_args(["doctor", "--host", "codex"])
        self.assertEqual(args.host, "codex")

    def test_a_stale_host_does_not_count_as_complete(self) -> None:
        # Claude missing, Codex present but stale: nothing is complete.
        table = {(name, "claude"): (skills_cmd.MISSING, "/nowhere") for name in skills_cmd.shipped()}
        table[("xo", "codex")] = (skills_cmd.STALE, "differs: SKILL.md")
        self.states(table)
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        claude, codex = self.sections(text)
        self.assertIn("  [!!] xo", claude)
        self.assertIn("  [!!] xo", codex)

    def test_a_source_that_cannot_render_is_a_failure_line(self) -> None:
        self._skills.stop()
        self._skills = mock.patch.object(
            skills_cmd, "status", side_effect=skills_cmd.SkillError("skill/xo/SKILL.md: unclosed")
        )
        self._skills.start()
        code, text = self.doctor(CODEX_ONLY)
        self.assertEqual(code, 1)
        self.assertIn("cannot render", text)


class Attribution(unittest.TestCase):
    """A Codex session is either attributed by `--from` or honestly unrecorded."""

    def test_a_codex_environment_without_from_is_unrecorded(self) -> None:
        # What `codex sandbox` actually injects on Windows (probed 0.151.0):
        # the npm wrapper's variables and nothing that says "Codex is
        # driving". Guessing a label from that would be wrong; None is not.
        env = {
            "CODEX_HOME": r"C:\Users\x\.codex",
            "CODEX_MANAGED_BY_NPM": "1",
            "CODEX_MANAGED_PACKAGE_ROOT": r"C:\x\node_modules\@openai\codex",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ask_cmd._author(argparse.Namespace(author=None)))
            self.assertEqual(
                ask_cmd._author(argparse.Namespace(author="codex-desktop")), "codex-desktop"
            )
            os.environ["XO_AUTHOR"] = "gpt-5.6-sol"
            self.assertEqual(ask_cmd._author(argparse.Namespace(author=None)), "gpt-5.6-sol")

    def test_from_outranks_an_inherited_claude_marker(self) -> None:
        # The Windows sandbox passes the parent's CLAUDECODE straight
        # through (observed). `--from`, which the Codex skill always passes,
        # must win over it.
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}, clear=True):
            self.assertEqual(
                ask_cmd._author(argparse.Namespace(author="codex-cli")), "codex-cli"
            )


class SameVendor(ProjectCase):
    """From Codex, `ask codex` is a decision (--self-review), not a default."""

    def ask(self, *argv: str):
        return build_parser().parse_args(["ask", *argv])

    def test_codex_author_to_codex_recipient_is_refused(self) -> None:
        with mock.patch.dict(os.environ, {"XO_AUTHOR": ""}, clear=False):
            for author in ("codex-desktop", "codex-cli", "Codex/GPT-5"):
                with self.subTest(author):
                    with self.assertRaises(DispatchRefused) as caught:
                        ask_cmd.run(self.ask("codex", "--from", author, "--kind", "note"))
                    self.assertIn("--self-review", str(caught.exception))
                    self.assertIn("Nothing was recorded", str(caught.exception))
        self.assertFalse((self.project / "turns").exists() and any((self.project / "turns").iterdir()))

    def test_self_review_flag_lets_it_through_to_the_next_check(self) -> None:
        # Preflight continues past the vendor check; it fails later on the
        # missing prompt, which proves the guard itself stood down.
        args = self.ask("codex", "--from", "codex-desktop", "--self-review", "--kind", "note")
        self.assertTrue(args.self_review)
        with mock.patch.object(ask_cmd.sys.stdin, "isatty", return_value=True):
            with self.assertRaises(DispatchRefused) as caught:
                ask_cmd.run(args)
        self.assertNotIn("--self-review", str(caught.exception))

    def test_other_vendors_and_unrecorded_authors_are_not_guarded(self) -> None:
        for agent, author in (("claude", "claude-fable-5"), ("codex", "claude-fable-5"), ("codex", None)):
            with self.subTest(agent=agent, author=author):
                ask_cmd._refuse_same_vendor(agent, author, allowed=False)  # no raise
        env = {k: v for k, v in os.environ.items() if k not in ("XO_AUTHOR", "CLAUDECODE")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(ask_cmd._author(argparse.Namespace(author=None)))
            ask_cmd._refuse_same_vendor("codex", ask_cmd._author(argparse.Namespace(author=None)), False)

    def test_bare_default_mirrors_the_orchestrator(self) -> None:
        # Claude's default recipient is codex; Codex's is claude.
        self.assertEqual(ask_cmd.default_agent("claude-fable-5"), "codex")
        self.assertEqual(ask_cmd.default_agent("claude-code"), "codex")
        self.assertEqual(ask_cmd.default_agent(None), "codex")
        self.assertEqual(ask_cmd.default_agent("codex-desktop"), "claude")
        self.assertEqual(ask_cmd.default_agent("Codex/GPT-5"), "claude")
        # end to end: a bare `ask --from codex-desktop` resolves to claude and
        # gets past the vendor guard (it then fails on the missing prompt)
        args = self.ask("--from", "codex-desktop", "--kind", "note")
        self.assertIsNone(args.agent)
        with mock.patch.object(ask_cmd.sys.stdin, "isatty", return_value=True):
            with self.assertRaises(DispatchRefused) as caught:
                ask_cmd.run(args)
        self.assertEqual(args.agent, "claude")
        self.assertIn("no prompt", str(caught.exception))

    def test_a_configured_non_codex_default_is_left_alone(self) -> None:
        with mock.patch.object(ask_cmd.config, "defaults", return_value={"default_agent": "antigravity"}):
            self.assertEqual(ask_cmd.default_agent("codex-desktop"), "antigravity")
            self.assertEqual(ask_cmd.default_agent("claude-code"), "antigravity")

    def test_self_review_is_recorded_on_the_turn(self) -> None:
        # Finding 5: enforced but never recorded. Now a Turn field, in
        # meta.json and the ledger, so an authorised self-review and an
        # unattributed accident can be told apart later.
        from xo import meta
        self.assertIn("self_review", meta.FIELDS)
        self.assertIn("self_review", meta.ADDED_FIELDS)
        turn, turn_dir = self.make_pending(1, self_review=True)
        self.assertIs(meta.read(turn_dir).self_review, True)
        conn = db.connect(paths.ledger_path(self.project))
        try:
            self.assertEqual(db.get(conn, 1).self_review, 1)
        finally:
            conn.close()
        # a record from before the field reads as None, not False
        data = json.loads((turn_dir / "meta.json").read_text(encoding="utf-8"))
        del data["self_review"]
        (turn_dir / "meta.json").write_text(json.dumps(data), encoding="utf-8")
        self.assertIsNone(meta.read(turn_dir).self_review)

    def test_xo_author_env_counts_as_the_author(self) -> None:
        with mock.patch.dict(os.environ, {"XO_AUTHOR": "codex-cli"}):
            with self.assertRaises(DispatchRefused):
                ask_cmd.run(self.ask("codex", "--kind", "note"))


class PruneRaw(ProjectCase):
    """After a run, the waiter drops the adapter's declared noise from
    raw.jsonl; adapters without the hook keep every byte."""

    NOISY_SCRIPT = (
        "import sys, json, pathlib; d = pathlib.Path(sys.argv[1]); "
        "print(json.dumps({'type': 'thread.started', 'thread_id': 't'})); "
        "print(json.dumps({'type': 'noise', 'n': 1})); "
        "print(json.dumps({'type': 'noise', 'n': 2})); "
        "print('not json at all'); "
        "print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 5, 'output_tokens': 2}})); "
        "(d / 'response.md').write_text('pong', encoding='utf-8')"
    )

    def run_with(self, adapter) -> tuple[int, str]:
        _, turn_dir = self.make_pending(1)
        with mock.patch.dict(REGISTRY, {"fake": adapter}):
            with contextlib.redirect_stderr(io.StringIO()):
                code = waiter.run(self.project, turn_dir, 30)
        return code, (turn_dir / "raw.jsonl").read_text(encoding="utf-8")

    def test_declared_noise_is_dropped_and_fragments_survive(self) -> None:
        class Tidy(FakeAdapter):
            @staticmethod
            def keep_event(event: dict) -> bool:
                return event.get("type") != "noise"

        code, raw = self.run_with(Tidy(self.NOISY_SCRIPT))
        self.assertEqual(code, 0)
        self.assertNotIn('"noise"', raw)
        self.assertIn("thread.started", raw)
        self.assertIn("turn.completed", raw)
        self.assertIn("not json at all", raw)
        log = (self.project / "turns" / "0001-fake-note" / "xo.log").read_text(encoding="utf-8")
        self.assertIn("dropped 2 noise event(s)", log)

    def test_an_adapter_without_the_hook_keeps_everything(self) -> None:
        code, raw = self.run_with(FakeAdapter(self.NOISY_SCRIPT))
        self.assertEqual(code, 0)
        self.assertEqual(raw.count('"noise"'), 2)

    def test_prune_is_byte_faithful(self) -> None:
        # LF stays LF, undecodable bytes stay themselves, a trailing
        # fragment survives untouched (claude review of turn 9, finding 2).
        turn_dir = self.project / "turns" / "0001-fake-note"
        turn_dir.mkdir(parents=True)
        raw = turn_dir / "raw.jsonl"
        body = (b'{"type": "keep", "n": 1}\n'
                b'{"type": "noise"}\n'
                b'{"type": "keep", "bytes": "\xff\xfe"}\n'
                b'{"type": "keep", "n": 2}\n'
                b'{"type": "noise", "fragm')
        raw.write_bytes(body)

        class Tidy(FakeAdapter):
            @staticmethod
            def keep_event(event: dict) -> bool:
                return event.get("type") != "noise"

        waiter._prune_raw(turn_dir, Tidy())
        self.assertEqual(
            raw.read_bytes(),
            b'{"type": "keep", "n": 1}\n'
            b'{"type": "keep", "bytes": "\xff\xfe"}\n'
            b'{"type": "keep", "n": 2}\n'
            b'{"type": "noise", "fragm',
        )
        self.assertNotIn(b"\r\n", raw.read_bytes())

    def test_a_follow_tail_survives_the_prune(self) -> None:
        # Finding 1: the pump's byte cursor sat past the shrunken file and
        # the result line was never shown. Now a shrink replays the file
        # and emits only what was not shown before.
        from xo import tail_cmd

        turn_dir = self.project / "turns" / "0001-fake-note"
        turn_dir.mkdir(parents=True)
        raw = turn_dir / "raw.jsonl"
        raw.write_bytes(b'{"type": "a"}\n{"type": "noise"}\n{"type": "noise"}\n')
        shown: list[str] = []
        pump = tail_cmd._Pump(raw, None, follow=True)
        with mock.patch.object(tail_cmd, "_emit", side_effect=lambda line, follow: shown.append(line)):
            pump.pump()
            # the agent writes its last line and exits; the waiter prunes
            raw.write_bytes(b'{"type": "a"}\n{"type": "noise"}\n{"type": "noise"}\n{"type": "result"}\n')
            raw.write_bytes(b'{"type": "a"}\n{"type": "result"}\n')
            pump.pump()
            pump.pump()
        self.assertEqual(shown, ["[a]", "[noise]", "[noise]", "[result]"])

    def test_prune_leaves_no_temp_file_and_is_idempotent(self) -> None:
        class Tidy(FakeAdapter):
            @staticmethod
            def keep_event(event: dict) -> bool:
                return event.get("type") != "noise"

        self.run_with(Tidy(self.NOISY_SCRIPT))
        turn_dir = self.project / "turns" / "0001-fake-note"
        self.assertFalse((turn_dir / "raw.jsonl.pruning").exists())
        before = (turn_dir / "raw.jsonl").read_text(encoding="utf-8")
        waiter._prune_raw(turn_dir, Tidy(self.NOISY_SCRIPT))
        self.assertEqual((turn_dir / "raw.jsonl").read_text(encoding="utf-8"), before)


class Recursion(ProjectCase):
    """A recipient never dispatches: the waiter stamps the turn id into the
    agent's environment and `xo ask` refuses when it finds it."""

    def test_the_suite_itself_runs_scrubbed(self) -> None:
        # tests/__init__.py pops the marker so a reviewer running this suite
        # from inside a dispatch does not see every ask refused.
        self.assertNotIn(ask_cmd.DISPATCHED_TURN_VAR, os.environ)

    def test_ask_inside_a_dispatch_is_refused_before_anything_is_recorded(self) -> None:
        args = build_parser().parse_args(["ask", "codex", "--kind", "note"])
        turns = self.project / "turns"
        before = sorted(turns.iterdir()) if turns.is_dir() else []
        with mock.patch.dict(os.environ, {ask_cmd.DISPATCHED_TURN_VAR: "7"}):
            with self.assertRaises(DispatchRefused) as caught:
                ask_cmd.run(args)
        self.assertIn("inside xo turn 7", str(caught.exception))
        self.assertIn("Nothing was recorded", str(caught.exception))
        # The refusal is read by a model. It must not explain the workaround.
        self.assertNotIn("nset", str(caught.exception))
        after = sorted(turns.iterdir()) if turns.is_dir() else []
        self.assertEqual(before, after)

    def test_an_empty_marker_does_not_refuse(self) -> None:
        with mock.patch.dict(os.environ, {ask_cmd.DISPATCHED_TURN_VAR: ""}):
            ask_cmd._refuse_if_dispatched()  # no raise

    def _launch_env(self, adapter) -> dict:
        _, turn_dir = self.make_pending(3)
        seen: list = []
        real_launch = waiter.spawn.launch

        def spying_launch(argv, cwd, td, stdin_path, env=None):
            seen.append(env)
            return real_launch(argv, cwd, td, stdin_path, env=env)

        with mock.patch.dict(REGISTRY, {"fake": adapter}):
            with mock.patch.object(waiter.spawn, "launch", side_effect=spying_launch):
                with contextlib.redirect_stderr(io.StringIO()):
                    code = waiter.run(self.project, turn_dir, 30)
        self.assertEqual(code, 0)
        [env] = seen
        return env

    def test_the_waiter_stamps_the_turn_id_into_the_agent_environment(self) -> None:
        env = self._launch_env(FakeAdapter(RESPONSE_SCRIPT))
        self.assertEqual(env.get(ask_cmd.DISPATCHED_TURN_VAR), "3")
        # The rest of the environment still rides through unchanged.
        self.assertEqual(env.get("XO_HOME"), os.environ["XO_HOME"])

    def test_an_adapter_env_hook_is_stamped_too(self) -> None:
        class Scrubbing(FakeAdapter):
            @staticmethod
            def launch_env() -> dict:
                return {"KEEP_ME": "1", "SYSTEMROOT": os.environ.get("SYSTEMROOT", "")}

        env = self._launch_env(Scrubbing(RESPONSE_SCRIPT))
        self.assertEqual(env.get(ask_cmd.DISPATCHED_TURN_VAR), "3")
        self.assertEqual(env.get("KEEP_ME"), "1")

    def test_a_recipient_running_xo_ask_is_refused_end_to_end(self) -> None:
        # The agent IS an `xo ask`, run in the dispatched process with the
        # environment the waiter gave it (the CLI's own entry point is
        # exercised elsewhere; what matters here is that the marker arrives
        # in the child and the guard fires on it). The recorded turn fails
        # with the refusal in stderr, and no second turn exists.
        script = (
            f"import sys; sys.path.insert(0, {str(REPO)!r}); "
            "from xo import ask_cmd; from xo.__main__ import build_parser; "
            "ask_cmd.run(build_parser().parse_args(['ask', 'codex', '--kind', 'note']))"
        )
        _, turn_dir = self.make_pending(1)
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter(script)}):
            with contextlib.redirect_stderr(io.StringIO()):
                code = waiter.run(self.project, turn_dir, 60)
        self.assertNotEqual(code, 0)
        stderr = (turn_dir / "stderr.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn("inside xo turn 1", stderr)
        self.assertIn("a recipient does not dispatch", stderr)
        self.assertEqual(
            [p.name for p in sorted((self.project / "turns").iterdir())], [turn_dir.name]
        )


if __name__ == "__main__":
    unittest.main()
