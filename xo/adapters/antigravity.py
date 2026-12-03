"""Adapter for Antigravity (agy). Verified against 1.1.22 (2026-08-29).

Facts this module encodes (DESIGN.md "Agent adapters", Phase 5 probes;
re-verify after any agy upgrade -- if the parser breaks, start here):

- agy is a real exe, not an npm shim: the DETACHED_PROCESS hazard does not
  apply, but it spawns tool children, so kill discipline is still
  `taskkill /T` (which spawn.kill_tree already is).
- The prompt cannot ride argv (`-p -` treats "-" as the literal prompt;
  32767-char cap) and cannot ride bare stdin. The stdin mechanism is
  `--input-format stream-json --output-format stream-json`: ONE NDJSON
  user message on stdin, and the session exits 0 at stdin EOF after
  emitting its `result` event. `prepare_stdin` builds that message from
  prompt.md.
- Events out (JSONL, so raw.jsonl works unchanged): init -> step_update*
  -> result. Session id is `conversation_id`. The response TEXT rides the
  `result` event -- there is no `-o` equivalent, so `parse_result` writes
  response.md itself.
- Failure shape: exit 1, `result.status == "ERROR"` with an `error`
  string, empty conversation_id.
- Sandbox mapping (probed, not assumed): headless agy NEVER writes to the
  cwd by default -- writes are silently redirected to its own scratch and
  reported as success -- so read-only is the bare invocation. Only
  `--add-dir <dir>` makes a directory writable; workspace-write and
  danger-full-access both map to `--add-dir <work_dir>
  --dangerously-skip-permissions` (agy has no finer distinction).
- `--print-timeout` takes a Go duration and defaults to 5m; it is pinned
  to the spec timeout so agy's own clock never fires before xo's.
- `--disable-slash-commands` is always passed: a dispatched prompt
  containing `/`-prefixed lines must never expand agy-side skills.
"""

from __future__ import annotations

import json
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

NAME = "antigravity"
BINARY = "agy"
TAKES_MODEL = True  # model/effort ride flags; no profile mechanism
USES_ROLE_MODEL = True  # a role's model/effort keys name agy models

_VERSION_RE = re.compile(r"\d+\.\d+\.?\S*")
_VERSION_PROBE_TIMEOUT = 60

# agy encodes reasoning effort in the model id itself -- gemini-3.7-flash-high,
# gemini-3.1-pro-low, gpt-oss-120b-medium -- and rejects the run outright when a
# separate --effort contradicts it. This is the suffix convention, not a model
# list: xo never hardcodes a model (DESIGN.md, "Profiles, not model names"), and
# the viewer already parses the same suffix to split id from effort.
_EFFORT_SUFFIX_RE = re.compile(r"[-_](low|medium|high)$", re.IGNORECASE)


def locate() -> tuple[Path, str]:
    """First agy on PATH that actually runs, probed with --version."""
    tried: list[str] = []
    for candidate in spawn.candidates(BINARY):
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
            "no working agy install; every PATH candidate failed its "
            "--version probe:\n  " + "\n  ".join(tried)
        )
    raise DispatchRefused("agy not found on PATH")


def build_command(spec: Spec, binary: Path) -> list[str]:
    argv = [
        str(binary),
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        f"{int(spec.timeout)}s",
        "--disable-slash-commands",
    ]
    if spec.sandbox != "read-only":
        # Probed: only --add-dir makes the work dir writable; without it,
        # writes silently land in agy's own scratch. skip-permissions is
        # what makes the grant usable headless (nothing can answer a
        # permission prompt). agy offers nothing between "tree untouched"
        # and "this dir writable", so both write sandboxes map here.
        argv += [
            "--add-dir",
            str(spec.work_dir),
            "--dangerously-skip-permissions",
        ]
    if spec.profile:
        # No profile-file mechanism exists; model selection is flags.
        raise DispatchRefused(
            "antigravity has no profiles; select models via a role's "
            "model/effort keys or --model/--effort"
        )
    if spec.model:
        # agy is a real exe, not a shim, but the id rule is one rule.
        argv += ["--model", checked_model(NAME, spec.model)]
    if spec.effort:
        checked_effort(NAME, spec.effort)
        # Backstop. Preflight refuses this combination before anything is
        # recorded; reaching here means a caller bypassed it, and passing both
        # would burn a turn on an error agy raises at zero tokens.
        conflict = effort_conflict(spec.model, spec.effort)
        if conflict:
            raise DispatchRefused(conflict)
        argv += ["--effort", spec.effort]
    return argv


