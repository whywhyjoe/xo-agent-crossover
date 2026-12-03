"""Operator defaults from ~/.xo/config.json, validated before use.

Shared by the argument parser (help text and fallbacks) and ask's dispatch
resolution. Every value from the file is validated before it becomes a
default: argparse does NOT check a default against `choices`, and an
unvalidated value would sail through preflight and only blow up
mid-dispatch. A bad field is ignored in favor of the built-in default,
not propagated.
"""

from __future__ import annotations

import json

from .meta import SANDBOXES

BUILTIN = {
    "default_agent": "codex",
    "default_sandbox": "read-only",
    "default_timeout": 900,
    # Per-agent model to dispatch when neither a flag nor the role picked
    # one, for agents whose CLI would otherwise choose silently. Only
    # antigravity ships one, so an agy dispatch is never at the mercy of
    # agy's own default (its init event names what ran, nested under
    # `init`, and `model_confirmed` checks it). claude is
    # deliberately absent: its vendor-reported model fills the record at
    # finalize, and codex resolves from its own config files.
    "default_models": {"antigravity": "gemini-3.7-flash-high"},
    # Per-agent profile when neither --profile nor the role named one
    # (codex only: models live in profiles). Unset by default; lets the
    # operator pin xo's codex model without touching codex's global config.
    "default_profiles": {},
    # The companion viewer (viewer/README.md): auto-started by every xo
    # command unless switched off here, by XO_NO_VIEWER, or by --no-viewer.
    # Port 12111 is "xo" in ASCII (x=120, o=111): memorable, on no known
    # service list, and below the Windows ephemeral range (49152+), so a
    # collision with anything else is genuinely unlikely.
    "viewer_autostart": True,
    "viewer_port": 12111,
    # When autostart spawns a fresh server it also opens the chromeless
    # Edge app window, once per server lifetime. false = server-only.
    "viewer_open": True,
    # Where a freshly opened app window is put: docked to the right edge
    # of the primary work area, full height, this many pixels wide (the
    # feed layout kicks in below 720). 0 = leave placement to Edge.
    "viewer_window_width": 480,
}

# The anchor repo for repo-less cross-model questions (`xo cowork setup`). A
# fixed path, like the clone's `C:\dev\repos\xo`: `paths.key_for` hashes the
# path, so the same path files scratch turns under the same ledger slug on
# every machine, and the xo-cowork skill can name it once for all of them.
# Module-level so the suite can point it at a temp directory
# (tests/test_phase4.ProjectCase) -- nothing a test runs may create the real
# one.
DEFAULT_COWORK_SCRATCH = r"C:\dev\scratch"


def defaults() -> dict:
    from . import paths

    values = dict(BUILTIN)
    # Read at call time rather than copied into BUILTIN, so a patched
    # DEFAULT_COWORK_SCRATCH takes effect. The anchor repo for repo-less
    # cross-model questions -- a local-only git repo with one empty commit,
    # because the codex CLI refuses to run outside a git directory. It is not
    # an orchestrated project, so "state never goes in a project" is not in
    # play; the ledger files its turns under `paths.key_for(<that path>)`,
    # the same slug any project would get. `xo cowork setup --scratch PATH`
    # writes the override here.
    values["cowork_scratch"] = DEFAULT_COWORK_SCRATCH
    try:
        raw = json.loads(paths.config_path().read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return values
    if not isinstance(raw, dict):
        return values

    if isinstance(raw.get("default_agent"), str) and raw["default_agent"]:
        values["default_agent"] = raw["default_agent"]
    if raw.get("default_sandbox") in SANDBOXES:
        values["default_sandbox"] = raw["default_sandbox"]
    timeout = raw.get("default_timeout")
    if isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0:
        values["default_timeout"] = timeout
    models = raw.get("default_models")
    if isinstance(models, dict):
        # Merge over the builtins so the operator can add or override one
        # agent without restating the rest. An empty-string value clears
        # an entry (back to "let the CLI decide, record nothing").
        merged = dict(values["default_models"])
        for agent, model in models.items():
            if not isinstance(agent, str) or not isinstance(model, str):
                continue
            if model:
                merged[agent] = model
            else:
                merged.pop(agent, None)
        values["default_models"] = merged
    profiles = raw.get("default_profiles")
    if isinstance(profiles, dict):
        values["default_profiles"] = {
            a: p for a, p in profiles.items()
            if isinstance(a, str) and isinstance(p, str) and p
        }
    if isinstance(raw.get("viewer_autostart"), bool):
        values["viewer_autostart"] = raw["viewer_autostart"]
    if isinstance(raw.get("viewer_open"), bool):
        values["viewer_open"] = raw["viewer_open"]
    width = raw.get("viewer_window_width")
    if isinstance(width, int) and not isinstance(width, bool) and 0 <= width < 10000:
        values["viewer_window_width"] = width
    scratch = raw.get("cowork_scratch")
    if isinstance(scratch, str) and scratch:
        values["cowork_scratch"] = scratch
    port = raw.get("viewer_port")
    if isinstance(port, int) and not isinstance(port, bool) and 0 < port < 65536:
        values["viewer_port"] = port
    return values
