"""Adapter for the Claude Code CLI. Verified against 2.1.220 (2026-08-30);
stream-json output verified live against 2.1.259 (2026-09-04, turns 6-8 of
this repo's own ledger: system/init, rate_limit_event, system/thinking_tokens,
assistant tool_use/text/thinking, user tool_result, result; and
`--thinking-display summarized` turning blanked thinking blocks into real
summaries, up to ~18k chars each -- the sandbox, env-scrub and
result-parsing facts below were NOT re-probed on 2.1.259).

Facts this module encodes (DESIGN.md "Agent adapters"; re-verify after any
upgrade -- if the parser breaks, start here):

- `claude` is an npm-style shim trio; the `.cmd` resolves first under
  PATHEXT and execs a bundled native `claude.exe`. Shim spawn discipline
  (CREATE_NO_WINDOW, taskkill /T) applies unchanged.
- Prompt rides stdin with bare `-p`. Output is `--output-format
  stream-json --verbose` (stream-json in print mode requires --verbose):
  one JSON object per line -- {type:"system", subtype:"init", session_id,
  model, tools, ...}, then {type:"assistant", message:{content:[{type:
  "text"|"tool_use", ...}]}} and {type:"user", message:{content:[{type:
  "tool_result", ...}]}} as the agent works, then exactly ONE {type:
  "result", subtype:"success", is_error, result, session_id, usage{
  input_tokens, output_tokens, cache_creation_input_tokens,
  cache_read_input_tokens}, permission_denials, ...} -- the same
  completion record `--output-format json` used to emit alone, so
  `parse_result` reads the result object and ignores the rest. The
  response text is the result's `result` field -- no output-file flag, so
  `parse_result` writes response.md itself. `--no-session-persistence`
  keeps dispatches stateless. Streaming was switched on 2026-09-04 so the
  viewer and `xo tail` show progress (agent messages, tool activity)
  instead of radio silence until the final result; token-level partials
  (`--include-partial-messages`) are deliberately NOT requested -- codex
  is step-granular too, and partials would multiply raw.jsonl for no
  operator-visible gain.
- The init event is the FIRST line of the stream and it names the model
  the session actually loaded -- `{"type":"system","subtype":"init",
  session_id, model, tools, ...}` -- long before any result object exists.
  `early_model` reads it back out of raw.jsonl's head, so a run that never
  reaches a completion record (timeout, failure, orphan) still records who
  answered; `parse_result`'s `modelUsage` remains the better answer for a
  run that finished, because it names the model that did the most work.
- **The environment must be scrubbed.** A dispatch from inside a Claude
  Code session inherits CLAUDE* variables (messaging socket, child-session
  markers); with them present the child intermittently dies with
  0xC0000005. `launch_env` strips every CLAUDE* variable; auth is
  keychain/file-based and unaffected.
- Sandbox mapping (probed): headless default allows file READS without
  prompts; file writes are denied cleanly (recorded in permission_denials)
  -- but an un-allowlisted Bash approval path crashes the CLI outright
  (0xC0000005, deterministic on this dev machine), so Bash must never be
  reachable. read-only -> `--disallowedTools "Bash,Write,Edit,
  NotebookEdit"` (repo files readable, diff must be inlined in the
  request); workspace-write -> `--permission-mode acceptEdits
  --disallowedTools "Bash"` (file-tool writes verified landing, still no
  shell). danger-full-access is REFUSED: `--dangerously-skip-permissions`
  crashed on Bash execution when probed and is unverified; revisit on an
  x64 machine (this dev box runs the bundled exe under ARM64 emulation,
  the suspected source of the instability).
- **MCP servers do not ride into a dispatch.** The denylist covers
  built-in tools only; the operator's MCP servers used to arrive intact
  (turn 7 of this repo's ledger: 386 tools, 359 of them `mcp__`, 12
  servers). `--strict-mcp-config` with no `--mcp-config` yields zero
  servers -- probed live on 2.1.259 (2026-09-04, x64 box): 24 built-in
  tools, `mcp_servers: []`, exit 0, no crash. Passed for every sandbox.
  Hooks and settings-file allowlists are still inherited (see
  `warnings`); the `--restricted` flag 2.1.259 advertises ("removes the
  built-in project and local settings files") is the untested next lever
  for those.
- `--model`/`--effort` exist and take the role/CLI values; no profile
  mechanism, so `--profile` is refused.
- Reported `usage.input_tokens` excludes cache reads/writes; the recorded
  input count sums input + cache_creation + cache_read so quota reads as
  what was actually submitted. `cache_read_input_tokens` -- the part of
  that sum served FROM the prompt cache -- is ALSO recorded on its own as
  `cached_input_tokens`, so a huge submitted figure can be read for what
  it is (mostly cache) instead of as an alarm. Cache creation is not
  cached input: those tokens were read fresh and billed as such.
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

NAME = "claude"
BINARY = "claude"
TAKES_MODEL = True  # model/effort ride flags; no profile mechanism

_VERSION_RE = re.compile(r"\d+\.\d+\.?\S*")
_VERSION_PROBE_TIMEOUT = 60

_READONLY_DENYLIST = "Bash,Write,Edit,NotebookEdit"


def locate() -> tuple[Path, str]:
    """First claude on PATH that actually runs, probed with --version."""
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
            "no working claude install; every PATH candidate failed its "
            "--version probe:\n  " + "\n  ".join(tried)
        )
    raise DispatchRefused("claude not found on PATH")


def build_command(spec: Spec, binary: Path) -> list[str]:
    argv = [
        str(binary),
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        # Hidden flag (declared in the binary, absent from --help; choices
        # summarized|omitted). Opus defaults to omitted, which ships every
        # thinking block with its text blanked; summarized puts a summary
        # in it, which format_event renders as a step tick.
        "--thinking-display",
        "summarized",
        # Subagents (the Task tool) otherwise appear only as one tool_use
        # and one tool_result; this forwards their messages and thinking
        # as assistant/user events carrying parent_tool_use_id, which
        # format_event indents. Flag accepted by 2.1.259 (--version probe);
        # not yet seen live, because no probe has spawned a subagent.
        "--forward-subagent-text",
        "--no-session-persistence",
        # Without this the recipient inherits every MCP server the
        # operator's own Claude configuration declares (386 tools, 359 of
        # them mcp__, on one review). With it and no --mcp-config the
        # session has zero servers. Probed live 2.1.259, 2026-09-04: no
        # crash, 24 built-in tools, `mcp_servers: []`. Every sandbox: the
        # sandbox governs the tree, the operator's connectors are never a
        # recipient's grant.
        "--strict-mcp-config",
    ]
    # BETA --allow-cmd: pre-approved shell patterns. Probed 2026-10-08 on
    # 2.1.280 (DESIGN.md "claude"): an allowlisted command runs headless,
    # an unlisted one is denied cleanly -- the old crash did not reproduce.
    # With an allowlist, Bash stays enabled and only those patterns run.
    allow = [f"Bash({c})" for c in (spec.allow_cmds or [])]
    if spec.sandbox == "read-only":
        argv += ["--disallowedTools",
                 _READONLY_DENYLIST if not allow else "Write,Edit,NotebookEdit"]
        if spec.trail_dir is not None:
            # BETA --trail: read access to the turns dir; the denylist
            # above is what keeps it read-only.
            argv += ["--add-dir", str(spec.trail_dir)]
    elif spec.trail_dir is not None:
        raise DispatchRefused("--trail is read-only only (beta)")
    elif spec.sandbox == "workspace-write":
        argv += ["--permission-mode", "acceptEdits"]
        if not allow:
            argv += ["--disallowedTools", "Bash"]
    else:
        # Probed and crashed (Bash execution under skip-permissions);
        # refusing beats recording a dispatch that dies with 0xC0000005.
        raise DispatchRefused(
            "claude danger-full-access is unverified (Bash execution "
            "crashed the CLI when probed); use workspace-write, or "
            "re-verify on an x64 machine and update the adapter"
        )
    if allow:
        argv += ["--allowedTools", ",".join(allow)]
    if spec.profile:
        raise DispatchRefused(
            "claude has no profiles; select models via a role's "
            "model/effort keys or --model/--effort"
        )
    if spec.model:
        argv += ["--model", checked_model(NAME, spec.model)]
    if spec.effort:
        argv += ["--effort", checked_effort(NAME, spec.effort)]
    return argv


# Documented Claude mechanisms that legitimately ride the environment and
# must SURVIVE the scrub: the headless OAuth token, and the config-dir
# selector that picks which account's credentials load. Everything else
# CLAUDE* is treated as parent-session plumbing.
_ENV_PRESERVE = {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR"}


def launch_env() -> dict:
    """The inherited environment minus parent-session CLAUDE* variables.

    Verified: with a parent Claude Code session's variables present
    (messaging socket, child-session markers), the child intermittently
    dies with an access violation; scrubbed, the same invocation completes
    with clean permission denials. Credential-bearing variables are
    preserved (see _ENV_PRESERVE) -- an automated environment whose only
    auth is CLAUDE_CODE_OAUTH_TOKEN must not lose it to the scrub.
    """
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("CLAUDE") or k in _ENV_PRESERVE
    }


def warnings(work_dir: Path) -> list[str]:
    """Dispatch-time warnings the operator should see on stderr.

    Probed live: a `hooks` block in reachable Claude settings EXECUTES
    during a headless dispatch, straight through the tool denylist. The
    isolation levers (`--settings` with disableAllHooks, CLAUDE_CODE_SIMPLE)
    both crash the CLI on this dev machine (see DESIGN.md), so until they
    are verified on x64 the honest posture is to warn, loudly, whenever a
    dispatch will run with hooks configured.
    """
    import json as _json

    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    user_dir = Path(config_dir) if config_dir else Path.home() / ".claude"
    candidates = [
        user_dir / "settings.json",
        Path(work_dir) / ".claude" / "settings.json",
        Path(work_dir) / ".claude" / "settings.local.json",
    ]
    found: list[str] = []
    for candidate in candidates:
        try:
            data = _json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("hooks") and not data.get(
            "disableAllHooks"
        ):
            found.append(str(candidate))
    if found:
        return [
            "claude dispatches RUN the hooks configured in: "
            + "; ".join(found)
            + " -- xo cannot disable them on this machine (see DESIGN.md); "
            "review those hooks or clear them before trusting read-only"
        ]
    return []


def parse_result(turn_dir: Path) -> Result:
    """Recover session id, usage, and the response from raw.jsonl.

    The single JSON result object is the completion record: exactly one,
    well-formed, `is_error` false and subtype "success", with a non-empty
    `result` text (which becomes response.md). Anything else is a failed
    run with the reason preserved.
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
            if isinstance(event, dict) and event.get("type") == "result":
                outcomes.append(event)

    if not outcomes:
        result.error = "no result object in raw.jsonl"
        return result
    if len(outcomes) > 1:
        result.error = (
            f"{len(outcomes)} result objects in raw.jsonl; the completion "
            "record must be exactly one"
        )
        return result
    outcome = outcomes[0]

    session, session_ok = clean_str(outcome.get("session_id"))
    result.session_id = session
    usage = outcome.get("usage")
    usage = usage if isinstance(usage, dict) else {}
    parts_ok = True
    submitted = 0
    seen_any = False
    cache_read = None
    for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        value, ok = clean_int(usage.get(key))
        parts_ok = parts_ok and ok
        if value is not None:
            submitted += value
            seen_any = True
        if key == "cache_read_input_tokens":
            # One of the three summed components, kept on its own too:
            # it is the part of the submitted total that cost a cache
            # read rather than fresh input. It can never exceed the sum
            # it is part of, so there is nothing further to validate.
            cache_read = value
    from .base import MAX_TOKENS

    if submitted > MAX_TOKENS:
        parts_ok = False  # three valid parts can still sum past the bound
    result.input_tokens = submitted if seen_any else None
    result.cached_input_tokens = cache_read
    result.output_tokens, out_ok = clean_int(usage.get("output_tokens"))
    if not (session_ok and parts_ok and out_ok):
        result.session_id = result.session_id if session_ok else None
        result.input_tokens = None
        result.cached_input_tokens = None
        result.output_tokens = None
        result.error = "malformed completion metadata in result object"
        return result

    result.model = _model_from_usage(outcome.get("modelUsage"))

    if outcome.get("is_error") or outcome.get("subtype") != "success":
        detail = outcome.get("result") or outcome.get("subtype")
        result.error = str(detail) if detail else "result object reports an error"
        return result

    response = outcome.get("result")
    if isinstance(response, str) and response.strip():
        (turn_dir / "response.md").write_text(response, encoding="utf-8")
    else:
        result.error = "empty response in result object"
    return result


