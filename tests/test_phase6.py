"""Phase 6 tests: roles, templates, ctx, and the claude adapter. Spend nothing.

Claude adapter fixtures reproduce shapes captured from real claude 2.1.220
runs during the Phase 6 verification probes. Live acceptance is run by hand.

Run: python -m unittest discover -s tests -t . -v
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from xo import ask_cmd, ctx_cmd, db, meta, paths, roles  # noqa: E402
from xo.adapters import REGISTRY, claude  # noqa: E402
from xo.adapters.base import DispatchRefused, Spec  # noqa: E402
from xo.adapters import codex  # noqa: E402

from .test_phase2 import RESPONSE_SCRIPT, FakeAdapter, make_args  # noqa: E402
from .test_phase4 import ProjectCase  # noqa: E402

CLAUDE_RESULT_OK = {
    "type": "result",
    "subtype": "success",
    "is_error": False,
    "result": "pong",
    "session_id": "886e02e8-c78d-4303-b9ea-2f2851f3d4c6",
    "permission_denials": [],
    "usage": {
        "input_tokens": 2,
        "cache_creation_input_tokens": 9399,
        "cache_read_input_tokens": 24296,
        "output_tokens": 4,
    },
}


def write_role(directory: Path, name: str, text: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.md").write_text(text, encoding="utf-8")


class RoleParsing(ProjectCase):
    def roles_dir(self) -> Path:
        return paths.roles_dir()

    def test_frontmatter_and_preamble(self) -> None:
        write_role(
            self.roles_dir(),
            "t-rev",
            "---\nsandbox: read-only\nprofile: xo-reviewer\n"
            "model: gemini-3.1-pro-high\neffort: high\n---\nBe adversarial.\n",
        )
        role = roles.load("t-rev")
        self.assertEqual(role.sandbox, "read-only")
        self.assertEqual(role.profile, "xo-reviewer")
        self.assertEqual(role.model, "gemini-3.1-pro-high")
        self.assertEqual(role.effort, "high")
        self.assertEqual(role.preamble, "Be adversarial.")

    def test_no_frontmatter_is_pure_preamble(self) -> None:
        write_role(self.roles_dir(), "t-plain", "Just a preamble.\n")
        role = roles.load("t-plain")
        self.assertIsNone(role.sandbox)
        self.assertEqual(role.preamble, "Just a preamble.")

    def test_unknown_key_is_refused(self) -> None:
        write_role(self.roles_dir(), "t-bad", "---\nmodle: x\n---\nText.\n")
        with self.assertRaises(roles.RoleError):
            roles.load("t-bad")

    def test_bad_sandbox_and_effort_are_refused(self) -> None:
        write_role(self.roles_dir(), "t-sb", "---\nsandbox: yolo\n---\nText.\n")
        with self.assertRaises(roles.RoleError):
            roles.load("t-sb")
        write_role(self.roles_dir(), "t-ef", "---\neffort: max\n---\nText.\n")
        with self.assertRaises(roles.RoleError):
            roles.load("t-ef")

    def test_unclosed_frontmatter_and_empty_preamble_are_refused(self) -> None:
        write_role(self.roles_dir(), "t-open", "---\nsandbox: read-only\nText.\n")
        with self.assertRaises(roles.RoleError):
            roles.load("t-open")
        write_role(self.roles_dir(), "t-empty", "---\nsandbox: read-only\n---\n")
        with self.assertRaises(roles.RoleError):
            roles.load("t-empty")

    def test_missing_role_and_hostile_name_are_refused(self) -> None:
        with self.assertRaises(roles.RoleError):
            roles.load("t-nope")
        with self.assertRaises(ValueError):
            roles.load("../evil")

    def test_bom_does_not_silently_disarm_the_frontmatter(self) -> None:
        """Review finding: a BOM before '---' made the whole header parse
        as preamble, silently dropping the sandbox key."""
        target = self.roles_dir() / "t-bom.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(
            b"\xef\xbb\xbf---\nsandbox: read-only\n---\nText.\n"
        )
        role = roles.load("t-bom")
        self.assertEqual(role.sandbox, "read-only")

    def test_duplicate_and_empty_keys_are_refused(self) -> None:
        write_role(
            self.roles_dir(), "t-dup",
            "---\nsandbox: read-only\nsandbox: danger-full-access\n---\nT.\n",
        )
        with self.assertRaises(roles.RoleError):
            roles.load("t-dup")
        write_role(self.roles_dir(), "t-emptyv", "---\nsandbox:\n---\nT.\n")
        with self.assertRaises(roles.RoleError):
            roles.load("t-emptyv")

    def test_shipped_roles_parse(self) -> None:
        for name in ("reviewer", "executor", "admin"):
            role = roles.load(name)
            self.assertTrue(role.preamble)
            self.assertIsNotNone(role.sandbox)


class ProfiledFake(FakeAdapter):
    """A fake with a profile mechanism, so role.profile applies."""

    def __init__(self, script: str, profile_root: Path):
        super().__init__(script)
        self.profile_root = profile_root

    def profile_path(self, name: str) -> Path:
        return self.profile_root / f"{name}.toml"


class ModelFake(FakeAdapter):
    TAKES_MODEL = True
    USES_ROLE_MODEL = True


class FlagModelOnlyFake(FakeAdapter):
    """Takes --model but never a role's model key (the claude posture)."""

    TAKES_MODEL = True


