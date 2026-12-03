"""Roles: a preamble prepended to any request, plus dispatch defaults.

`roles/<name>.md` is the second axis next to templates (DESIGN.md "Roles
and templates"): a template is the shape of a request, a role is who the
agent is while answering it. The file is markdown with a small frontmatter
block -- parsed with plain string handling, no YAML dependency:

    ---
    sandbox: read-only
    profile: xo-reviewer
    model: gemini-3.1-pro-high
    effort: high
    ---
    You are a stateless adversarial reviewer...

Key semantics are deliberately per-agent (documented, not fail-open):
`profile` applies only to agents with a profile mechanism (codex);
`model`/`effort` name ANTIGRAVITY models and apply only there -- model ids
are vendor-specific, and a role key must never leak across vendors (a
gemini id reaching a claude dispatch fails the run; observed live). Other
model-taking agents (claude) get a model only from an explicit --model.
A key that does not apply to the dispatched agent is simply not applied --
the file names several worlds so one role works across agents. Explicit
command-line flags always win over role values.

User copies in ~/.xo/roles win over repo defaults, same precedence as
templates.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from . import paths
from .meta import SANDBOXES

KEYS = ("sandbox", "profile", "model", "effort")
EFFORTS = ("low", "medium", "high")


class RoleError(Exception):
    """The role file is missing or malformed; nothing was dispatched."""


@dataclass
class Role:
    name: str
    preamble: str
    sandbox: str | None = None
    profile: str | None = None
    model: str | None = None
    effort: str | None = None


def role_path(name: str) -> Path | None:
    """User copy wins over the repo default; None if neither exists."""
    paths.safe_component(name, "role")
    for root in (paths.roles_dir(), paths.repo_defaults() / "roles"):
        candidate = root / f"{name}.md"
        if candidate.is_file():
            return candidate
    return None


def load(name: str) -> Role:
    path = role_path(name)
    if path is None:
        raise RoleError(
            f"no role {name!r}: looked in {paths.roles_dir()} and the repo "
            "defaults. `xo init` copies the shipped roles."
        )
    # utf-8-sig: a BOM before the opening '---' would otherwise make the
    # whole frontmatter silently parse as preamble text -- and a reviewer
    # role losing its sandbox key is a fail-open, not a formatting nit.
    text = path.read_text(encoding="utf-8-sig")
    lines = text.splitlines()

    fields: dict[str, str] = {}
    body_start = 0
    if lines and lines[0].strip() == "---":
        for index in range(1, len(lines)):
            line = lines[index].strip()
            if line == "---":
                body_start = index + 1
                break
            if not line or line.startswith("#"):
                continue
            key, sep, value = line.partition(":")
            key = key.strip()
            value = value.split("#", 1)[0].strip()
            if not sep or key not in KEYS:
                raise RoleError(
                    f"{path}: unknown or malformed frontmatter line {line!r}; "
                    f"known keys: {', '.join(KEYS)}"
                )
            if key in fields:
                # Last-wins would let a stray second `sandbox:` silently
                # override the first; a declared key appears once or the
                # file is rejected.
                raise RoleError(f"{path}: duplicate frontmatter key {key!r}")
            if not value:
                raise RoleError(
                    f"{path}: frontmatter key {key!r} is declared but empty; "
                    "delete the line or give it a value"
                )
            fields[key] = value
        else:
            raise RoleError(f"{path}: frontmatter never closed with '---'")

    sandbox = fields.get("sandbox")
    if sandbox is not None and sandbox not in SANDBOXES:
        raise RoleError(
            f"{path}: sandbox {sandbox!r} is not one of {', '.join(SANDBOXES)}"
        )
    effort = fields.get("effort")
    if effort is not None and effort not in EFFORTS:
        raise RoleError(
            f"{path}: effort {effort!r} is not one of {', '.join(EFFORTS)}"
        )

    preamble = "\n".join(lines[body_start:]).strip()
    if not preamble:
        raise RoleError(f"{path}: role has no preamble text")

    return Role(
        name=name,
        preamble=preamble,
        sandbox=sandbox,
        profile=fields.get("profile"),
        model=fields.get("model"),
        effort=effort,
    )
