"""What every agent adapter provides, and the shapes they trade in.

An adapter is one module per agent CLI: `locate()`, `build_command(spec)`,
`parse_result(turn_dir)`. Vendor quirks -- shim vs exe, flag spellings, JSON
event shapes -- stay inside the adapter; nothing above it knows the
difference between one agent and another.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# The closed set any adapter may put on a command line as an effort. Closed
# on purpose: codex carries it inside a TOML string (`-c
# model_reasoning_effort="high"`). Mirrors `roles.EFFORTS`; spelled here
# because base imports nothing from xo.
EFFORTS = ("low", "medium", "high")

# What a model id may look like, wherever it enters: `ask --model`, a role's
# `model:` key, `config.json` `default_models`, and every build_command as a
# backstop. The id becomes an argv element, and claude and codex start
# through npm `.cmd` shims that hand the whole command line to cmd.exe --
# `subprocess.list2cmdline` quotes only for spaces, so `&`, `|`, `%`, `^`
# and redirects reach cmd.exe as syntax and `x&calc` runs calc OUTSIDE the
# agent's sandbox. Hence an allowlist, not a denylist: letters, digits and
# the punctuation real ids use (`claude-opus-5[1m]`, `gpt-6-sol`,
# `vendor/model:tag`), starting with a letter or digit. Whether the id
# EXISTS is the vendor's call, at zero cost. A vendor shipping an id with a
# new character means extending this pattern and its test, nothing else.
MODEL_ID_MAX = 200
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+\[\]-]*$")


def check_model_id(value) -> str | None:
    """Why `value` is not an acceptable model id, or None when it is."""
    if not isinstance(value, str) or not value:
        return "must be a non-empty string"
    if len(value) > MODEL_ID_MAX:
        return f"is longer than {MODEL_ID_MAX} characters"
    if not _MODEL_ID_RE.match(value):
        return (
            "may use only letters, digits and . _ : / @ + [ ] -, starting "
            "with a letter or digit (a model id is one argv word and must "
            "carry no shell syntax)"
        )
    return None


class DispatchRefused(Exception):
    """A preflight check failed; nothing was written and nothing will run."""


def checked_model(agent: str, model: str) -> str:
    """`model`, or DispatchRefused naming the agent. The build_command
    backstop behind ask's preflight."""
    reason = check_model_id(model)
    if reason:
        raise DispatchRefused(f"{agent} model {model!r} {reason}")
    return model


def checked_effort(agent: str, effort: str) -> str:
    if effort not in EFFORTS:
        raise DispatchRefused(
            f"{agent} effort {effort!r} is not one of {', '.join(EFFORTS)}"
        )
    return effort


@dataclass
class Spec:
    """Everything an adapter needs to build one dispatch command."""

    agent: str
    kind: str
    sandbox: str
    work_dir: Path
    timeout: int
    prompt_path: Path
    turn_dir: Path
    profile: str | None = None
    parent_id: int | None = None
    # Model selection, passed as flags by every adapter with TAKES_MODEL
    # (all three since codex's `-m` / `-c model_reasoning_effort`, probed
    # on 0.156.1). Only values xo chose ride here; see waiter's rebuild.
    model: str | None = None
    effort: str | None = None
    # BETA --trail: the project's turns dir the agent may read.
    trail_dir: Path | None = None
    # BETA --allow-cmd (claude): pre-approved shell command patterns.
    allow_cmds: list[str] | None = None


# The model/effort xo PASSED as flags, written into the turn dir by ask
# (only when something was passed) and read by the waiter's rebuild.
# meta.json's model/effort is what RAN, which for codex can be a value read
# from its own toml and never passed; feeding that back as `-m` would
# override the very profile it came from.
PASSED_FLAGS = "model_flags.json"

# BETA --trail: first line of the header ask writes into prompt.md. The
# waiter re-derives trail_dir from it (no meta/db field for a beta).
TRAIL_MARKER = "## Earlier turns (xo --trail, beta)"


@dataclass
class Result:
    """What an adapter could recover from a finished run.

    Every field is optional on purpose: a crashed or killed agent may have
    produced any subset of them, and the caller decides status from the exit
    code and what is actually on disk, not from this object alone.
    """

    session_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # The part of input_tokens the vendor says came FROM the prompt cache
    # (cache reads). None means the vendor reports no split -- never 0,
    # which would claim "nothing was cached".
    cached_input_tokens: int | None = None
    error: str | None = None
    # The model the vendor says actually ran, when its stream reports one
    # (claude's result object does; codex and antigravity streams do not).
    # Finalize fills meta.model from this only when the dispatch recorded
    # none -- an operator-dispatched model name is never overwritten.
    model: str | None = None


# SQLite integers are signed 64-bit; a count outside that range raises at
# bind time -- AFTER meta.json was finalized, splitting record from index.
MAX_TOKENS = 2**63 - 1


def clean_int(value) -> tuple[int | None, bool]:
    """(value, ok): a token count is a non-negative 64-bit int or absent.

    Vendor JSON is untrusted input. A malformed count (a dict, a bool, a
    string, a negative, a bignum past SQLite's signed-64 range) written
    into the record would poison meta.json and then be rejected by SQLite
    -- splitting the record from the index in a way even the sweep cannot
    repair. Validate at the boundary instead.
    """
    if value is None:
        return None, True
    if isinstance(value, bool) or not isinstance(value, int):
        return None, False
    if not 0 <= value <= MAX_TOKENS:
        return None, False
    return value, True


def clean_str(value) -> tuple[str | None, bool]:
    """(value, ok): a session id is a non-empty string or absent."""
    if value is None or value == "":
        return None, True
    if not isinstance(value, str):
        return None, False
    return value, True


class Adapter(Protocol):
    def locate(self) -> tuple[Path, str]:
        """(binary path, version). Probes candidates and validates each;
        raises DispatchRefused if no working install is found."""
        ...

    def build_command(self, spec: Spec, binary: Path) -> list[str]:
        """argv for one dispatch. Raises DispatchRefused on a bad spec."""
        ...

    def parse_result(self, turn_dir: Path) -> Result:
        """Read raw.jsonl / response.md / stderr.log after the run."""
        ...