class RoleDispatch(ProjectCase):
    def dispatch(self, adapter, **over):
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(prompt_file=str(prompt_path), **over)
        if not hasattr(args, "role"):
            args.role = None
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"fake": adapter}):
            with contextlib.redirect_stdout(out):
                code = ask_cmd.run(args)
        return code, out.getvalue()

    def make_ask_args(self, **over):
        base = dict(role=None, model=None, effort=None, template=False,
                    sandbox=None)
        base.update(over)
        return base

    def test_role_supplies_sandbox_profile_and_preamble(self) -> None:
        profiles = Path(self._tmp.name) / "profiles"
        profiles.mkdir()
        (profiles / "xo-reviewer.toml").write_text("# p", encoding="utf-8")
        write_role(
            paths.roles_dir(),
            "t-rev",
            "---\nsandbox: workspace-write\nprofile: xo-reviewer\n---\nROLE-PREAMBLE\n",
        )
        code, _ = self.dispatch(
            ProfiledFake(RESPONSE_SCRIPT, profiles),
            **self.make_ask_args(role="t-rev"),
        )
        self.assertEqual(code, 0)
        row = self.row(1)
        self.assertEqual(row.role, "t-rev")
        self.assertEqual(row.sandbox, "workspace-write")
        self.assertEqual(row.profile, "xo-reviewer")
        turn_dir = meta.resolve_turn_dir(self.project, row)
        recorded = (turn_dir / "prompt.md").read_text(encoding="utf-8")
        self.assertTrue(recorded.startswith("ROLE-PREAMBLE"))
        self.assertIn("Say only the word pong.", recorded)

    def test_explicit_flags_beat_role_values(self) -> None:
        write_role(
            paths.roles_dir(), "t-rev2", "---\nsandbox: workspace-write\n---\nP.\n"
        )
        code, _ = self.dispatch(
            FakeAdapter(RESPONSE_SCRIPT),
            **self.make_ask_args(role="t-rev2", sandbox="read-only"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.row(1).sandbox, "read-only")

    def test_role_model_applies_only_to_model_taking_agents(self) -> None:
        write_role(
            paths.roles_dir(), "t-m", "---\nmodel: fake-model-1\neffort: low\n---\nP.\n"
        )
        code, _ = self.dispatch(
            ModelFake(RESPONSE_SCRIPT), **self.make_ask_args(role="t-m")
        )
        self.assertEqual(code, 0)
        row = self.row(1)
        self.assertEqual((row.model, row.effort), ("fake-model-1", "low"))

        code, _ = self.dispatch(
            FakeAdapter(RESPONSE_SCRIPT), **self.make_ask_args(role="t-m")
        )
        self.assertEqual(code, 0)
        row2 = self.row(2)
        self.assertEqual((row2.model, row2.effort), (None, None))

    def test_role_model_never_leaks_to_flag_model_agents(self) -> None:
        """Live regression: the reviewer role's agy model id reached a
        claude dispatch and failed the run. Role model keys are agy's;
        flag-model agents get a model only from an explicit --model."""
        write_role(
            paths.roles_dir(), "t-leak", "---\nmodel: gemini-x\n---\nP.\n"
        )
        code, _ = self.dispatch(
            FlagModelOnlyFake(RESPONSE_SCRIPT), **self.make_ask_args(role="t-leak")
        )
        self.assertEqual(code, 0)
        self.assertIsNone(self.row(1).model)
        # The explicit flag still works for such agents.
        code, _ = self.dispatch(
            FlagModelOnlyFake(RESPONSE_SCRIPT),
            **self.make_ask_args(model="chosen-model"),
        )
        self.assertEqual(code, 0)
        self.assertEqual(self.row(2).model, "chosen-model")

    def test_operator_model_flag_refused_for_non_model_agents(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(
                FakeAdapter(RESPONSE_SCRIPT), **self.make_ask_args(model="x")
            )

    def test_missing_role_is_refused_before_any_state(self) -> None:
        with self.assertRaises(DispatchRefused):
            self.dispatch(
                FakeAdapter(RESPONSE_SCRIPT), **self.make_ask_args(role="t-ghost")
            )
        self.assertIsNone(self.row(1))

    def test_template_flag_renders_and_dispatches_nothing(self) -> None:
        args = make_args(**self.make_ask_args(template=True), kind="review_request")
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter()}):
            with contextlib.redirect_stdout(out):
                code = ask_cmd.run(args)
        self.assertEqual(code, 0)
        rendered = Path(out.getvalue().strip())
        try:
            self.assertTrue(rendered.is_file())
            self.assertIn("## Goal", rendered.read_text(encoding="utf-8"))
        finally:
            rendered.unlink(missing_ok=True)
        self.assertIsNone(self.row(1))  # nothing dispatched