def _model_from_usage(model_usage) -> str | None:
    """The model that did the work, from the result object's modelUsage map.

    Verified against claude 2.1.220 (2026-08-30): `modelUsage` maps model
    name -> {outputTokens, canonicalModel, ...}; a run can list several
    models (background/subagent work), so the one with the most output
    tokens is the run's model. `canonicalModel` is preferred over the map
    key ("claude-opus-5" over "claude-opus-5[1m]"). Best effort by design:
    malformed usage yields None, never an error -- the run itself already
    proved fine.
    """
    if not isinstance(model_usage, dict) or not model_usage:
        return None
    best_name, best_out = None, -1
    for name, stats in model_usage.items():
        if not isinstance(name, str) or not name:
            continue
        stats = stats if isinstance(stats, dict) else {}
        out = stats.get("outputTokens")
        out = out if isinstance(out, int) and not isinstance(out, bool) else 0
        if out > best_out:
            canonical = stats.get("canonicalModel")
            best_name = canonical if isinstance(canonical, str) and canonical else name
            best_out = out
    return best_name


def model_from_init(event: dict) -> str | None:
    """The model named by a `system/init` event, or None.

    Only a non-empty string counts: `True`, `7`, `["a"]` and a missing key
    all mean "the stream did not say", never a model name written into the
    record. (`isinstance(x, str)` already excludes bool.)
    """
    if not isinstance(event, dict):
        return None
    model = event.get("model")
    if isinstance(model, str) and model.strip():
        return model
    return None


