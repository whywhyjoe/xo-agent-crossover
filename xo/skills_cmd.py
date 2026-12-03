"""`xo install-skills` -- install this clone's skills for an orchestrator.

`skill/<name>/` in the repo is the source for the CORE skills -- the ones
that are xo's own protocol and install unasked. An OPT-IN companion lives
under `extras/` instead (`extras/cowork/`), because it is not xo: it ships
in the clone, it is installed only when asked for, and `skill/` reads as
"what the installer renders for every orchestrator". `skill_source()` is
the one place that knows which tree a name comes from.

Two hosts read installed skills:

- **claude** -- `~/.claude/skills/<name>/`, which Claude Code reads for both
  the CLI and the desktop app, in every project on the machine. Honors
  `CLAUDE_CONFIG_DIR`. This is the default target and the only one the
  command touched before 2026-09-03; nothing about it changed.
- **codex** -- `$CODEX_HOME/skills/<name>/`, default `~/.codex/skills/`,
  which Codex Desktop and the codex CLI read (verified 0.151.0: a live
  directory-drop convention, frontmatter identical to Claude's, no `skills`
  subcommand to go through). Opt-in: `--target codex` or `--target all`.

**Core and optional.** Everything under `skill/` installs unasked;
`OPTIONAL_SKILLS` maps the opt-in ones to their source directory under
`extras/`. `--with <name>` opts in, and an opt-in that is already installed
keeps itself in scope, so the choice is made once and then honored -- see
`in_scope`.

Copying by hand was a manual step in the setup skill, which made two
failure modes easy: forgetting it after a pull, leaving an installed skill
that describes a CLI the clone no longer has; and installing through an
account-level Skills UI instead, which uploads a point-in-time snapshot that
never tracks the clone at all. A skill that hardcodes this machine's
`bin\\xo.cmd` path has no business syncing to other machines anyway -- it
drives a local CLI or it drives nothing.

So: one command that renders, writes, and verifies. `--check` reports drift
without writing, which is what `xo doctor` calls.

**One source, two renderings.** The Claude and Codex skills share almost the
whole xo protocol; two hand-maintained copies would diverge quietly and the
divergence would surface only when an operator followed the wrong one. So
a skill file may carry host-conditional passages:

    <!-- host:claude -->
    ...kept only in the Claude rendering...
    <!-- /host -->
    <!-- host:codex -->
    ...kept only in the Codex rendering...
    <!-- /host -->

`render_host` strips the blocks meant for the other host and the markers
themselves, so neither host ever sees a directive. A file with no
directives renders identically for every host -- which is how the two
skills that are host-neutral (`xo-handoff`, `xo-setup`) stay untouched.
Directives do not nest; a malformed one is an error, never a silently
half-rendered skill.

`rendered()` is the single definition of "what the installed files should
say": the machine values rewritten (see below), the host blocks resolved,
plus a `.xo-managed` marker file naming the host and clone. Doctor compares
against the same rendering, so a legitimately rewritten install does not
read as drift.

**Skill text is written against the conventional paths.** A skill that
drives a local CLI has to name absolute Windows paths, and a path cannot be
a placeholder in prose an agent is meant to copy verbatim into a job file.
So the sources carry the two fixed locations -- the clone at
`C:\\dev\\repos\\xo` and the scratch project at `C:\\dev\\scratch` with its
ledger slug -- and `machine_values()` maps each of them to what this machine
actually is (`clone_root()` and the `cowork_scratch` config key). The
user's home and xo home are deliberately NOT in that table: xo-cowork's job
files reach the xo home as `%XO_HOME%`, which every job sets from
`%USERPROFILE%` when it is unset, so no username is ever written into a
skill. On a machine that uses the conventional paths the install is the
source byte for byte. `rendered()` applies the table in ONE pass
(`_rewriter()`): a single regex alternation, longest key first, and no
replacement is ever fed back into a later one -- an actual value that itself
contains a canonical string survives intact. The rewrite happens AFTER the
build id is hashed, so the same source yields the same build on every
machine.

**The marker is what makes replacement safe.** `install()` replaces the
target directory wholesale (a file deleted from the repo must not survive
in the install), which is only acceptable when the directory is ours. A
directory at the target WITHOUT the marker is somebody else's skill, or an
install from before the marker existed; it is reported as `not managed by
xo` and left alone unless `--replace` says otherwise.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
from collections.abc import Callable
from pathlib import Path

# The conventional paths the skill text is written against. Every one of
# these is rewritten at install time when this machine's value differs --
# see `machine_values()` and the module docstring.
CANONICAL_CLONE = r"C:\dev\repos\xo"
CANONICAL_SCRATCH = r"C:\dev\scratch"
CANONICAL_SCRATCH_KEY = "scratch-3747be8a"

IN_SYNC = "in sync"
STALE = "stale"
MISSING = "not installed"
FOREIGN = "not managed by xo"

# The hosts a skill can be rendered for, in the order the installer walks
# them. `claude` is the historical default and stays it.
HOSTS = ("claude", "codex")
DEFAULT_HOST = "claude"

# Which shipped skills each host receives. Claude gets everything -- core
# and optional alike, as it always has. Codex gets the ones written with a Codex
# rendering in mind; add a name here once its text has been read as Codex
# would read it (see the routing policy in skill/xo/SKILL.md).
CODEX_SKILLS = ("xo", "xo-crew")

# Shipped, but never installed unasked: skill name -> source directory,
# relative to the clone. They live under `extras/`, not `skill/`, because
# they are companions that travel with the repo rather than part of xo --
# the same line `viewer/` sits on.
#
# `xo-cowork` is a power-user extra for Cowork sessions: it only works after
# a one-time dispatcher setup (a scheduled task plus a Start Menu shortcut),
# it names the clone and scratch paths it was written against, and an
# operator who does not use Cowork has no use for it at all. Installing it
# by default put a skill nobody asked for into every Claude Code session and
# then nagged about it in doctor forever after. So: `--with <name>` opts in,
# and once opted in it is treated exactly like a core skill -- updated,
# checked, reported.
# `xo-crew` (alpha) hands an assignment to a crew of agents; its code lives
# beside the skill in alpha/room/, and room.py doctor does the crew-only setup.
OPTIONAL_SKILLS = {"xo-cowork": "extras/cowork", "xo-crew": "alpha/room/skill/xo-crew"}

# The names alone, for the places that only need to iterate or offer
# choices (`--with`, `--with all`, the doctor walk).
OPTIONAL_NAMES = tuple(OPTIONAL_SKILLS)

# The one-clause "what is this for", appended to the installer's `[--]` line
# so an operator reading it does not have to go and find out.
_OPTIONAL_NOTE = {"xo-cowork": "Cowork sessions only",
                  "xo-crew": "agent crews, alpha; then run alpha/room/room.py doctor --fix"}

# Written into every installed skill directory. Its presence is the whole
# definition of "installed by xo"; see install().
MARKER = ".xo-managed"

_MARKER_TEXT = """installed by `xo install-skills --target {host}` from {clone}
build {build}
Do not edit here: edit {source}/ in that clone and reinstall.
"""

# The build stamp: one blockquote line inserted right under the frontmatter
# of every rendered SKILL.md, so the agent reading the skill can say which
# version it has and the operator can compare that with what doctor and
# `--check` print. The id is a content hash of the host-rendered source
# with the CANONICAL clone path (hashed before the path rewrite), so the
# same skill source yields the same id on every machine and changes
# exactly when the skill text changes -- never a hand-maintained number
# that nobody bumps, never a git sha that moves with unrelated commits.
STAMP_PREFIX = "> xo skill build `"
_STAMP = (
    "> xo skill build `{build}` (`{name}` rendered for {host}). Quote this line "
    "verbatim when the operator asks which version of the skill you have, and "
    "include the build id once in a round's summary. "
    "`xo install-skills --target {host} --check` says whether it is current; "
    "a session loads skills when it starts, so a reinstall shows up only in a "
    "fresh session.\n"
)
_STAMP_RE = re.compile(r"^> xo skill build `([0-9a-f]{8})`.*\n?", re.MULTILINE)
_MARKER_HOST_RE = re.compile(r"--target ([a-z]+)`")

_HOST_OPEN = re.compile(r"^[ \t]*<!--[ \t]*host:([a-z]+)[ \t]*-->[ \t]*\n?", re.MULTILINE)
_HOST_CLOSE = re.compile(r"^[ \t]*<!--[ \t]*/host[ \t]*-->[ \t]*\n?", re.MULTILINE)


class SkillError(Exception):
    """A skill source that cannot be rendered, or a target that cannot be
    replaced. The message is operator-facing."""


def clone_root() -> Path:
    """The repo this xo is running from."""
    return Path(__file__).resolve().parent.parent


def cowork_scratch() -> str:
    """The scratch project directory this machine uses for repo-less rounds.

    `config.defaults()` owns the key and its default
    (`config.DEFAULT_COWORK_SCRATCH`); `.get` with the same fallback keeps
    this honest against a `defaults()` that does not carry the key.
    """
    from . import config

    fallback = config.DEFAULT_COWORK_SCRATCH
    value = config.defaults().get("cowork_scratch") or fallback
    return str(value)


def machine_values() -> dict[str, str]:
    """canonical string -> what it is on THIS machine.

    The whole of the install-time rewrite, in one readable place, so tests
    and doctor can state what a rendered skill will say rather than
    re-deriving it. Order does not matter here -- `_rewriter()` sorts the
    keys longest first and applies them all in a single pass. Entries whose
    value equals their key stay in the table: they map to themselves, so a
    machine on the conventional paths gets its source back. No home or xo
    home entry, on purpose -- see the module docstring.
    """
    from . import paths

    scratch = cowork_scratch()
    return {
        CANONICAL_CLONE: str(clone_root()),
        CANONICAL_SCRATCH: scratch,
        CANONICAL_SCRATCH_KEY: paths.key_for(Path(scratch)),
    }


def source_root() -> Path:
    """Where the CORE skill sources live."""
    return clone_root() / "skill"


def extras_root() -> Path:
    """Where the opt-in companions live (`extras/cowork/`, `viewer/`'s
    neighbourhood in spirit)."""
    return clone_root() / "extras"


def source_label(name: str) -> str:
    """The clone-relative directory a skill is rendered from, for messages
    (`skill/xo`, `extras/cowork`)."""
    return OPTIONAL_SKILLS.get(name) or f"skill/{name}"


def skill_source(name: str) -> Path:
    """The directory this skill's source files are read from.

    Core skills come from `skill/<name>/`; an optional one comes from
    wherever OPTIONAL_SKILLS says, under the clone. Everything that reads a
    source -- rendering, the build id, install, `--check` -- goes through
    here, so moving a skill between the two trees is one mapping entry.
    """
    relative = OPTIONAL_SKILLS.get(name)
    if relative is None:
        return source_root() / name
    head, _, tail = relative.partition("/")
    if head == "extras" and tail:
        return extras_root() / tail
    return clone_root() / relative


def host_root(host: str = DEFAULT_HOST) -> Path:
    """Where the host reads user-level skills.

    The overrides are honored because the hosts honor them; without that, a
    relocated config dir would get a silently useless install.
    """
    if host == "claude":
        override = os.environ.get("CLAUDE_CONFIG_DIR")
        base = Path(override).expanduser() if override else Path.home() / ".claude"
        return base / "skills"
    if host == "codex":
        override = os.environ.get("CODEX_HOME")
        base = Path(override).expanduser() if override else Path.home() / ".codex"
        return base / "skills"
    raise SkillError(f"unknown skill host {host!r}; one of: {', '.join(HOSTS)}")


def installed_root() -> Path:
    """Where Claude Code reads user-level skills (the historical name)."""
    return host_root("claude")


def shipped() -> tuple[str, ...]:
    root = source_root()
    if not root.is_dir():
        return ()
    return tuple(sorted(p.name for p in root.iterdir() if p.is_dir()))


def core_skills() -> tuple[str, ...]:
    """Everything that installs unasked -- which is exactly `skill/` now
    that the opt-in companions live under `extras/`."""
    return shipped()


def present_optional() -> tuple[str, ...]:
    """The optional skills whose source directory actually exists here.

    An entry in OPTIONAL_SKILLS whose directory is absent (a partial
    checkout, a companion removed from the repo) must not produce a hint
    line offering an install that cannot work.
    """
    return tuple(n for n in OPTIONAL_NAMES if skill_source(n).is_dir())


def routed_skills(host: str = DEFAULT_HOST) -> tuple[str, ...]:
    """Every shipped skill this host receives AT ALL -- optional ones
    included, whether or not they were asked for.

    This is the host routing rule on its own (Claude gets everything, Codex
    gets CODEX_SKILLS), with no opinion about opt-in. The installer and
    doctor walk it so that an optional skill the operator has not chosen
    still gets its one `[--]` hint line on the host it would go to, and no
    line at all on a host that would never receive it.
    """
    if host not in HOSTS:
        raise SkillError(f"unknown skill host {host!r}; one of: {', '.join(HOSTS)}")
    names = tuple(sorted(shipped() + present_optional()))
    if host == "codex":
        return tuple(n for n in names if n in CODEX_SKILLS)
    return names


def in_scope(name: str, host: str, wanted: tuple[str, ...] | list[str] = ()) -> bool:
    """Whether this run should install, update and check `name` for `host`.

    A core skill is in scope for every host that receives it. An optional
    skill is in scope only when the operator has said so -- either now,
    by naming it in `--with` (`wanted`, where "all" means every optional
    skill), or once before, by having an xo-managed install of it sitting
    at the target. That second half is what makes the choice stick: an
    operator who opted in keeps getting updates and drift checks without
    repeating the flag, and one who never did is never nagged with `[!!]`
    about a skill they do not want.
    """
    if name not in routed_skills(host):
        return False
    if name not in OPTIONAL_SKILLS:
        return True
    if "all" in wanted or name in wanted:
        return True
    return managed(host_root(host) / name)


def host_skills(host: str = DEFAULT_HOST, wanted: tuple[str, ...] | list[str] = ()) -> tuple[str, ...]:
    """The shipped skills this host receives AND this run acts on.

    Core skills plus the optional ones in scope (`in_scope`). Not the same
    as `shipped()` any more -- that is "everything under skill/", which is
    the core set and nothing else; the optional ones live under extras/ and
    join this list only once chosen.
    """
    return tuple(n for n in routed_skills(host) if in_scope(n, host, wanted))


def _files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*") if p.is_file())


def render_host(text: str, host: str, where: str = "skill text") -> str:
    """Resolve `<!-- host:NAME -->` ... `<!-- /host -->` blocks for one host.

    Blocks for `host` keep their body; blocks for any other known host are
    dropped; the marker lines vanish either way. Strict on purpose: an
    unknown host name, a stray close, an unclosed open, or a nested open
    raises SkillError, because a skill rendered around a typo would ship
    an instruction meant for the other orchestrator.
    """
    if host not in HOSTS:
        raise SkillError(f"unknown skill host {host!r}; one of: {', '.join(HOSTS)}")
    out: list[str] = []
    pos = 0
    while True:
        open_match = _HOST_OPEN.search(text, pos)
        close_match = _HOST_CLOSE.search(text, pos)
        if open_match is None:
            if close_match is not None:
                raise SkillError(f"{where}: `<!-- /host -->` without an opening block")
            out.append(text[pos:])
            return "".join(out)
        if close_match is not None and close_match.start() < open_match.start():
            raise SkillError(f"{where}: `<!-- /host -->` without an opening block")
        block_host = open_match.group(1)
        if block_host not in HOSTS:
            raise SkillError(
                f"{where}: unknown host {block_host!r} in `<!-- host:... -->`; "
                f"one of: {', '.join(HOSTS)}"
            )
        out.append(text[pos:open_match.start()])
        close_match = _HOST_CLOSE.search(text, open_match.end())
        if close_match is None:
            raise SkillError(f"{where}: `<!-- host:{block_host} -->` is never closed")
        body = text[open_match.end():close_match.start()]
        if _HOST_OPEN.search(body):
            raise SkillError(f"{where}: host blocks do not nest (inside host:{block_host})")
        if block_host == host:
            out.append(body)
        pos = close_match.end()


def _render_source(name: str, host: str) -> dict[str, str]:
    """The host-rendered source, canonical clone path, no stamp, no marker."""
    root = skill_source(name)
    label = source_label(name)
    out: dict[str, str] = {}
    for path in _files(root):
        relative = path.relative_to(root).as_posix()
        # utf-8-sig: an editor that writes a BOM must not push the build
        # stamp above the frontmatter (a skill with `\ufeff---` at byte 0
        # does not register, while doctor calls it healthy -- claude
        # review, turns 7 and 9). The BOM is dropped, never re-attached.
        #
        # A source that is unreadable or is not UTF-8 (an editor that saved
        # Latin-1) is a SkillError like any other bad source, not a
        # UnicodeDecodeError escaping into a traceback: every caller --
        # status(), build_id(), install(), doctor -- guards SkillError and
        # nothing else, so the operator gets a `cannot render` line.
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise SkillError(f"{label}/{relative}: {exc}") from exc
        out[relative] = render_host(text, host, where=f"{label}/{relative}")
    return out


def _hash(files: dict[str, str]) -> str:
    digest = hashlib.sha1()
    for relative in sorted(files):
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(files[relative].encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:8]


def build_id(name: str, host: str = DEFAULT_HOST) -> str:
    """The build id this clone's skill source renders to for `host`."""
    return _hash(_render_source(name, host))


