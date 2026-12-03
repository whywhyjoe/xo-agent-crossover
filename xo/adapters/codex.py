"""Adapter for codex-cli. Verified against 0.147.0 and 0.151.0 (2026-08-29).

Facts this module encodes (DESIGN.md "Agent adapters"; re-verify after any
codex upgrade -- if the parser breaks, start here):

- `codex exec --json -s <mode> -C <dir> -o <abs path>`, prompt on stdin.
- No auto-approve flag; `-s/--sandbox` *is* the approval policy.
- JSONL events: thread.started{thread_id} -> turn.started -> item.completed*
  -> turn.completed{usage}. `item.type == "error"` appears on successful
  runs and is not fatal.
- `-o` resolves relative to the child's cwd; always pass absolute.
- A missing `-p <profile>` fails open, silently -- hence the file check.
- **Model and effort ride flags, and they win** (probed 0.156.1,
  2026-10-09): `-p xo-admin -m gpt-6-sol -c model_reasoning_effort="low"`,
  with the profile pinning `gpt-5.6-terra` and config.toml effort `medium`,
  ran gpt-6-sol at low. The stream still names no model; codex's session
  rollout (`$CODEX_HOME/sessions/YYYY/MM/DD/rollout-*-<thread_id>.jsonl`,
  `turn_context.model` / `.effort`) does, and named the flag's values.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

from .. import spawn
from .base import (
    DispatchRefused,
    Result,
    Spec,
    checked_effort,
    checked_model,
    clean_int,
    clean_str,
)

NAME = "codex"
# -m and -c model_reasoning_effort override the profile (see above). A
# role still names a PROFILE for everything else it sets; these flags are
# for a model xo was asked to pass (`--model`, `--effort`).
TAKES_MODEL = True

_VERSION_RE = re.compile(r"\d+\.\d+\.?\S*")
_VERSION_PROBE_TIMEOUT = 60


def codex_home() -> Path:
    override = os.environ.get("CODEX_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".codex"


def profile_path(profile: str) -> Path:
    return codex_home() / f"{profile}.config.toml"


def resolved_model(profile: str | None) -> tuple[str | None, str | None]:
    """(model, effort) codex will use, resolved from its config files.

    Codex's event stream never names the model (verified against 0.151.0),
    so dispatch-time config resolution is the only source: the profile's
    config file wins where it speaks, the base config.toml fills what the
    profile leaves unset -- mirroring codex's own layering. Best effort by
    design: unreadable or model-less config yields None rather than a
    refusal, because this exists to enrich the record, not to gate the run.
    """
    import tomllib

    def read_keys(path: Path) -> tuple[str | None, str | None]:
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None, None
        model = data.get("model")
        effort = data.get("model_reasoning_effort")
        return (
            model if isinstance(model, str) and model else None,
            effort if isinstance(effort, str) and effort else None,
        )

    model = effort = None
    if profile:
        model, effort = read_keys(profile_path(profile))
    base_model, base_effort = read_keys(codex_home() / "config.toml")
    return model or base_model, effort or base_effort


def profile_model(profile: str) -> str | None:
    """The `model` a profile file itself pins, or None (unreadable, invalid,
    or silent -- in which case codex falls through to config.toml, which
    Codex Desktop rewrites whenever its model picker changes)."""
    import tomllib

    try:
        data = tomllib.loads(profile_path(profile).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    model = data.get("model")
    return model if isinstance(model, str) and model else None


def model_catalog() -> list[dict] | None:
    """Codex's own list of the models it offers, or None if unreadable.

    `$CODEX_HOME/models_cache.json` (written by codex and Codex Desktop):
    `{"models": [{"slug", "description", "visibility", "priority", ...}]}`,
    seen 2026-10-09. xo keeps no model list of its own; this is the
    vendor's, read only to tell an operator that a pin has aged.
    """
    try:
        data = json.loads((codex_home() / "models_cache.json").read_text(encoding="utf-8"))
        models = data["models"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(models, list):
        return None
    return [m for m in models if isinstance(m, dict) and isinstance(m.get("slug"), str)]


# Words Codex's own descriptions use for a model it has moved past
# ("Older generation workhorse model.", "Legacy coding model."). "Previous
# generation" is deliberately not one: gpt-6-sol carries it while the only
# newer workhorse could not run on the PATH CLI (2026-10-08).
_AGED_WORDS = ("older", "legacy")


def model_age_note(model: str, catalog: list[dict]) -> str | None:
    """Why `model` looks aged by Codex's own catalog, or None if it doesn't."""
    entry = next((m for m in catalog if m["slug"] == model), None)
    if entry is None:
        return "Codex no longer lists it"
    if entry.get("visibility") != "list":
        return "Codex hides it from its model list"
    description = entry.get("description")
    if isinstance(description, str) and any(w in description.lower() for w in _AGED_WORDS):
        return f"Codex describes it as {description.strip()!r}"
    return None


def current_models(catalog: list[dict]) -> list[str]:
    """The listed, not-aged models, in Codex's own priority order."""
    def rank(entry: dict):
        priority = entry.get("priority")
        return priority if isinstance(priority, int) else 10**6

    return [
        m["slug"] for m in sorted(catalog, key=rank)
        if model_age_note(m["slug"], catalog) is None
    ]