# The init event is line 1 of the stream; a head this size clears any
# plausible preamble (rate-limit heartbeats, a partial write) without
# reading a multi-megabyte transcript to answer one question.
_EARLY_HEAD_BYTES = 64 * 1024


def early_model(turn_dir: Path) -> str | None:
    """The model this run's stream named, read from raw.jsonl's head.

    "Which model answered" is known as soon as the CLI emits its init
    event -- so a turn that times out, fails, or is orphaned can still
    record it, where `parse_result` (which reads the result object's
    `modelUsage`) has nothing to offer. Bounded: only the first
    _EARLY_HEAD_BYTES are read, decoded with errors="replace", and lines
    that are not JSON objects are skipped -- a killed run can end
    mid-line, and the head can be cut mid-line too. The first
    `system/init` event decides, whatever it says.

    Best effort by design: a missing, unreadable, or nonsense file yields
    None. This never raises -- nothing about a turn's outcome may hinge on
    an enrichment read.
    """
    try:
        with open(Path(turn_dir) / "raw.jsonl", "rb") as handle:
            head = handle.read(_EARLY_HEAD_BYTES)
        for line in head.decode("utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "system" and event.get("subtype") == "init":
                return model_from_init(event)
    except Exception:
        return None
    return None


_TEXT_CAP = 2000  # an agent message is what the operator is tailing for
_STEP_CAP = 200  # tool calls and results stay one-line progress ticks


def _squash(text, cap: int) -> str:
    text = " ".join(str(text).split())
    return text[:cap] + "..." if len(text) > cap else text


def _content_blocks(event: dict) -> list:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


_RESULT_HEAD = 100  # a success result is a glance; the record has the rest

# Which argument says what a tool call IS, per built-in tool (seen live):
# the path for file tools, the pattern for searches, the command for the
# shell, the description for a subagent. Anything else falls back to the
# first argument value, which for unknown tools is usually the right one.
_TOOL_ARG = {
    "Read": "file_path", "Edit": "file_path", "Write": "file_path",
    "NotebookEdit": "notebook_path", "MultiEdit": "file_path",
    "Grep": "pattern", "Glob": "pattern",
    "Bash": "command", "PowerShell": "command",
    "Task": "description", "Agent": "description",
    "WebSearch": "query", "WebFetch": "url",
    "TodoWrite": None, "AskUserQuestion": None,
}


def _tool_call(block: dict) -> str:
    name = str(block.get("name") or "?")
    args = block.get("input")
    args = args if isinstance(args, dict) else {}
    key = _TOOL_ARG.get(name, "")
    if key is None:
        return f"[tool_use] {name}"
    value = args.get(key) if key else None
    if value is None and args:
        value = next(iter(args.values()))
    summary = _squash(value, _STEP_CAP) if value is not None else ""
    if name == "Grep" and isinstance(args.get("path"), str):
        summary = f"{summary}  in {args['path']}"
    return f"[tool_use] {name} {summary}".rstrip()


def _tool_result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        content = " ".join(
            str(b.get("text", "")) for b in content if isinstance(b, dict)
        )
    text = content if content is not None else ""
    # Errors get the full step cap and the `!` mark (see format_event);
    # successes get a glance -- the operator is skimming for the next call.
    return _squash(text, _STEP_CAP if block.get("is_error") else _RESULT_HEAD)


# The two faces of "thinking" in the stream, and their tags. A model-written
# SUMMARY (an assistant `thinking` block under --thinking-display
# summarized) is substance, kept in the record, tagged `[thinking]` like an
# agent message. The `system/thinking_tokens` COUNTER is a live-only pulse
# (pruned by keep_event) and gets its own tag, so nothing downstream has to
# sniff text to tell them apart (a summary opening with dots would flip
# its own styling). The counter line carries the exact integers because
# `estimated_tokens` is cumulative WITHIN a thinking block and restarts at
# each new block, and `estimated_tokens_delta` equals the total on a
# block's first event (both verified on turns 7-8 of this repo's ledger,
# 1275 events, 15 block starts): a consumer that wants one row per block
# needs the total to see a reset and the delta to see a start whose first
# tick already exceeds the previous block's peak.
THINKING_TAG = "[thinking]"
THINKING_TOKENS_TAG = "[thinking_tokens]"


def keep_event(event: dict) -> bool:
    """Whether a raw.jsonl event is worth keeping on disk (waiter._prune_raw).

    The thinking-token counter and the rate-limit heartbeat are live-only:
    useful as a pulse while the run is in flight (format_event renders the
    counter as one `[thinking_tokens] N` line per event), noise in the
    record afterwards -- on one review they were 96% of the lines.
    Everything else is the exchange itself and stays.
    """
    kind = event.get("type")
    if kind == "rate_limit_event":
        return False
    if kind == "system" and event.get("subtype") == "thinking_tokens":
        return False
    return True


def _submitted(usage: dict) -> int | str:
    """Input tokens as actually submitted (input + cache writes + cache
    reads), the same sum `parse_result` records; `?` if unusable."""
    total = 0
    seen_any = False
    for key in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"):
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            continue
        total += value
        seen_any = True
    return total if seen_any else "?"


def _submitted_display(usage: dict) -> str:
    """The submitted total, with the fresh part spelled out when known.

    A submitted figure in the millions reads as an alarm when nearly all
    of it was served from the prompt cache, so say so:
    `2797412 (152548 fresh)`. Silent when the split is unusable -- a
    line that always claimed a split would be worse than one that
    sometimes omits it.
    """
    total = _submitted(usage)
    if not isinstance(total, int):
        return str(total)
    cached = usage.get("cache_read_input_tokens")
    if isinstance(cached, bool) or not isinstance(cached, int):
        return str(total)
    if not 0 <= cached <= total:
        return str(total)
    return f"{total} ({total - cached} fresh)"


def _duration(ms) -> str:
    if isinstance(ms, bool) or not isinstance(ms, (int, float)) or ms < 0:
        return ""
    seconds = int(ms // 1000)
    return f", {seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f", {seconds}s"


def format_event(event: dict) -> str | None:
    """One human-readable line per stream-json event, for `xo tail` and the
    viewer. Step-granular like codex: a message, a tool call, a tool
    result, the final result. None means "skip" (both consumers honour
    it). Unknown types render bare -- the CLI adds event types across
    versions and an unknown one is progress, not an error. An event
    that belongs to a subagent (parent_tool_use_id set; forwarded by
    --forward-subagent-text) is indented under the Task call that
    spawned it.

    Seen live (2.1.259, turns 7-8 of this repo's ledger, 12- and 15-call
    reviews): the CLI emits a `system/thinking_tokens` counter about every
    100 tokens while the model deliberates (161, then 1116 of them), and
    the count restarts with each thinking block. Live, that is the pulse
    the operator watches, rendered `[thinking_tokens] <estimated_tokens>
    +<estimated_tokens_delta>` -- one line per event, the exact
    block-cumulative value and the event's increment, because
    `xo tail` is a log stream people pipe and grep (a dots-per-event
    rendering was tried first and looked like a bug: every tick a new,
    longer line). The viewer collapses those lines into one growing row
    per block on its side. On disk the counters are pruned after the run
    (keep_event), so the record keeps only the summaries. `thinking`
    content blocks arrive BLANKED (signature only) under the default
    display mode and as model-written SUMMARIES under `--thinking-display
    summarized`, which build_command passes: a summary is shown as
    `[thinking] <text>` up to the message cap (2000 chars), never the
    chain of thought, and a message carrying nothing but blanked thinking
    is skipped."""
    line = _format_event(event)
    if line is not None and event.get("parent_tool_use_id"):
        return "    | " + line
    return line


def _format_event(event: dict) -> str | None:
    kind = event.get("type")
    if kind == "result":
        usage = event.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        line = (
            f"result {event.get('subtype')}  (tokens in/out: "
            f"{_submitted_display(usage)}/{usage.get('output_tokens', '?')}"
            f"{_duration(event.get('duration_ms'))})"
        )
        if event.get("is_error"):
            line += "  error"
        return line
    if kind == "rate_limit_event":
        return None  # periodic quota status, not progress (seen live 2.1.259)
    if kind == "system":
        subtype = event.get("subtype")
        if subtype == "init":
            tools = event.get("tools")
            count = f", {len(tools)} tools" if isinstance(tools, list) else ""
            return f"session {event.get('session_id')}  (model {event.get('model', '?')}{count})"
        if subtype == "thinking_tokens":
            total = event.get("estimated_tokens")
            if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
                delta = event.get("estimated_tokens_delta")
                if isinstance(delta, int) and not isinstance(delta, bool) and delta >= 0:
                    return f"{THINKING_TOKENS_TAG} {total} +{delta}"
                return f"{THINKING_TOKENS_TAG} {total}"
            return None
        return f"[system {subtype}]" if subtype else "[system]"
    if kind == "assistant":
        parts = []
        blanked = 0
        unknown: list[str] = []
        for block in _content_blocks(event):
            btype = block.get("type")
            if btype == "text":
                if str(block.get("text", "")).strip():
                    parts.append(f"[assistant] {_squash(block.get('text'), _TEXT_CAP)}")
                else:
                    blanked += 1
            elif btype == "tool_use":
                parts.append(_tool_call(block))
            elif btype == "thinking":
                if str(block.get("thinking", "")).strip():
                    # a real summary (--thinking-display summarized) is
                    # content the operator asked to read: message cap
                    parts.append(f"{THINKING_TAG} {_squash(block.get('thinking'), _TEXT_CAP)}")
                else:
                    blanked += 1
            else:
                # Unknown BLOCK types are progress too (redacted_thinking,
                # server_tool_use, whatever a newer CLI adds): name them
                # rather than vanish -- the same rule as unknown events.
                unknown.append(str(btype or "?"))
        if parts:
            return "  ".join(parts)
        if unknown:
            return "[assistant] " + ", ".join(sorted(set(unknown)))
        # blanked thinking only: deliberately nothing; an empty message: bare
        return None if blanked else "[assistant]"
    if kind == "user":
        parts = []
        for block in _content_blocks(event):
            if block.get("type") == "tool_result":
                mark = "!" if block.get("is_error") else ""
                parts.append(f"[tool_result{mark}] {_tool_result_text(block)}".rstrip())
        return "  ".join(parts) if parts else "[user]"
    return f"[{kind}]" if kind else None