def stamp(text: str, line: str) -> str:
    """Insert the stamp line right after the frontmatter (or at the top)."""
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            cut = end + len("\n---\n")
            return text[:cut] + "\n" + line + text[cut:]
    return line + "\n" + text


def unstamped(text: str) -> str:
    """The text with its stamp line (and the blank line after it) removed."""
    match = _STAMP_RE.search(text)
    if match is None:
        return text
    rest = text[match.end():]
    if rest.startswith("\n"):
        rest = rest[1:]
    return text[:match.start()] + rest


def installed_build(target: Path) -> str | None:
    """The build id stamped into an installed skill, if any."""
    try:
        match = _STAMP_RE.search((target / "SKILL.md").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None
    return match.group(1) if match else None


def _rewriter(values: dict[str, str]) -> Callable[[str], str]:
    r"""A ONE-PASS canonical -> actual rewriter over `values`.

    Applying the table as a sequence of `str.replace` calls is wrong,
    because an actual value may itself contain another canonical string:
    rewriting the canonical clone to `C:\dev\scratch\xo` and THEN
    rewriting the canonical scratch path turns that output into
    `<this scratch>\xo`, which is nobody's clone. So every canonical key
    becomes one branch of a single regex alternation and each match is
    mapped through `values`: the scan only ever reads the ORIGINAL text,
    and text a replacement produced is never looked at again.

    Longest key first, so a key that is a prefix of another never claims the
    longer one's text -- Python's `|` is first-match, not longest-match.
    Values identical to their key stay in the table and map to themselves,
    which costs nothing and keeps the canonical machine's install
    byte-identical to its source.

    Keys match as bare substrings, with no word boundary: the skill text
    uses them as path PREFIXES (`C:\dev\repos\xo\bin\xo.cmd`), so a longer
    token that merely starts with one (`C:\dev\repos\xo-dev`) is rewritten
    as a prefix too. That is intended -- being a prefix is the point.
    """
    keys = sorted(values, key=len, reverse=True)
    if not keys:
        return lambda text: text
    pattern = re.compile("|".join(re.escape(key) for key in keys))
    return lambda text: pattern.sub(lambda match: values[match.group(0)], text)


def rendered(name: str, host: str = DEFAULT_HOST) -> dict[str, str]:
    """What this clone's skill SHOULD look like once installed for `host`.

    Relative-path -> text: the host blocks resolved, the build id stamped
    under SKILL.md's frontmatter, the canonical machine's paths rewritten to
    this machine's (`machine_values()`), and the marker file included. Both
    the installer and doctor go through here, so "installed" and "correct"
    are defined in exactly one place.

    The rewrite runs AFTER the hash, so a build id names the skill SOURCE
    and is the same on every machine; and it is ONE pass over the original
    text (see `_rewriter`), so replacements never rewrite each other and a
    machine whose values already ARE the canonical ones gets its source
    back byte for byte.
    """
    source = _render_source(name, host)
    build = _hash(source)
    here = str(clone_root())
    rewrite = _rewriter(machine_values())
    out: dict[str, str] = {}
    for relative, text in source.items():
        text = rewrite(text)
        if relative == "SKILL.md":
            text = stamp(text, _STAMP.format(build=build, name=name, host=host))
        out[relative] = text
    out[MARKER] = _MARKER_TEXT.format(
        host=host, clone=here, source=source_label(name), build=build
    )
    return out


def marker_host(target: Path) -> str | None:
    """The host an installed skill's marker says it was rendered for."""
    try:
        text = (target / MARKER).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _MARKER_HOST_RE.search(text)
    return match.group(1) if match else None


def managed(target: Path, host: str | None = None) -> bool:
    """Whether a directory at a target was written by this command -- and,
    when `host` is given, written for THAT host.

    The host check matters when two hosts' roots coincide (CLAUDE_CONFIG_DIR
    and CODEX_HOME pointing at one directory): without it, `--target all`
    would install Claude's rendering, call it "managed", and replace it
    with Codex's, reporting success (codex review of tranche 3, 2026-09-04).
    """
    if not (target / MARKER).is_file():
        return False
    return host is None or marker_host(target) == host


def roots_collide() -> str | None:
    """A message when two hosts resolve to one skills directory, else None."""
    seen: dict[Path, str] = {}
    for host in HOSTS:
        root = host_root(host).resolve()
        if root in seen:
            return (
                f"{seen[root]} and {host} both resolve to {root}; one directory "
                "cannot hold both renderings. Point CLAUDE_CONFIG_DIR or "
                "CODEX_HOME elsewhere, or install one target at a time"
            )
        seen[root] = host
    return None


def status(name: str, host: str = DEFAULT_HOST) -> tuple[str, str]:
    """(state, detail) for one skill on one host.

    IN_SYNC, STALE, MISSING -- or FOREIGN when something is installed at
    the target that this command did not put there (no marker). FOREIGN is
    reported separately from STALE because the cure differs: a stale
    install is reinstalled; a foreign one is the operator's to keep, move,
    or hand over with `--replace`.
    """
    target = host_root(host) / name
    if not target.is_dir():
        return MISSING, str(target)
    if not managed(target):
        return FOREIGN, (
            f"{target} exists but was not installed by xo (no {MARKER}); "
            f"`xo install-skills --target {host} --replace` takes it over"
        )
    other = marker_host(target)
    if other is not None and other != host:
        return FOREIGN, (
            f"{target} was installed by xo for host {other!r}, not {host!r} -- "
            "the two hosts share a directory (CLAUDE_CONFIG_DIR / CODEX_HOME); "
            "point one elsewhere, or `--replace` to overwrite"
        )
    # A marker that names no host (truncated, or written by an older xo)
    # still proves the directory is xo's; it compares as stale below and a
    # plain reinstall takes it over -- no --replace needed.
    want = rendered(name, host)
    have: dict[str, str] = {}
    for path in _files(target):
        try:
            have[path.relative_to(target).as_posix()] = path.read_text(
                encoding="utf-8"
            )
        except (OSError, UnicodeDecodeError) as exc:
            # An installed file that cannot be read or is not UTF-8 cannot
            # equal what we render, so it is stale -- and reinstalling is
            # exactly the cure. Never a traceback.
            return STALE, f"{path}: {exc}"
    build = build_id(name, host)
    if have == want:
        return IN_SYNC, f"{target}  (build {build})"
    missing = sorted(set(want) - set(have))
    extra = sorted(set(have) - set(want))
    differs = sorted(k for k in set(want) & set(have) if want[k] != have[k])
    parts = []
    if differs:
        parts.append("differs: " + ", ".join(differs))
    if missing:
        parts.append("missing: " + ", ".join(missing))
    if extra:
        parts.append("unexpected: " + ", ".join(extra))
    installed = installed_build(target)
    builds = f"installed build {installed or 'unknown'}, clone renders {build}"
    return STALE, f"{builds}; " + "; ".join(parts)


_STAGING_SUFFIX = ".xo-staging"
_OLD_SUFFIX = ".xo-old"

# Bumped per staging directory so two installs in one process (`--target
# all`, or the test suite) can never pick the same name.
_staging_serial = 0


def _old_path(root: Path, name: str) -> Path:
    """Where the previous install is parked during the swap.

    A FIXED name, unlike staging: it is the recovery copy, and install()
    has to be able to FIND it on a later run (see the restore at the top of
    install()). It sits next to the target so the rename is
    same-filesystem, and starts with a dot, which no skill directory does
    (`shipped()` lists whatever is under skill/, but `.x.xo-old` would not
    be a legal skill name for either host) -- so it cannot collide with a
    real install.
    """
    return root / f".{name}{_OLD_SUFFIX}"


def _staging_path(root: Path, name: str) -> Path:
    """A staging directory name unique to this run.

    Unique on purpose. With one fixed name, a leftover that could not be
    removed (a handle still open on it -- routine on Windows) got written
    INTO, and the union of a crashed run and this one was then renamed over
    the target: exactly the merged install the whole-directory replace
    exists to prevent. A fresh name per run cannot be written into by
    accident, so a leftover is only ever garbage to sweep up later.
    """
    global _staging_serial
    _staging_serial += 1
    return root / f".{name}{_STAGING_SUFFIX}-{os.getpid()}-{_staging_serial}"


def _not_ours(target: Path, host: str, replace: bool) -> str | None:
    """Why `target` may not be replaced, or None if it may be."""
    if not target.exists() or replace:
        return None
    if not managed(target):
        return (
            f"{target} exists and was not installed by xo (no {MARKER}) "
            "-- left untouched. If it is yours, move it; if it is an "
            "older xo install, re-run with --replace"
        )
    other = marker_host(target)
    if other is not None and other != host:
        return (
            f"{target} holds xo's {other!r} rendering, and the {host!r} "
            "rendering would overwrite it -- the two hosts share a directory "
            "(CLAUDE_CONFIG_DIR / CODEX_HOME). Left untouched; point one "
            "elsewhere, or pass --replace"
        )
    return None


def install(name: str, host: str = DEFAULT_HOST, replace: bool = False) -> list[str]:
    """Write the rendered skill, replacing what is there -- if it is ours.

    Returns warnings: things that did not go cleanly but did not stop the
    install (scratch that could not be swept up). Empty is the normal case.
    Anything that DID stop the install raises instead.

    Whole-directory replace, not a merge: a file deleted from the repo must
    not survive in the install, or the skill the host reads is a union of
    two versions that never existed together. That is exactly why a
    directory WITHOUT the marker is refused: wholesale replacement of a
    skill someone else wrote is data loss, not an install. `replace=True`
    is the operator saying "yes, that one".

    Staged, never in place. The old code deleted the target and then wrote
    the new files one by one, so a PermissionError partway through (an
    editor or an AV scanner holding a handle -- routine on Windows) left
    the previous install mutilated, marker and all; without the marker the
    remains read as FOREIGN and a plain reinstall then refuses to touch
    them. So: render into a sibling staging directory, move the old target
    aside, rename staging into place, then delete the old one. Every step
    before that final rename is recoverable -- the previous install is
    still at `target`, byte for byte -- and the staging directory is
    removed on the way out either way. (`os.replace` cannot overwrite a
    non-empty directory on Windows, which is why the old one moves aside
    rather than being replaced in one call.)

    The invariant that makes the scratch safe to sweep: `.<name>.xo-old`
    is garbage ONLY while the target exists. If the target is gone and the
    old directory is there, that old directory is the only copy of the
    previous install -- the swap failed and putting it back failed too --
    so the run restores it instead of deleting it.

    No lock file. The reviewer suggested one against two installers racing
    in different processes; we decided against it. That race has never been
    observed (installs are the operator running one command, at a keyboard,
    and the sole loser of a race is a scratch directory), and a lock file
    brings its own failure mode -- a stale lock after a crash, refusing an
    install nobody else is doing. The ownership recheck below closes the
    window that actually matters: the target ceasing to be ours between the
    check and the swap.
    """
    root = host_root(host)
    target = root / name
    old = _old_path(root, name)
    warnings: list[str] = []

    # Before anything else, including rendering: a target that is ABSENT
    # while `old` exists is the double-failure aftermath described above.
    # Put it back, or the leftover sweep below would delete the only copy.
    if old.exists() and not target.exists():
        try:
            os.replace(old, target)
        except OSError as exc:
            raise SkillError(
                f"{target} is missing and the previous install at {old} could "
                f"not be moved back: {exc}. Nothing was deleted; rename it by "
                "hand, or re-run once whatever holds it lets go"
            ) from exc
        warnings.append(f"restored the previous install from {old}")

    files = rendered(name, host)  # render before touching anything else

    refusal = _not_ours(target, host, replace)
    if refusal is not None:
        raise SkillError(refusal)

    root.mkdir(parents=True, exist_ok=True)
    # Leftovers from a crash in an earlier run. Best-effort, always: a
    # staging directory we cannot remove is harmless now that this run
    # stages under its own name, and `old` is provably garbage here --
    # `target` exists, so it is not the only copy.
    for leftover in sorted(root.glob(f".{name}{_STAGING_SUFFIX}*")):
        shutil.rmtree(leftover, ignore_errors=True)
    if target.exists():
        shutil.rmtree(old, ignore_errors=True)

    staging = _staging_path(root, name)
    try:
        # exist_ok=False: never write into a directory somebody else made.
        staging.mkdir(parents=True, exist_ok=False)
        for relative, text in files.items():
            path = staging / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        # Recheck ownership right before the swap: rendering and writing
        # take time, and what we checked above may not be what we are about
        # to move aside.
        refusal = _not_ours(target, host, replace)
        if refusal is not None:
            raise SkillError(f"{target} changed while the install was staging: {refusal}")
        moved = False
        if target.exists():
            os.replace(target, old)
            moved = True
        try:
            os.replace(staging, target)
        except OSError as exc:
            if moved:  # put the previous install back before giving up
                try:
                    os.replace(old, target)
                except OSError as put_back:
                    raise SkillError(
                        f"{target} could not be replaced ({exc}) and the previous "
                        f"install could not be moved back ({put_back}). It is "
                        f"intact at {old} and nothing will delete it: the next "
                        "`xo install-skills` restores it"
                    ) from exc
            raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise

    if old.exists():
        # The install is correct either way -- but say so rather than
        # reporting a clean run over a directory still sitting there.
        try:
            shutil.rmtree(old)
        except OSError as exc:
            warnings.append(f"could not remove {old}: {exc}")
    return warnings


def _targets(args) -> tuple[str, ...]:
    target = getattr(args, "target", None) or DEFAULT_HOST
    if target == "all":
        return HOSTS
    if target not in HOSTS:
        raise SkillError(f"unknown --target {target!r}; one of: {', '.join(HOSTS + ('all',))}")
    return (target,)


def run(args) -> int:
    names = shipped()
    if not names:
        print(f"xo: no skills to install under {source_root()}")
        return 1

    check_only = getattr(args, "check", False)
    replace = getattr(args, "replace", False)
    wanted = tuple(getattr(args, "with_", None) or ())
    try:
        hosts = _targets(args)
    except SkillError as exc:
        print(f"xo: {exc}")
        return 1
    root = clone_root()

    if len(hosts) > 1:
        collision = roots_collide()
        if collision:
            print(f"xo: {collision}")
            return 1

    drifted = False
    foreign = False
    for host in hosts:
        print(f"skills ({host})  {source_root()} -> {host_root(host)}")
        if str(root) != CANONICAL_CLONE:
            print(f"  (clone path rewritten to {root})")
        # An optional skill asked for by name that this host does not
        # receive at all: say so once, plainly, and carry on. Not an error
        # -- `--with xo-cowork --target all` is a reasonable thing to type,
        # and the Claude half of it does exactly what was asked.
        for asked in wanted:
            if asked != "all" and asked not in routed_skills(host):
                print(f"  [--] {asked:<12} not available for {host}")
        for name in routed_skills(host):
            if not in_scope(name, host, wanted):
                # Opt-in, never chosen: one hint line, and NOT drift. A
                # skill the operator declined is not a machine to fix.
                note = _OPTIONAL_NOTE.get(name)
                tail = f"; {note}" if note else ""
                print(
                    f"  [--] {name:<12} optional; not installed  "
                    f"(xo install-skills --with {name} adds it{tail})"
                )
                continue
            # ONE guard around the whole per-skill workflow. status(),
            # build_id() and the verifying status() after the install each
            # re-read and re-render the source, so a source that goes bad
            # between two of them -- an editor saving Latin-1 mid-run -- has
            # to print a line like any other bad source. Guarding only the
            # first status() left the rest as a traceback (codex review,
            # 2026-09-04).
            try:
                try:
                    state, detail = status(name, host)
                except SkillError as exc:
                    raise SkillError(f"cannot render: {exc}") from exc
                foreign = foreign or state == FOREIGN
                if check_only:
                    drifted = drifted or state != IN_SYNC
                    current = (
                        f"{state}  (build {build_id(name, host)})" if state == IN_SYNC else state
                    )
                    print(f"  [{'ok' if state == IN_SYNC else '!!'}] {name:<12} {current}")
                    if state != IN_SYNC:
                        print(f"       {detail}")
                    continue
                if state == IN_SYNC:
                    print(f"  [ok] {name:<12} already current  (build {build_id(name, host)})")
                    continue
                try:
                    notes = install(name, host, replace=replace)
                except (OSError, SkillError) as exc:
                    raise SkillError(f"could not install: {exc}") from exc
                after, after_detail = status(name, host)
                if after == IN_SYNC:
                    print(
                        f"  [ok] {name:<12} installed "
                        f"({state} before; build {build_id(name, host)})"
                    )
                    # Installed, but not silently over a mess: the [ok]
                    # stands, the leftovers get said out loud.
                    for note in notes:
                        print(f"       note: {note}")
                else:
                    # Verify rather than trust the copy: a half-written install is
                    # worse than none, because it looks done.
                    print(f"  [!!] {name:<12} installed but does not verify: {after_detail}")
                    drifted = True
            except (OSError, SkillError) as exc:
                print(f"  [!!] {name:<12} {exc}")
                drifted = True
                continue

    if drifted:
        target_flag = "" if hosts == (DEFAULT_HOST,) else f" --target {getattr(args, 'target', DEFAULT_HOST)}"
        if foreign:
            print(
                f"not current -- `xo install-skills{target_flag} --replace` takes over "
                "the directories xo did not write (or move them first)"
            )
        elif check_only:
            print(f"stale -- run `xo install-skills{target_flag}`")
    return 1 if drifted else 0