def effort_conflict(model: str | None, effort: str | None) -> str | None:
    """Why this model and this --effort cannot ride together, or None.

    Capability hook, discovered by getattr like TAKES_MODEL and profile_path.
    Only antigravity implements it: claude takes an orthogonal --model/--effort
    pair, and codex carries effort as its own `-c` override.

    Probed against agy 1.1.22 -- it rejects --effort whenever a model is named,
    in two distinct shapes:

        --model gemini-3.7-flash-high --effort low
          -> "--model gemini-3.7-flash-high conflicts with --effort=low"
        --model claude-sonnet-4-6 --effort low
          -> "--effort is not supported for model claude-sonnet-4-6"

    Effort for agy is chosen by naming the model variant, never by a separate
    flag. Both shapes cost a recorded `failed` turn at zero tokens, so both are
    refused here. A dispatch with no model resolved at all is left alone: xo
    always supplies one from config, so that path is unreachable in practice
    and guessing at it would refuse something never observed to fail.
    """
    if not model or not effort:
        return None
    match = _EFFORT_SUFFIX_RE.search(model)
    if match is None:
        return (
            f"agy does not accept --effort alongside --model {model!r}; "
            "effort is part of the model id, so name the variant you want "
            "instead of passing --effort"
        )
    encoded = match.group(1).lower()
    if encoded == effort.lower():
        return (
            f"model {model!r} already encodes effort {encoded!r}; "
            "drop --effort, it is redundant"
        )
    return (
        f"model {model!r} already encodes effort {encoded!r}, which "
        f"contradicts --effort {effort!r}; drop --effort, or name the "
        f"variant you want with --model "
        f"{_EFFORT_SUFFIX_RE.sub('-' + effort.lower(), model)}"
    )


def launch_cwd(turn_dir: Path, work_dir: Path) -> Path:
    """agy is launched with the TURN DIRECTORY as its cwd, never the project.

    Learned the hard way: agy's runtime keeps working after the dispatch --
    a child re-parented past a `taskkill /T` tree kill and, twenty minutes
    later, its checkpoint machinery ran a bare `git commit` in the cwd it
    had inherited, committing the operator's uncommitted work under their
    own identity. The tool jail does not cover the runtime itself. Since
    the jail means agy cannot see cwd content anyway (reads, writes, and
    commands are all confined or granted only via --add-dir, which is
    absolute), pointing cwd at the turn directory costs nothing and makes
    any such side effect land somewhere harmless and visible.
    """
    return Path(turn_dir)


def prepare_stdin(turn_dir: Path) -> Path:
    """Wrap prompt.md as the one NDJSON user message agy reads from stdin.

    Written next to the prompt so the record shows exactly what the agent
    received.
    """
    turn_dir = Path(turn_dir)
    prompt = (turn_dir / "prompt.md").read_text(encoding="utf-8")
    payload = {
        "event": "user",
        "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
    }
    stdin_path = turn_dir / "stdin.jsonl"
    stdin_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    return stdin_path


_EARLY_HEAD_BYTES = 64 * 1024


def early_model(turn_dir: Path) -> str | None:
    """The model agy's init event names, or None.

    The shape is `{"event":"init",...,"init":{"model":"gemini-3.1-pro-high",
    ...}}` -- nested one level down, which is why it was long read as "agy
    never reports what ran" (checked against every recorded agy turn,
    2026-10-09: it matched the dispatched model each time). Bounded, the
    first init event decides, and it never raises.
    """
    try:
        with open(Path(turn_dir) / "raw.jsonl", "rb") as handle:
            head = handle.read(_EARLY_HEAD_BYTES)
        for line in head.decode("utf-8", errors="replace").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("event") == "init":
                init = event.get("init")
                model = init.get("model") if isinstance(init, dict) else None
                return model if isinstance(model, str) and model.strip() else None
    except Exception:
        return None
    return None