class Ctx(ProjectCase):
    def _git(self, repo: Path, *argv: str) -> str:
        out = subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *argv],
            capture_output=True, text=True, cwd=repo, check=True,
        )
        return out.stdout.strip()

    def test_ctx_is_parent_response_plus_diff(self) -> None:
        repo = Path(self._tmp.name) / "repo"
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "c1")
        sha1 = self._git(repo, "rev-parse", "HEAD")
        (repo / "a.txt").write_text("two\n", encoding="utf-8")
        self._git(repo, "commit", "-aqm", "c2")
        sha2 = self._git(repo, "rev-parse", "HEAD")

        parent, parent_dir = self.make_pending(
            turn_id=1, work_dir=str(repo), sha=sha1
        )
        parent.status = "done"
        meta.write(parent_dir, parent)
        (parent_dir / "response.md").write_text(
            "PARENT-FINDINGS", encoding="utf-8"
        )
        child, _ = self.make_pending(
            turn_id=2, kind="rebuttal", work_dir=str(repo),
            sha=sha2, parent_id=1, parent_sha=sha1,
        )
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, parent)
            db.upsert(conn, child)
        finally:
            conn.close()

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ctx_cmd.run(argparse.Namespace(id=2, depth=1))
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("PARENT-FINDINGS", text)
        self.assertIn(f"## diff {sha1}..{sha2}", text)
        self.assertIn("-one", text)
        self.assertIn("+two", text)

    def test_hostile_shas_never_reach_git(self) -> None:
        """Review finding: a crafted sha like --output=... would become a
        git option and write files. Only 40-hex ids reach the command."""
        parent, parent_dir = self.make_pending(
            turn_id=1, sha="a" * 40, work_dir=str(self.project)
        )
        (parent_dir / "response.md").write_text("R", encoding="utf-8")
        evil = str(Path(self._tmp.name) / "owned.txt")
        child, _ = self.make_pending(
            turn_id=2, kind="rebuttal", parent_id=1,
            parent_sha=f"--output={evil}", sha="beef" * 10,
            work_dir=str(self.project),
        )
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, child)
        finally:
            conn.close()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ctx_cmd.run(argparse.Namespace(id=2, depth=1))
        self.assertEqual(code, 1)
        self.assertIn("not valid commit ids", out.getvalue())
        self.assertFalse(Path(evil).exists())

    def test_child_recorded_parent_sha_is_the_base(self) -> None:
        """Review finding: the child's parent_sha is the recorded base;
        the parent row's sha is only a fallback."""
        repo = Path(self._tmp.name) / "repo2"
        repo.mkdir()
        self._git(repo, "init", "-q")
        (repo / "b.txt").write_text("x\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-qm", "c1")
        sha1 = self._git(repo, "rev-parse", "HEAD")
        (repo / "b.txt").write_text("y\n", encoding="utf-8")
        self._git(repo, "commit", "-aqm", "c2")
        sha2 = self._git(repo, "rev-parse", "HEAD")

        parent, parent_dir = self.make_pending(
            turn_id=1, work_dir=str(repo), sha=None  # parent row lost its sha
        )
        (parent_dir / "response.md").write_text("R", encoding="utf-8")
        child, _ = self.make_pending(
            turn_id=2, kind="rebuttal", parent_id=1,
            parent_sha=sha1, sha=sha2, work_dir=str(repo),
        )
        conn = db.connect(paths.ledger_path(self.project))
        try:
            db.upsert(conn, parent)
            db.upsert(conn, child)
        finally:
            conn.close()
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ctx_cmd.run(argparse.Namespace(id=2, depth=1))
        self.assertEqual(code, 0)
        self.assertIn(f"## diff {sha1}..{sha2}", out.getvalue())
        self.assertIn("+y", out.getvalue())

    def test_missing_parent_response_fails_the_assembly(self) -> None:
        """Review finding: context without the parent's findings must exit
        nonzero, not hand a hole to the next dispatch."""
        self.make_pending(turn_id=1, sha="a" * 40, work_dir=str(self.project))
        self.make_pending(
            turn_id=2, kind="rebuttal", parent_id=1,
            parent_sha="a" * 40, sha="a" * 40, work_dir=str(self.project),
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = ctx_cmd.run(argparse.Namespace(id=2, depth=1))
        self.assertEqual(code, 1)
        self.assertIn("no readable response.md", out.getvalue())

    def test_ctx_without_parent_is_an_error(self) -> None:
        self.make_pending(turn_id=1)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = ctx_cmd.run(argparse.Namespace(id=1, depth=1))
        self.assertEqual(code, 1)
        self.assertIn("no parent", err.getvalue())


class DefaultAgent(ProjectCase):
    def test_config_default_agent_is_consumed(self) -> None:
        """Review finding: default_agent was validated then never used."""
        paths.config_path().write_text(
            json.dumps({"default_agent": "fake"}), encoding="utf-8"
        )
        prompt_path = Path(self._tmp.name) / "p.md"
        prompt_path.write_text("Say only the word pong.", encoding="utf-8")
        args = make_args(agent=None, prompt_file=str(prompt_path))
        out = io.StringIO()
        with mock.patch.dict(REGISTRY, {"fake": FakeAdapter(RESPONSE_SCRIPT)}):
            with contextlib.redirect_stdout(out):
                code = ask_cmd.run(args)
        self.assertEqual(code, 0)
        self.assertEqual(self.row(1).agent, "fake")


class ClaudeBuildCommand(unittest.TestCase):
    def spec(self, **over) -> Spec:
        base = dict(
            agent="claude", kind="note", sandbox="read-only",
            work_dir=Path(r"C:\work"), timeout=900,
            prompt_path=Path(r"C:\t\prompt.md"), turn_dir=Path(r"C:\t"),
        )
        base.update(over)
        return Spec(**base)

    def test_trail_adds_dir_read_only(self) -> None:
        bin_ = Path(r"C:\bin\claude.CMD")
        self.assertNotIn("--add-dir", claude.build_command(self.spec(), bin_))
        argv = claude.build_command(self.spec(trail_dir=Path(r"C:\t\turns")), bin_)
        self.assertEqual(argv[argv.index("--add-dir") + 1], r"C:\t\turns")
        with self.assertRaises(DispatchRefused):
            claude.build_command(
                self.spec(trail_dir=Path(r"C:\t"), sandbox="workspace-write"), bin_
            )

    def test_allow_cmds_keep_bash_but_only_listed(self) -> None:
        bin_ = Path(r"C:\bin\claude.CMD")
        argv = claude.build_command(self.spec(allow_cmds=["git diff:*"]), bin_)
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], "Write,Edit,NotebookEdit")
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Bash(git diff:*)")
        argv = claude.build_command(
            self.spec(sandbox="workspace-write", allow_cmds=["a:*", "b"]), bin_)
        self.assertNotIn("--disallowedTools", argv)
        self.assertEqual(argv[argv.index("--allowedTools") + 1], "Bash(a:*),Bash(b)")
        self.assertNotIn("--allowedTools", claude.build_command(self.spec(), bin_))

    def test_streams_events_in_print_mode(self) -> None:
        argv = claude.build_command(self.spec(), Path(r"C:\bin\claude.CMD"))
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json")
        self.assertIn("--verbose", argv)  # stream-json in -p mode requires it
        self.assertEqual(argv[argv.index("--thinking-display") + 1], "summarized")
        self.assertIn("--forward-subagent-text", argv)
        self.assertNotIn("--include-partial-messages", argv)

    def test_read_only_removes_the_crash_surface(self) -> None:
        argv = claude.build_command(self.spec(), Path(r"C:\bin\claude.CMD"))
        self.assertIn("--disallowedTools", argv)
        self.assertIn("Bash,Write,Edit,NotebookEdit", argv)
        self.assertIn("--no-session-persistence", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)

    def test_operator_mcp_servers_never_ride_into_a_dispatch(self) -> None:
        # Probed live 2.1.259: --strict-mcp-config with no --mcp-config
        # gives the recipient zero MCP servers (was 12 servers / 359 tools
        # inherited). Every sandbox: the sandbox governs the tree, not the
        # operator's connectors.
        for sandbox in ("read-only", "workspace-write"):
            argv = claude.build_command(self.spec(sandbox=sandbox), Path(r"C:\a.CMD"))
            self.assertIn("--strict-mcp-config", argv, sandbox)
            self.assertNotIn("--mcp-config", argv, sandbox)

    def test_workspace_write_uses_accept_edits_without_bash(self) -> None:
        argv = claude.build_command(
            self.spec(sandbox="workspace-write"), Path(r"C:\a.CMD")
        )
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "acceptEdits")
        self.assertEqual(argv[argv.index("--disallowedTools") + 1], "Bash")

    def test_danger_full_access_is_refused(self) -> None:
        with self.assertRaises(DispatchRefused):
            claude.build_command(
                self.spec(sandbox="danger-full-access"), Path(r"C:\a.CMD")
            )

    def test_profile_refused_model_and_effort_applied(self) -> None:
        with self.assertRaises(DispatchRefused):
            claude.build_command(self.spec(profile="x"), Path(r"C:\a.CMD"))
        argv = claude.build_command(
            self.spec(model="opus", effort="high"), Path(r"C:\a.CMD")
        )
        self.assertEqual(argv[argv.index("--model") + 1], "opus")
        self.assertEqual(argv[argv.index("--effort") + 1], "high")

    def test_codex_passes_model_and_effort_as_flags(self) -> None:
        """Codex refused these until `-m` / `-c model_reasoning_effort` were
        probed to override the profile (0.156.1, 2026-10-09)."""
        spec = Spec(
            agent="codex", kind="note", sandbox="read-only",
            work_dir=Path(r"C:\w"), timeout=9,
            prompt_path=Path(r"C:\t\p.md"), turn_dir=Path(r"C:\t"),
            model="gpt-6-sol", effort="low",
        )
        argv = codex.build_command(spec, Path(r"C:\bin\codex.CMD"))
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-sol")
        self.assertEqual(argv[argv.index("-c") + 1], 'model_reasoning_effort="low"')