def locate() -> tuple[Path, str]:
    """First codex on PATH that actually runs.

    `shutil.which` alone is not enough: verified on this machine, a broken
    install (wrong-architecture node binary) can sit first on PATH shadowing
    a working one, resolving fine and failing only at run time. So probe each
    candidate with `--version` and take the first that exits 0 with a
    parseable version. The version is recorded on the row anyway, so the
    probe does double duty.
    """
    tried: list[str] = []
    for candidate in spawn.candidates(NAME):
        try:
            probe = subprocess.run(
                [str(candidate), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=_VERSION_PROBE_TIMEOUT,
                creationflags=spawn.CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            tried.append(f"{candidate}: {exc}")
            continue
        match = _VERSION_RE.search(probe.stdout)
        if probe.returncode == 0 and match:
            return candidate, match.group(0)
        detail = (probe.stderr or probe.stdout).strip().splitlines()
        tried.append(f"{candidate}: {detail[0] if detail else 'no version output'}")
    if tried:
        raise DispatchRefused(
            "no working codex install; every PATH candidate failed its "
            "--version probe:\n  " + "\n  ".join(tried)
        )
    raise DispatchRefused("codex not found on PATH")


def build_command(spec: Spec, binary: Path) -> list[str]:
    argv = [
        str(binary),
        "exec",
        "--json",
        "-s",
        spec.sandbox,
        "-C",
        str(spec.work_dir),
        "-o",
        str(Path(spec.turn_dir) / "response.md"),
    ]
    if spec.profile:
        # Backstop only -- preflight already checked. It stays here because a
        # missing profile fails open silently, which is the worst failure mode
        # a dispatch can have: the wrong model runs and nothing says so.
        path = profile_path(spec.profile)
        if not path.is_file():
            raise DispatchRefused(
                f"profile {spec.profile!r} has no config at {path}"
            )
        argv += ["-p", spec.profile]
    # After -p on purpose: the argv reads in the order precedence runs.
    if spec.model:
        argv += ["-m", checked_model(NAME, spec.model)]
    if spec.effort:
        # Interpolated into a TOML string, so the vocabulary is closed
        # (base.EFFORTS) rather than escaped.
        effort = checked_effort(NAME, spec.effort)
        argv += ["-c", f'model_reasoning_effort="{effort}"']
    return argv


# -- `xo tail` command rendering ---------------------------------------------
#
# Codex wraps every command in a full shell invocation --
#   "C:\Program Files\...\pwsh.exe" -Command "git status --short; ..."
# -- which is ~90 identical characters per line before anything meaningful.
# The tail strips the wrapper, marks commands the heuristic cannot vouch
# for with `!` (the operator skims grey noise; the eye catches the mark),
# appends a nonzero exit code, and elides the *middle* of overlong
# commands: the dangerous part of a long command (redirect target, final
# path argument) is disproportionately at the end. Classification always
# runs on the complete wrapper-stripped command -- elision and whitespace
# collapsing are display-only, so nothing a command does can hide in a
# removed middle or behind a newline.
#
# The `!` mark is a SKIM AID, not a security boundary -- the boundary is
# the sandbox the agent runs under (`-s` read-only mode). An unmarked line
# means "looks like plain reads to a deliberately paranoid heuristic",
# not a proof: exotic option abuse on an allowlisted reader (rg --pre,
# git --open-files-in-pager) can still spawn a program unmarked. The
# heuristic errs the other way wherever erring is cheap: unknown commands,
# redirects, and anything that can evaluate code all draw the mark, and
# false positives are fine by design.

# A wrapper is only a wrapper if a payload-carrying flag says so; a bare
# `bash deploy.sh` is a direct invocation and passes through untouched.
# Flags are keyed per shell family -- `/c` means "payload" to cmd.exe but
# is a script path to bash (`bash /c` must not strip).
_POWERSHELL_FLAGS = ({"-command", "-c"}, {"-noprofile", "-nologo", "-noninteractive"})
_CMD_FLAGS = ({"/c"}, {"/d", "/s"})
_POSIX_FLAGS = ({"-c", "-lc"}, {"-l"})
_SHELL_FLAGS = {  # name -> (payload flags, plumbing flags)
    "pwsh": _POWERSHELL_FLAGS,
    "powershell": _POWERSHELL_FLAGS,
    "cmd": _CMD_FLAGS,
    "bash": _POSIX_FLAGS,
    "sh": _POSIX_FLAGS,
    "zsh": _POSIX_FLAGS,
}
# Allowlist, not blocklist: an unrecognized command *should* draw a glance,
# so false positives (marking something harmless) are the cheap direction.
_READ_ONLY = {
    "rg", "ls", "dir", "cat", "type", "head", "tail", "wc", "pwd", "tree",
    "findstr", "where", "which", "grep",
    "get-content", "get-childitem", "get-item", "get-location",
    "select-string", "select-object", "sort-object", "measure-object",
    "format-list", "format-table", "out-string", "test-path",
    "echo", "write-output",
}
_READ_ONLY_GIT = {
    "status", "log", "diff", "show", "rev-parse", "ls-files", "grep",
    "blame", "describe", "shortlog",
}


def _strip_shell_wrapper(command: str) -> str:
    """The inner command a shell wrapper carries, or the input untouched.

    Recognizes a leading (possibly quoted) path whose basename is a known
    shell followed by a payload-carrying flag (`-Command`, `-lc`, `/c`, ...),
    drops the wrapper, and peels one layer of quotes off the payload. A
    shell with no payload flag is a direct invocation (`bash deploy.sh`)
    and passes through whole -- showing too much is safe; hiding a real
    command is not.
    """
    rest = command.strip()
    if rest.startswith('"'):
        end = rest.find('"', 1)
        if end < 0:
            return command
        exe, rest = rest[1:end], rest[end + 1:]
    else:
        parts = rest.split(None, 1)
        exe = parts[0] if parts else ""
        rest = parts[1] if len(parts) > 1 else ""
    name = re.split(r"[\\/]+", exe.strip())[-1].lower()
    if name.endswith(".exe"):
        name = name[:-4]
    flags = _SHELL_FLAGS.get(name)
    if flags is None:
        return command
    payload_flags, plumbing_flags = flags
    saw_payload_flag = False
    rest = rest.strip()
    while rest:
        parts = rest.split(None, 1)
        flag = parts[0].lower()
        if flag in payload_flags:
            saw_payload_flag = True
        elif flag not in plumbing_flags:
            break
        rest = parts[1].strip() if len(parts) > 1 else ""
    if not saw_payload_flag:
        return command
    if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in "\"'":
        rest = rest[1:-1].strip()
    return rest or command


def _is_read_only(command: str) -> bool:
    """True only when every chained segment starts with an allowlisted
    reader, nothing redirects, and nothing can evaluate a subcommand.
    Unknown means False, by design. Heuristic, not proof -- see the module
    comment. Must see the RAW command: newlines are statement separators,
    so they split segments here even though the display collapses them.
    """
    # `>` writes; `$(`/`` ` `` evaluate (PowerShell and bash alike); `<(`
    # runs a process; `{` can carry a PowerShell scriptblock into an
    # allowlisted head (`where { Remove-Item x }`); `::` is a .NET member
    # call (`[IO.File]::Delete(...)`). Any of them disqualifies the whole
    # command. `{` also appears in innocent regexes -- a false mark there
    # is the cheap direction.
    if any(needle in command for needle in (">", "$(", "`", "<(", "{", "::")):
        return False
    for segment in re.split(r"[;|&\r\n]+", command):
        segment = re.sub(r"^\s*\$\w+\s*=\s*", "", segment).strip()
        if not segment or re.fullmatch(r"\$\w+", segment):
            continue  # empty, or a bare variable feeding a pipe
        tokens = segment.split()
        head = tokens[0].lower()
        if head == "git":
            if len(tokens) < 2 or tokens[1].lower() not in _READ_ONLY_GIT:
                return False
            # `git diff --output=f` truncates f; read-only subcommand or not.
            if any(t.lower().startswith("--output") for t in tokens[2:]):
                return False
        elif head not in _READ_ONLY:
            return False
    return True


def _format_command(item: dict) -> str:
    command = _strip_shell_wrapper(str(item.get("command") or "").strip())
    # Classify the full command; collapse and elide only what is shown.
    mark = "" if _is_read_only(command) else "!"
    display = " ".join(command.split())
    if len(display) > 200:
        display = display[:147] + " ... " + display[-48:]
    line = f"[command_execution]{mark} {display}".rstrip()
    exit_code = item.get("exit_code")
    if isinstance(exit_code, int) and not isinstance(exit_code, bool) and exit_code:
        line += f"  -> exit {exit_code}"
    return line


def _input_display(usage: dict):
    """The input count, with the fresh part spelled out when it is known.

    A big input number reads as an alarm when most of it was served from
    the prompt cache, so say so: `2797412 (152548 fresh)`. Only when the
    vendor gave a usable split -- otherwise the line is exactly what it
    always was, whatever the value is (a malformed count still renders
    raw; this is a display line, not a record).
    """
    total = usage.get("input_tokens", "?")
    cached = usage.get("cached_input_tokens")
    if (
        isinstance(total, int)
        and not isinstance(total, bool)
        and isinstance(cached, int)
        and not isinstance(cached, bool)
        and 0 <= cached <= total
    ):
        return f"{total} ({total - cached} fresh)"
    return total


def format_event(event: dict) -> str | None:
    """One human-readable line for a raw.jsonl event, or None to skip it.

    Used by `xo tail`. Codex emits step-granular events (a completed item
    per reasoning block, command, or message -- no token streaming), so a
    line here is one step of visible progress. Unknown event types render
    as their bare type: codex adds types across versions and an unknown
    event is progress worth showing, not an error.
    """
    kind = event.get("type")
    if kind == "thread.started":
        return f"session {event.get('thread_id')}"
    if kind == "turn.started":
        return "turn started"
    if kind == "item.completed":
        item = event.get("item") or {}
        if not isinstance(item, dict):
            return "[item]"
        if item.get("type") == "command_execution":
            return _format_command(item)
        text = item.get("text") or item.get("message") or ""
        text = " ".join(str(text).split())
        # agent_message is the payload the operator is tailing for; steps
        # (reasoning and the like) stay one-line progress ticks.
        cap = 2000 if item.get("type") == "agent_message" else 200
        if len(text) > cap:
            text = text[:cap] + "..."
        return f"[{item.get('type', 'item')}] {text}".rstrip()
    if kind == "turn.completed":
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        return (
            "turn completed  (tokens in/out: "
            f"{_input_display(usage)}/{usage.get('output_tokens', '?')})"
        )
    if kind == "turn.failed":
        return f"turn failed: {event.get('error')}"
    return f"[{kind}]" if kind else None


# -- what ran, from codex's own session record ---------------------------------
#
# The JSONL stream never names the model. `codex exec` also writes a session
# log, `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<ts>-<thread_id>.jsonl`, whose
# head carries `session_meta{payload.id, payload.originator}` and
# `turn_context{payload.model, payload.effort}` -- what actually ran, keyed by
# the thread id the stream already gave us (probed 0.151.0 and 0.156.1). That
# is the answer to "which model answered", not the config files: Codex Desktop
# rewrites config.toml whenever its model picker changes.
_ROLLOUT_HEAD_BYTES = 256 * 1024  # session_meta carries the whole system prompt
_ROLLOUT_HEAD_LINES = 200
_RAW_HEAD_BYTES = 64 * 1024
# Newest-first, so a finished run is in the first folder. The viewer calls
# this on every poll for a model-less turn, so a miss must stay cheap.
_ROLLOUT_DAY_DIRS = 7


def _thread_id(turn_dir: Path) -> str | None:
    with open(Path(turn_dir) / "raw.jsonl", "rb") as handle:
        head = handle.read(_RAW_HEAD_BYTES)
    for line in head.decode("utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            tid = event.get("thread_id")
            return tid if isinstance(tid, str) and tid else None
    return None


def _digit_dirs(parent: Path) -> list[Path]:
    """Subfolders named with digits, newest name first (YYYY/MM/DD are
    zero-padded, so name order is date order)."""
    try:
        with os.scandir(parent) as entries:
            found = [e for e in entries if e.name.isdigit() and e.is_dir()]
    except OSError:
        return []
    return [Path(e.path) for e in sorted(found, key=lambda e: e.name, reverse=True)]


def _run_days(turn_dir: Path) -> list[Path]:
    """The session folders for the run's own date and the days either side
    (codex files by local date, xo stamps UTC), from meta.json's `ts`. Lets
    a turn recovered weeks later still find its record (codex review, turn
    72); the newest-first walk below stays the bounded fallback."""
    import datetime as dt

    try:
        ts = json.loads((Path(turn_dir) / "meta.json").read_text(encoding="utf-8"))["ts"]
        day = dt.date.fromisoformat(str(ts)[:10])
    except (OSError, ValueError, KeyError, TypeError):
        return []
    root = codex_home() / "sessions"
    return [
        root / f"{d:%Y}" / f"{d:%m}" / f"{d:%d}"
        for d in (day, day - dt.timedelta(days=1), day + dt.timedelta(days=1))
    ]


def _rollout_in(folder: Path, suffix: str) -> Path | None:
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if entry.name.startswith("rollout-") and entry.name.endswith(suffix):
                    return Path(entry.path)
    except OSError:
        pass
    return None


def _rollout_path(thread_id: str, turn_dir: Path | None = None) -> Path | None:
    # A literal suffix test, not a glob: the id is vendor input.
    suffix = f"-{thread_id}.jsonl"
    for folder in _run_days(turn_dir) if turn_dir is not None else []:
        found = _rollout_in(folder, suffix)
        if found is not None:
            return found
    scanned = 0
    for year in _digit_dirs(codex_home() / "sessions"):
        for month in _digit_dirs(year):
            for day in _digit_dirs(month):
                if scanned >= _ROLLOUT_DAY_DIRS:
                    return None
                scanned += 1
                found = _rollout_in(day, suffix)
                if found is not None:
                    return found
    return None


def early_model(turn_dir: Path) -> str | None:
    """The model codex's own session record says this run used, or None.

    Trusted only when the record identifies itself as THIS thread
    (`session_meta.payload.id`) and as an `exec` run (`originator ==
    "codex_exec"`); the first `turn_context` decides. Anything missing or
    mismatched is None, never a guess. Bounded and never raises: nothing
    about a turn's outcome may hinge on an enrichment read.
    """
    try:
        thread_id = _thread_id(turn_dir)
        path = _rollout_path(thread_id, turn_dir) if thread_id else None
        if path is None:
            return None
        with open(path, "rb") as handle:
            head = handle.read(_ROLLOUT_HEAD_BYTES)
        trusted = False
        for line in head.decode("utf-8", errors="replace").splitlines()[:_ROLLOUT_HEAD_LINES]:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
                continue
            payload = event["payload"]
            if event.get("type") == "session_meta":
                if payload.get("id") != thread_id or payload.get("originator") != "codex_exec":
                    return None
                trusted = True
            elif event.get("type") == "turn_context":
                model = payload.get("model")
                if not trusted or not isinstance(model, str) or not model.strip():
                    return None
                return model
    except Exception:
        return None
    return None


def parse_result(turn_dir: Path) -> Result:
    """Recover session id, usage, and any terminal error from raw.jsonl.

    Deliberately tolerant of lines it does not recognize: codex adds event
    types across versions, and an unknown event is not a failed run. What a
    *failed* run emits was established empirically (Phase 2 acceptance 4);
    absence of `turn.completed` is the reliable signal.
    """
    result = Result()
    completed = False
    raw = Path(turn_dir) / "raw.jsonl"
    if raw.is_file():
        for line in raw.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            kind = event.get("type")
            if kind == "thread.started":
                session, ok = clean_str(event.get("thread_id"))
                if ok:
                    result.session_id = session
            elif kind == "turn.completed":
                completed = True
                usage = event.get("usage")
                usage = usage if isinstance(usage, dict) else {}
                # Vendor JSON is untrusted: a malformed count written into
                # the record would poison meta.json and be rejected by
                # SQLite, splitting record from index. Fail instead.
                result.input_tokens, in_ok = clean_int(usage.get("input_tokens"))
                result.output_tokens, out_ok = clean_int(usage.get("output_tokens"))
                # Cache READS only -- the part of input_tokens that came
                # from the prompt cache. `cache_write_input_tokens` sits
                # in the same usage object and is read for nothing: a
                # cache write was read fresh and billed as such, so it is
                # not cached input.
                cached, cached_ok = clean_int(usage.get("cached_input_tokens"))
                if cached is not None and (
                    result.input_tokens is None or cached > result.input_tokens
                ):
                    # A part cannot exceed its whole, nor exist without it.
                    cached, cached_ok = None, False
                result.cached_input_tokens = cached
                if not (in_ok and out_ok and cached_ok):
                    result.error = "malformed usage in turn.completed event"
            elif kind == "turn.failed":
                error = event.get("error")
                result.error = (
                    json.dumps(error) if isinstance(error, dict) else str(error)
                )
    if not completed and result.error is None:
        result.error = "no turn.completed event in raw.jsonl"
    return result