def parse_result(turn_dir: Path) -> Result:
    """Recover session id, usage, and the response from raw.jsonl.

    The `result` event is the completion record: SUCCESS means the run
    finished (its `response` text becomes response.md -- written here,
    because agy has no output-file flag); ERROR carries the failure
    message; absence means the run died before finishing. Tolerant of
    unknown event types, same policy as the codex parser.
    """
    turn_dir = Path(turn_dir)
    result = Result()
    outcomes: list = []
    raw = turn_dir / "raw.jsonl"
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
            kind = event.get("event")
            if kind == "init":
                session, ok = clean_str(event.get("conversation_id"))
                if ok:
                    result.session_id = session
            elif kind == "result":
                # Collect every result event, malformed ones included --
                # the completion record must be exactly one well-formed
                # result, and anything else (a stray second result, a
                # non-dict payload) is a run whose outcome cannot be
                # trusted, not a line to skip.
                outcomes.append(event.get("result"))

    if not outcomes:
        result.error = "no result event in raw.jsonl"
        return result
    if len(outcomes) > 1:
        result.error = (
            f"{len(outcomes)} result events in raw.jsonl; the completion "
            "record must be exactly one"
        )
        return result
    outcome = outcomes[0]
    if not isinstance(outcome, dict):
        result.error = "result event payload is not an object"
        return result

    session, session_ok = clean_str(outcome.get("conversation_id"))
    if session is not None:
        result.session_id = session
    usage = outcome.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    result.input_tokens, in_ok = clean_int(usage.get("input_tokens"))
    result.output_tokens, out_ok = clean_int(usage.get("output_tokens"))
    # `cached_input_tokens` stays None here, deliberately. agy's usage
    # object carries `cache_read_tokens`, but whether it is a PART of
    # input_tokens (as codex's and claude's cache reads are) or a figure
    # beside it is unverified against a live run -- and a wrong reading
    # would make xo report a fresh-input number that is simply false.
    # None means "the vendor reports no split", which is honest; zero
    # would claim nothing was cached. Fill this in only after probing.

    if not (session_ok and in_ok and out_ok):
        result.session_id = result.session_id if session_ok else None
        result.error = "malformed completion metadata in result event"
        return result

    if outcome.get("status") == "SUCCESS":
        response = outcome.get("response")
        if isinstance(response, str) and response.strip():
            (turn_dir / "response.md").write_text(response, encoding="utf-8")
        else:
            # Observed live: when its tools are denied (headless agy is
            # jailed from the real working tree unless granted), the agent
            # gives up and returns SUCCESS with an empty response. An empty
            # review recorded `done` would be a lie; fail it with the cause.
            result.error = (
                "empty response; headless agy cannot see the working tree "
                "or run commands under read-only -- the request must inline "
                "everything the reviewer needs (diff, file excerpts)"
            )
    else:
        error = outcome.get("error")
        result.error = str(error) if error else f"status {outcome.get('status')!r}"
    return result


def format_event(event: dict) -> str | None:
    """One human-readable line for `xo tail`, or None to skip.

    ACTIVE step_updates are streaming fragments and are skipped -- only a
    DONE step is one completed unit of progress. Unknown event types
    render bare: agy adds types across versions and an unknown event is
    progress, not an error.
    """
    kind = event.get("event")
    if kind == "init":
        return f"session {event.get('conversation_id')}"
    if kind == "step_update":
        step = event.get("step_update")
        if not isinstance(step, dict) or step.get("state") != "DONE":
            return None
        text = " ".join(str(step.get("text_delta") or "").split())
        if len(text) > 200:
            text = text[:200] + "..."
        return f"[{step.get('step_type', 'step')}] {text}".rstrip()
    if kind == "result":
        payload = event.get("result") if isinstance(event.get("result"), dict) else {}
        usage = payload.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        line = (
            f"result {payload.get('status')}  (tokens in/out: "
            f"{usage.get('input_tokens', '?')}/{usage.get('output_tokens', '?')})"
        )
        if payload.get("error"):
            line += f"  error: {payload['error']}"
        return line
    return f"[{kind}]" if kind else None