class ClaudeParseResult(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.turn_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def raw(self, *objects) -> None:
        lines = [json.dumps(o) if isinstance(o, dict) else o for o in objects]
        (self.turn_dir / "raw.jsonl").write_text(
            "\n".join(lines) + "\n", encoding="utf-8"
        )

    def test_success_sums_submitted_tokens_and_writes_response(self) -> None:
        self.raw(CLAUDE_RESULT_OK)
        result = claude.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertEqual(result.session_id, CLAUDE_RESULT_OK["session_id"])
        self.assertEqual(result.input_tokens, 2 + 9399 + 24296)
        self.assertEqual(result.output_tokens, 4)
        self.assertEqual(
            (self.turn_dir / "response.md").read_text(encoding="utf-8"), "pong"
        )

    def test_cache_reads_are_recorded_as_cached_input(self) -> None:
        """`cache_read_input_tokens` is one of the three components summed
        into the submitted total -- and is kept on its own, so the record
        can say how much of that total was cache rather than fresh input.
        Cache CREATION is not cached input: it was read fresh."""
        self.raw(CLAUDE_RESULT_OK)
        result = claude.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertEqual(result.input_tokens, 2 + 9399 + 24296)
        self.assertEqual(result.cached_input_tokens, 24296)
        # fresh = total - cached: the input and the cache WRITE
        self.assertEqual(result.input_tokens - result.cached_input_tokens, 2 + 9399)

    def test_no_cache_read_reported_is_none_not_zero(self) -> None:
        usage = {"input_tokens": 2, "cache_creation_input_tokens": 9399, "output_tokens": 4}
        self.raw(dict(CLAUDE_RESULT_OK, usage=usage))
        result = claude.parse_result(self.turn_dir)
        self.assertIsNone(result.error)
        self.assertEqual(result.input_tokens, 9401)
        self.assertIsNone(result.cached_input_tokens)

    def test_malformed_usage_nulls_the_cached_count_too(self) -> None:
        bad = dict(CLAUDE_RESULT_OK)
        bad["usage"] = dict(CLAUDE_RESULT_OK["usage"], cache_read_input_tokens="24296")
        self.raw(bad)
        result = claude.parse_result(self.turn_dir)
        self.assertIn("malformed", result.error)
        self.assertIsNone(result.input_tokens)
        self.assertIsNone(result.cached_input_tokens)

    def test_the_result_line_omits_fresh_when_no_cache_read_is_reported(self) -> None:
        no_cache = dict(CLAUDE_RESULT_OK, usage={"input_tokens": 33697, "output_tokens": 4})
        self.assertIn(
            "(tokens in/out: 33697/4", claude.format_event(no_cache)
        )
        junk = dict(CLAUDE_RESULT_OK, usage={
            "input_tokens": 33697, "cache_read_input_tokens": "9", "output_tokens": 4})
        self.assertIn("(tokens in/out: 33697/4", claude.format_event(junk))

    def test_error_and_empty_and_multiple_are_failed(self) -> None:
        bad = dict(CLAUDE_RESULT_OK, is_error=True, subtype="error", result="boom")
        self.raw(bad)
        self.assertIn("boom", claude.parse_result(self.turn_dir).error)

        self.raw(dict(CLAUDE_RESULT_OK, result=""))
        self.assertIn("empty response", claude.parse_result(self.turn_dir).error)

        self.raw(CLAUDE_RESULT_OK, CLAUDE_RESULT_OK)
        self.assertIn("2 result objects", claude.parse_result(self.turn_dir).error)

    def test_malformed_usage_is_failed(self) -> None:
        bad = dict(CLAUDE_RESULT_OK)
        bad["usage"] = dict(CLAUDE_RESULT_OK["usage"], output_tokens={"x": 1})
        self.raw(bad)
        result = claude.parse_result(self.turn_dir)
        self.assertIn("malformed", result.error)
        self.assertIsNone(result.input_tokens)

    def test_missing_result_is_an_error(self) -> None:
        self.raw({"type": "other"})
        self.assertIn("no result object", claude.parse_result(self.turn_dir).error)

    def test_out_of_range_token_integers_are_malformed(self) -> None:
        """Review finding: SQLite integers are signed 64-bit; a bignum or
        a negative would split meta.json from the ledger at bind time."""
        from xo.adapters.base import clean_int

        for bad in (-1, 2**63, 10**100):
            self.assertEqual(clean_int(bad), (None, False))
        self.assertEqual(clean_int(2**63 - 1), (2**63 - 1, True))

        big = dict(CLAUDE_RESULT_OK)
        big["usage"] = dict(
            CLAUDE_RESULT_OK["usage"],
            input_tokens=2**63 - 1,
            cache_creation_input_tokens=2**63 - 1,
            cache_read_input_tokens=0,
        )
        self.raw(big)
        result = claude.parse_result(self.turn_dir)
        self.assertIn("malformed", result.error)  # valid parts, invalid sum


class ClaudeStreamParse(unittest.TestCase):
    """A stream-json run is the old json run with progress lines in front:
    parse_result must read the one result object and ignore the rest."""

    def test_progress_events_before_the_result_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            turn_dir = Path(tmp)
            events = [
                {"type": "system", "subtype": "init", "session_id": CLAUDE_RESULT_OK["session_id"]},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "thinking"}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}},
                CLAUDE_RESULT_OK,
            ]
            (turn_dir / "raw.jsonl").write_text(
                "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8"
            )
            result = claude.parse_result(turn_dir)
            self.assertIsNone(result.error)
            self.assertEqual(result.session_id, CLAUDE_RESULT_OK["session_id"])
            self.assertEqual((turn_dir / "response.md").read_text(encoding="utf-8"), "pong")


