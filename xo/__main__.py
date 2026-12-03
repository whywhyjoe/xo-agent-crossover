"""argparse entry point; subcommand dispatch only.

Run as `python -m xo`, or via bin/xo.cmd if that is on PATH.
"""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .meta import SANDBOXES


def build_parser() -> argparse.ArgumentParser:
    from . import config as config_mod

    config = config_mod.defaults()

    parser = argparse.ArgumentParser(
        prog="xo",
        description="Orchestrate coding agents; record every exchange as a turn.",
    )
    parser.add_argument("--version", action="version", version=f"xo {__version__}")
    parser.add_argument(
        "--no-viewer",
        action="store_true",
        help="skip auto-starting the companion viewer for this invocation "
        "(XO_NO_VIEWER=1 or viewer_autostart:false in config.json also work)",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>")

    sub.add_parser("init", help="create ~/.xo layout and this project's ledger")
    sub.add_parser("reindex", help="rebuild ledger.db from turns/*/meta.json")

    ask = sub.add_parser(
        "ask", help="dispatch a prompt to an agent; prompt on stdin or --prompt-file"
    )
    ask.add_argument(
        "agent",
        nargs="?",
        default=None,
        help=f"which agent to dispatch (default: {config['default_agent']}; "
        "claude when --from names codex, so each orchestrator defaults to the "
        "other vendor)",
    )
    ask.add_argument("--kind", default="note", help="turn kind (default: note)")
    ask.add_argument("--parent", type=int, help="id of the turn this responds to")
    ask.add_argument(
        "--trail",
        action="store_true",
        help="BETA: let the agent read earlier turns of this project from disk "
        "(needs --parent, read-only; codex and claude only)",
    )
    ask.add_argument(
        "--allow-cmd",
        action="append",
        metavar="PATTERN",
        help="BETA (claude only): pre-approve a shell command pattern, e.g. "
        "'python -m unittest:*'; repeatable",
    )
    ask.add_argument("--profile", help="agent profile name (codex: $CODEX_HOME/<name>.config.toml)")
    ask.add_argument(
        "--role",
        help="role from roles/<name>.md: preamble + sandbox/profile/model defaults",
    )
    ask.add_argument("--model", help="model id, for agents that take it as a flag")
    ask.add_argument(
        "--from",
        dest="author",
        help="who is asking, for the record (e.g. claude-fable-5, codex-desktop, "
        "operator); defaults to $XO_AUTHOR, else claude-code when run from Claude "
        "Code, else unrecorded -- Codex sets no marker xo can read",
    )
    ask.add_argument(
        "--self-review",
        action="store_true",
        help="allow a codex-authored dispatch (--from codex...) to the codex "
        "recipient; refused otherwise, because from Codex xo is for reaching "
        "the other vendors. Pass it only when the operator asked for it",
    )
    ask.add_argument(
        "--effort", choices=("low", "medium", "high"), help="reasoning effort"
    )
    ask.add_argument(
        "--template",
        action="store_true",
        help="write the kind's template to a temp file, print its path, and exit",
    )
    sandbox = ask.add_mutually_exclusive_group()
    sandbox.add_argument(
        "--sandbox",
        choices=SANDBOXES,
        default=None,
        help=(
            "agent sandbox policy (default: the role's, else "
            f"{config['default_sandbox']})"
        ),
    )
    sandbox.add_argument(
        "--write",
        action="store_true",
        help="shorthand for --sandbox workspace-write",
    )
    ask.add_argument("--work-dir", help="directory the agent runs in (default: cwd)")
    ask.add_argument(
        "--pin",
        help="commit id: run against a detached worktree of exactly that "
        "commit instead of the live tree (shared by every agent in a fan-out)",
    )
    ask.add_argument(
        "--timeout",
        type=int,
        default=config["default_timeout"],
        help=f"seconds before the run is killed (default: {config['default_timeout']})",
    )
    ask.add_argument("--prompt-file", help="read the prompt from a file instead of stdin")
    ask.add_argument(
        "--sync",
        action="store_true",
        help="wait for the agent inline instead of dispatching in the background",
    )

    wait = sub.add_parser("wait", help="block until a background dispatch finishes")
    wait.add_argument("id", type=int)
    wait.add_argument(
        "--timeout",
        type=int,
        default=None,
        help="give up watching after this many seconds (the dispatch keeps running)",
    )

    tail = sub.add_parser(
        "tail", help="print a turn's agent event stream, humanized"
    )
    tail.add_argument("id", type=int)
    tail.add_argument(
        "--follow",
        action="store_true",
        help="keep printing new events until the turn leaves pending",
    )

    show = sub.add_parser("show", help="print a turn's response.md")
    show.add_argument("id", type=int)
    show.add_argument("--meta", action="store_true", help="print meta.json instead")

    ctx = sub.add_parser(
        "ctx", help="assembled follow-up context: parent response(s) plus diff"
    )
    ctx.add_argument("id", type=int)
    ctx.add_argument(
        "--depth",
        type=int,
        default=1,
        help="how many ancestors to include (default 1; keep it small)",
    )

    status = sub.add_parser("status", help="pending turns plus the last ten")
    status.add_argument(
        "--json",
        action="store_true",
        help="machine-readable output: swept/pending/recent turns as JSON",
    )

    gc = sub.add_parser("gc", help="remove stale pinned worktrees; never touches turns")
    gc.add_argument(
        "--days",
        type=int,
        default=7,
        help="only remove worktrees idle at least this many days (default 7)",
    )

    skills = sub.add_parser(
        "install-skills",
        help="install this clone's skills for an orchestrator: ~/.claude/skills "
        "(default) and/or $CODEX_HOME/skills",
    )
    skills.add_argument(
        "--target",
        choices=("claude", "codex", "all"),
        default="claude",
        help="which orchestrator reads the install (default: claude, the only "
        "target before 2026-09; codex is opt-in)",
    )
    skills.add_argument(
        "--check",
        action="store_true",
        help="report drift without writing anything",
    )
    skills.add_argument(
        "--replace",
        action="store_true",
        help="take over a skill directory at the target that xo did not install "
        "(it is otherwise reported and left alone)",
    )
    from . import skills_cmd as _skills_cmd

    skills.add_argument(
        "--with",
        dest="with_",
        action="append",
        metavar="NAME",
        # Only the companions this tree has: xo-crew lives in alpha/room,
        # which the public release does not ship.
        choices=(*_skills_cmd.present_optional(), "all"),
        default=None,
        help="also install an optional skill, which is otherwise never "
        "installed (repeatable; `--with all` takes every one). Once installed "
        "it stays current without the flag. One of: "
        + ", ".join((*_skills_cmd.present_optional(), "all")),
    )

    # The Cowork bridge (extras/cowork/SKILL.md): one setup verb today, a
    # group because provisioning it is not the only thing it will ever do.
    cowork = sub.add_parser(
        "cowork",
        help="the Cowork bridge: dispatcher, scheduled task, scratch anchor",
    )
    cowork.set_defaults(cowork_parser=cowork)
    cowork_sub = cowork.add_subparsers(dest="cowork_command", metavar="<subcommand>")
    cowork_setup = cowork_sub.add_parser(
        "setup",
        help="create ~/.xo/cowork, install the dispatcher, register the "
        "scheduled task and the Start Menu shortcut, ensure the scratch repo",
    )
    cowork_setup.add_argument(
        "--scratch",
        default=None,
        metavar="PATH",
        help="where the anchor repo for repo-less questions lives; writes "
        "cowork_scratch into ~/.xo/config.json (the only config write xo makes)",
    )
    cowork_setup.add_argument(
        "--no-task",
        action="store_true",
        help="do everything except register the scheduled task and the "
        "shortcut; print those two commands to run yourself",
    )

    from .adapters import REGISTRY

    doctor = sub.add_parser(
        "doctor",
        help="check agents, profiles, roles, skills, and the ~/.xo layout; "
        "healthy with one working agent",
    )
    doctor.add_argument(
        "--fix",
        action="store_true",
        help="create any missing codex role profiles (never overwrites)",
    )
    doctor.add_argument(
        "--agent",
        choices=sorted(REGISTRY),
        default=None,
        help="require this agent to be available (default: any one working "
        "agent is enough; the others are listed as optional)",
    )
    from . import skills_cmd

    doctor.add_argument(
        "--host",
        choices=skills_cmd.HOSTS,
        default=None,
        help="require this orchestrator's skills to be installed and current "
        "(default: one complete install on any host is enough)",
    )

    update = sub.add_parser(
        "update",
        help="pull this xo clone's new commits from GitHub (fast-forward only), "
        "then reinstall skills and run doctor; --check only reports",
    )
    update.add_argument(
        "--check",
        action="store_true",
        help="report whether new commits are waiting and whether pulling is safe; change nothing",
    )
    update.add_argument(
        "--daily",
        action="store_true",
        help="with --check: fetch at most once per day, otherwise repeat today's result",
    )

    # `--no-viewer` works on either side of the subcommand (review 44 #8):
    # `xo status --no-viewer` and `xo --no-viewer status` are both valid.
    # SUPPRESS is load-bearing -- a plain default=False on the subparser
    # would overwrite a True parsed from the pre-subcommand position.
    # `cowork setup` is one level deeper, so it needs the flag in its own
    # right: the group parser never sees the arguments after the verb.
    for subparser in (*sub.choices.values(), *cowork_sub.choices.values()):
        subparser.add_argument(
            "--no-viewer",
            action="store_true",
            default=argparse.SUPPRESS,
            help="skip auto-starting the companion viewer for this invocation",
        )

    return parser


def tolerant_stdio() -> None:
    """Never die on a character the output encoding cannot represent.

    Agent responses are UTF-8 on disk and routinely contain characters
    outside cp1252 (a reviewer wrote a bare U+2205 and `xo show` crashed
    with UnicodeEncodeError, found 2026-09-03). A real Windows console is
    already UTF-16 underneath and only needs the error handler; a pipe or
    file inherits the locale encoding, so it is switched to UTF-8 --
    what every consumer of xo's output (skills, editors) expects anyway.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            if stream.isatty():
                reconfigure(errors="replace")
            else:
                reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def main(argv: list[str] | None = None) -> int:
    tolerant_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command:
        # Companion viewer, offered alongside every real command (never for
        # bare `xo` help). Best-effort by contract: maybe_start cannot raise.
        from . import viewer_launch

        viewer_launch.maybe_start(args)

    from .adapters.base import DispatchRefused
    from .db import LedgerError

    try:
        if args.command == "init":
            from . import init_cmd

            return init_cmd.run()
        if args.command == "reindex":
            from . import reindex_cmd

            return reindex_cmd.run()
        if args.command == "ask":
            from . import ask_cmd

            return ask_cmd.run(args)
        if args.command == "wait":
            from . import wait_cmd

            return wait_cmd.run(args)
        if args.command == "tail":
            from . import tail_cmd

            return tail_cmd.run(args)
        if args.command == "ctx":
            from . import ctx_cmd

            return ctx_cmd.run(args)
        if args.command == "show":
            from . import show_cmd

            return show_cmd.run(args)
        if args.command == "status":
            from . import status_cmd

            return status_cmd.run(args)
        if args.command == "gc":
            from . import gc_cmd

            return gc_cmd.run(args)
        if args.command == "install-skills":
            from . import skills_cmd

            return skills_cmd.run(args)

        if args.command == "cowork":
            if getattr(args, "cowork_command", None) is None:
                args.cowork_parser.print_help()
                return 1
            from . import cowork_cmd

            return cowork_cmd.run(args)

        if args.command == "doctor":
            from . import doctor_cmd

            return doctor_cmd.run(args)

        if args.command == "update":
            from . import update_cmd

            return update_cmd.run(args)
    except DispatchRefused as exc:
        # A preflight check said no. Nothing was written; nothing ran.
        print(f"xo: refused: {exc}", file=sys.stderr)
        return 2
    except LedgerError as exc:
        # The turns on disk are not a valid set. This is an operator-fixable
        # condition, not a crash: say what is wrong and leave the ledger alone.
        print(f"xo: {exc}", file=sys.stderr)
        return 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