CLAUDE_INIT_OK = {
    "type": "system",
    "subtype": "init",
    "cwd": r"C:\dev\repos\xo",
    "session_id": "886e02e8-c78d-4303-b9ea-2f2851f3d4c6",
    "tools": ["Read", "Glob", "Grep"],
    "model": "claude-opus-5",
    "permissionMode": "default",
    "apiKeySource": "none",
}


class ClaudeEarlyModel(unittest.TestCase):
    """The model that answered is known from the stream's first event --
    which is what lets a timed-out, failed, or orphaned turn record it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.turn_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def raw(self, text: str) -> None:
        (self.turn_dir / "raw.jsonl").write_text(text, encoding="utf-8")

    def lines(self, *objects) -> str:
        return "".join(
            (json.dumps(o) if isinstance(o, dict) else o) + "\n" for o in objects
        )

    def test_model_from_init_reads_a_real_init_event(self) -> None:
        self.assertEqual(claude.model_from_init(CLAUDE_INIT_OK), "claude-opus-5")

    def test_model_from_init_refuses_junk(self) -> None:
        self.assertIsNone(claude.model_from_init({}))
        self.assertIsNone(claude.model_from_init(dict(CLAUDE_INIT_OK, model="")))
        self.assertIsNone(claude.model_from_init(dict(CLAUDE_INIT_OK, model="   ")))
        self.assertIsNone(claude.model_from_init(dict(CLAUDE_INIT_OK, model=True)))
        self.assertIsNone(claude.model_from_init(dict(CLAUDE_INIT_OK, model=7)))
        self.assertIsNone(claude.model_from_init(dict(CLAUDE_INIT_OK, model=["a"])))
        self.assertIsNone(claude.model_from_init(dict(CLAUDE_INIT_OK, model=None)))
        self.assertIsNone(claude.model_from_init("not an event"))
        self.assertIsNone(claude.model_from_init(None))

    def test_first_line_init(self) -> None:
        self.raw(self.lines(CLAUDE_INIT_OK, CLAUDE_RESULT_OK))
        self.assertEqual(claude.early_model(self.turn_dir), "claude-opus-5")

    def test_init_after_a_rate_limit_heartbeat(self) -> None:
        self.raw(
            self.lines(
                {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}},
                CLAUDE_INIT_OK,
            )
        )
        self.assertEqual(claude.early_model(self.turn_dir), "claude-opus-5")

    def test_no_init_event(self) -> None:
        self.raw(self.lines(CLAUDE_RESULT_OK, {"type": "system", "subtype": "compact"}))
        self.assertIsNone(claude.early_model(self.turn_dir))

    def test_missing_file(self) -> None:
        self.assertIsNone(claude.early_model(self.turn_dir))
        self.assertIsNone(claude.early_model(self.turn_dir / "nope"))

    def test_truncated_last_line(self) -> None:
        """A killed run ends mid-line; the head can be cut mid-line too.
        A fragment is skipped, never parsed into a bogus model."""
        cut = json.dumps(CLAUDE_INIT_OK)[:40]
        self.raw(self.lines({"type": "rate_limit_event"}) + cut)
        self.assertIsNone(claude.early_model(self.turn_dir))
        # ...and a fragment BEFORE a whole init event does not hide it.
        self.raw('{"type": "sys\n' + self.lines(CLAUDE_INIT_OK))
        self.assertEqual(claude.early_model(self.turn_dir), "claude-opus-5")

    def test_an_init_event_that_names_no_model(self) -> None:
        stripped = dict(CLAUDE_INIT_OK)
        del stripped["model"]
        self.raw(self.lines(stripped, CLAUDE_INIT_OK))
        # The FIRST init decides; a later one is not a second chance.
        self.assertIsNone(claude.early_model(self.turn_dir))


class ClaudeEnvAndFormat(unittest.TestCase):
    def test_launch_env_scrubs_claude_vars_only(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"CLAUDECODE": "1", "CLAUDE_CODE_X": "y", "KEEP_ME": "z"},
        ):
            env = claude.launch_env()
        self.assertNotIn("CLAUDECODE", env)
        self.assertNotIn("CLAUDE_CODE_X", env)
        self.assertEqual(env.get("KEEP_ME"), "z")

    def test_credential_bearing_claude_vars_survive_the_scrub(self) -> None:
        """Review finding: an automated environment whose only auth is
        CLAUDE_CODE_OAUTH_TOKEN must not lose it."""
        with mock.patch.dict(
            os.environ,
            {"CLAUDE_CODE_OAUTH_TOKEN": "tok", "CLAUDE_CONFIG_DIR": "d",
             "CLAUDECODE": "1"},
        ):
            env = claude.launch_env()
        self.assertEqual(env.get("CLAUDE_CODE_OAUTH_TOKEN"), "tok")
        self.assertEqual(env.get("CLAUDE_CONFIG_DIR"), "d")
        self.assertNotIn("CLAUDECODE", env)

    def test_warnings_flag_reachable_hook_configs(self) -> None:
        """Probed live: settings hooks execute during headless dispatches;
        xo warns whenever a dispatch will run with hooks configured."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            user = base / "usercfg"
            (user).mkdir()
            work = base / "proj" / ".claude"
            work.mkdir(parents=True)
            with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(user)}):
                # nothing configured -> silent
                self.assertEqual(claude.warnings(base / "proj"), [])
                # a project hook -> warned
                (work / "settings.json").write_text(
                    json.dumps({"hooks": {"UserPromptSubmit": []}}),
                    encoding="utf-8",
                )
                warned = claude.warnings(base / "proj")
                self.assertEqual(len(warned), 1)
                self.assertIn("settings.json", warned[0])
                # disableAllHooks in the same file -> silent again
                (work / "settings.json").write_text(
                    json.dumps(
                        {"hooks": {"UserPromptSubmit": []}, "disableAllHooks": True}
                    ),
                    encoding="utf-8",
                )
                self.assertEqual(claude.warnings(base / "proj"), [])
                # a user-level hook is also caught
                (user / "settings.json").write_text(
                    json.dumps({"hooks": {"Stop": []}}), encoding="utf-8"
                )
                self.assertEqual(len(claude.warnings(base / "proj")), 1)

    def test_format_event(self) -> None:
        line = claude.format_event(CLAUDE_RESULT_OK)
        self.assertIn("result success", line)
        # submitted = input + cache writes + reads, with the fresh part
        # (submitted - cache reads) spelled out so a big number is not
        # mistaken for a big spend
        self.assertIn("33697 (9401 fresh)/4", line)
        self.assertIsNone(claude.format_event({"no": "type"}))
        self.assertEqual(claude.format_event({"type": "assistant"}), "[assistant]")

    def test_format_stream_events(self) -> None:
        # Shapes per the CLI's stream-json contract (system/init, assistant,
        # user tool_result, result); verified live -- see the adapter stamp.
        init = {"type": "system", "subtype": "init", "session_id": "s-1",
                "model": "claude-opus-5", "tools": ["Read", "Glob", "Grep"]}
        self.assertEqual(claude.format_event(init), "session s-1  (model claude-opus-5, 3 tools)")
        said = {"type": "assistant", "message": {"content": [
            {"type": "text", "text": "Looking at   the\n adapter first."},
            {"type": "tool_use", "name": "Read", "input": {"file_path": r"C:\dev\repos\xo\xo\ask_cmd.py"}},
        ]}}
        line = claude.format_event(said)
        self.assertIn("[assistant] Looking at the adapter first.", line)
        self.assertIn("[tool_use] Read C:\\dev\\repos\\xo\\xo\\ask_cmd.py", line)
        got = {"type": "user", "message": {"content": [
            {"type": "tool_result", "content": [{"type": "text", "text": "line one\nline two"}]}]}}
        self.assertEqual(claude.format_event(got), "[tool_result] line one line two")
        # a success result is a 100-char glance; an error keeps the full step cap
        big = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "y" * 500}]}}
        self.assertEqual(len(claude.format_event(big)), len("[tool_result] ") + 100 + 3)
        big_err = {"type": "user", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": "z" * 500}]}}
        self.assertEqual(len(claude.format_event(big_err)), len("[tool_result!] ") + 200 + 3)
        bad = {"type": "user", "message": {"content": [
            {"type": "tool_result", "is_error": True, "content": "File does not exist."}]}}
        self.assertEqual(claude.format_event(bad), "[tool_result!] File does not exist.")
        long = {"type": "assistant", "message": {"content": [{"type": "text", "text": "x" * 5000}]}}
        self.assertTrue(claude.format_event(long).endswith("..."))
        self.assertLess(len(claude.format_event(long)), 2100)
        self.assertEqual(claude.format_event({"type": "user"}), "[user]")
        # unknown BLOCK types are named, not vanished (finding 3)
        odd = {"type": "assistant", "message": {"content": [
            {"type": "redacted_thinking", "data": "..."}, {"type": "server_tool_use", "name": "web_search"}]}}
        self.assertEqual(claude.format_event(odd), "[assistant] redacted_thinking, server_tool_use")
        # _submitted: nothing usable is "?", never 0 (finding 8)
        no_input = dict(CLAUDE_RESULT_OK, usage={"output_tokens": 4})
        self.assertIn("(tokens in/out: ?/4", claude.format_event(no_input))
        bad_input = dict(CLAUDE_RESULT_OK, usage={"input_tokens": "33697", "output_tokens": 4})
        self.assertIn("(tokens in/out: ?/4", claude.format_event(bad_input))
        self.assertEqual(claude.format_event({"type": "stream_event"}), "[stream_event]")
        self.assertIsNone(claude.format_event({"type": "rate_limit_event", "rate_limit_info": {}}))

    def test_tool_calls_render_by_what_matters_per_tool(self) -> None:
        def call(name, **args):
            return claude.format_event({"type": "assistant", "message": {"content": [
                {"type": "tool_use", "name": name, "input": args}]}})
        self.assertEqual(call("Read", file_path=r"C:\x\a.py", limit=20), r"[tool_use] Read C:\x\a.py")
        self.assertEqual(call("Edit", file_path=r"C:\x\a.py", old_string="a", new_string="b"), r"[tool_use] Edit C:\x\a.py")
        self.assertEqual(call("Grep", pattern="def run", path=r"C:\x", output_mode="content"),
                         r"[tool_use] Grep def run  in C:\x")
        self.assertEqual(call("Glob", pattern="**/*.py"), "[tool_use] Glob **/*.py")
        self.assertEqual(call("Bash", command="git status", description="x"), "[tool_use] Bash git status")
        self.assertEqual(call("Task", description="review waiter", prompt="long..."), "[tool_use] Task review waiter")
        self.assertEqual(call("TodoWrite", todos=[1, 2]), "[tool_use] TodoWrite")
        self.assertEqual(call("mcp__foo__bar", thing="first", other="second"), "[tool_use] mcp__foo__bar first")
        self.assertEqual(call("Mystery"), "[tool_use] Mystery")

    def test_thinking_counter_and_summary_carry_different_tags(self) -> None:
        # Live 2.1.259: a counter event about every 100 tokens, restarting
        # with each thinking block. One line per event carrying the exact
        # block-cumulative value under its OWN tag -- a summary block keeps
        # plain [thinking]. The two must never share a tag: the viewer
        # styles one as substance and the other as a pulse, and it must
        # not have to sniff the text to tell them apart.
        tick = lambda total, delta: claude.format_event(
            {"type": "system", "subtype": "thinking_tokens",
             "estimated_tokens": total, "estimated_tokens_delta": delta})
        self.assertEqual(tick(50, 50), "[thinking_tokens] 50 +50")
        self.assertEqual(tick(150, 100), "[thinking_tokens] 150 +100")
        self.assertEqual(tick(3400, 150), "[thinking_tokens] 3400 +150")
        self.assertEqual(tick(0, 0), "[thinking_tokens] 0 +0")
        # The delta is optional on the line: a counter event without one
        # (or with junk) still renders its total.
        self.assertEqual(tick(50, None), "[thinking_tokens] 50")
        self.assertEqual(tick(50, "x"), "[thinking_tokens] 50")
        self.assertEqual(tick(50, True), "[thinking_tokens] 50")
        self.assertIsNone(tick("x", 1))
        self.assertIsNone(tick(True, 1))
        self.assertIsNone(tick(-5, 1))
        self.assertNotEqual(claude.THINKING_TAG, claude.THINKING_TOKENS_TAG)
        self.assertFalse(tick(50, 50).startswith(claude.THINKING_TAG + " "))
        blanked = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "", "signature": "CAIS..."}]}}
        self.assertIsNone(claude.format_event(blanked))
        spoken = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "weighing the options"}]}}
        self.assertEqual(claude.format_event(spoken), "[thinking] weighing the options")
        # A summary that opens with dots or a number is still a summary.
        dotted = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "... 3400 ways to do this"}]}}
        self.assertEqual(claude.format_event(dotted), "[thinking] ... 3400 ways to do this")
        long_summary = {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "w" * 5000}]}}
        self.assertEqual(len(claude.format_event(long_summary)), len("[thinking] ") + 2000 + 3)
        self.assertEqual(claude.format_event({"type": "system", "subtype": "compact"}), "[system compact]")

    def test_recorded_counter_sequences_render_one_line_per_event(self) -> None:
        # The fixture is the only surviving record of the counter (it is
        # pruned from raw.jsonl after every run now). `xo tail` stays one
        # line per event -- a log stream people pipe and grep -- and each
        # line's value is the event's own total, so a reader can see the
        # per-block resets the fixture documents.
        from tests import fixture_thinking_counter as fx

        for sequence, expected_blocks in (
            (fx.TURN_0007, fx.BLOCK_SIZES_0007),
            (fx.TURN_0008, fx.BLOCK_SIZES_0008),
        ):
            lines = [claude.format_event(e) for e in fx.events(sequence)]
            self.assertEqual(len(lines), len(sequence))
            self.assertTrue(all(l.startswith("[thinking_tokens] ") for l in lines))
            values = [int(l.split()[1]) for l in lines]
            deltas = [int(l.split()[2][1:]) for l in lines]
            self.assertEqual(values, [total for total, _ in sequence])
            self.assertEqual(deltas, [delta for _, delta in sequence])
            self.assertEqual([len(b) for b in fx.blocks(sequence)], expected_blocks)
            # Every recorded block start has delta == total, and no other
            # event does unless the counter restarted (the viewer keys a
            # new row on either) -- the fact the delta is on the line for.
            starts = {0}
            pos = 0
            for block in fx.blocks(sequence)[:-1]:
                pos += len(block)
                starts.add(pos)
            for index, (total, delta) in enumerate(sequence):
                if index in starts:
                    self.assertEqual(total, delta, index)
            # No line is a summary line, and none is a bare dot run.
            self.assertFalse(any(l.startswith("[thinking] ") for l in lines))

    def test_subagent_events_are_indented_under_their_task(self) -> None:
        task = {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "Task", "input": {"description": "audit waiter"}}]}}
        self.assertEqual(claude.format_event(task), "[tool_use] Task audit waiter")
        inner = {"type": "assistant", "parent_tool_use_id": "toolu_1", "message": {"content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "x.py"}}]}}
        self.assertEqual(claude.format_event(inner), "    | [tool_use] Read x.py")
        skipped = {"type": "rate_limit_event", "parent_tool_use_id": "toolu_1"}
        self.assertIsNone(claude.format_event(skipped))
        top = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
            {"type": "text", "text": "done"}]}}
        self.assertEqual(claude.format_event(top), "[assistant] done")

    def test_keep_event_drops_only_the_live_heartbeats(self) -> None:
        self.assertFalse(claude.keep_event({"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 5}))
        self.assertFalse(claude.keep_event({"type": "rate_limit_event"}))
        self.assertTrue(claude.keep_event({"type": "system", "subtype": "init"}))
        self.assertTrue(claude.keep_event({"type": "assistant", "message": {"content": []}}))
        self.assertTrue(claude.keep_event(CLAUDE_RESULT_OK))
        self.assertTrue(claude.keep_event({"type": "stream_event"}))

    def test_result_line_reports_duration(self) -> None:
        done = dict(CLAUDE_RESULT_OK, duration_ms=312_400)
        self.assertIn("33697 (9401 fresh)/4, 5m12s)", claude.format_event(done))
        quick = dict(CLAUDE_RESULT_OK, duration_ms=8_900)
        self.assertIn("33697 (9401 fresh)/4, 8s)", claude.format_event(quick))


if __name__ == "__main__":
    unittest.main()
