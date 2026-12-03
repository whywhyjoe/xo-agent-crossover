---
name: xo-setup
description: First-time setup of xo on a new Windows machine — check the required tooling (git, Python, Node/npm, the codex CLI with auth), install the skills, and verify end to end. Use when the operator says "set up xo", "install xo on this machine", "get xo working here", or when any xo command fails in a way that smells like missing tooling.
---

# xo-setup — first-time machine setup

xo is Windows-only (its process discipline is built on Windows spawn
flags) and runs on the Python standard library — there is nothing to
`pip install`, ever. What a machine needs: git, Python, Node.js (solely
because the codex CLI is an npm package), the codex CLI logged in, the
repo cloned, and the skills installed. Everything below assumes **x64
Windows** (the original dev machine is ARM64; nothing else is).

Run the checks in order. For anything missing, tell the operator exactly
what to install and stop at anything that needs their account or an
interactive login — never enter credentials for them.

**Bootstrap note:** on a fresh machine you are probably reading this via
the repo's project-level `setup` skill (it ships with the clone precisely
because nothing user-level is installed yet). Step 4 below is what makes
the skills global; everything before it works from the clone alone.

## 1. Core tooling checks

```
git --version
python -c "import sys; print(sys.version_info[:3], sys.executable)"
node --version
npm --version
```

- **git** — any modern version. xo uses it for project keying
  (`git rev-parse`) and for recording branch/sha on every turn. Missing:
  install Git for Windows (gitforwindows.org), defaults are fine.
- **Python 3.14+** — that is what xo is developed and tested against;
  3.12+ will likely run but is untested, say so if you see it. Missing or
  wrong: install from python.org with "Add python.exe to PATH" checked.
  Watch for the Microsoft Store alias: if `python` opens the Store or
  prints nothing, the operator must disable the alias (Settings > Apps >
  Advanced app settings > App execution aliases) or install real Python.
- **Node.js + npm** — any current LTS. Needed only because codex ships
  via npm. Missing: nodejs.org LTS installer, or nvm-windows. On x64
  machines take the x64 build (the one arch trap this project ever hit
  was a wrong-architecture node shadowing a working one on PATH — xo's
  codex adapter probes and skips broken installs, but don't create the
  problem).

## 2. The codex CLI, with auth

```
codex --version
```

- Missing: `npm install -g @openai/codex`, then re-check. xo is verified
  against 0.151.0; a newer version usually works, but if dispatch parsing
  ever breaks, the adapter (`xo/adapters/codex.py`) is where the
  re-verification notes live.
- **Auth is the operator's, interactively.** Run `codex login` yourself?
  No — tell the operator to run it in their own terminal; it opens a
  browser flow against their ChatGPT/OpenAI subscription. xo shells out
  to the CLI and inherits that cached login; it never sees or stores a
  credential. `codex login status` (if the installed version has it)
  confirms; otherwise the end-to-end check in step 5 is the proof.

## 3. Clone the repo

```
git clone https://github.com/whywhyjoe/xo-agent-crossover C:\dev\repos\xo
```

Any path works, but `C:\dev\repos\xo` matches what the xo skill's
invocation section assumes — a different path means editing one line
there (step 4). The repo is private: if the clone is refused, the
operator needs GitHub auth on this machine first (`gh auth login`, or
Git Credential Manager's browser prompt at clone time).

No build step. State lives in `~/.xo`, created on first `xo init` —
nothing is ever written into the projects xo orchestrates.

## 4. Install the skills

One source, rendered per orchestrator. Ask the operator which they use,
or install both:

```
C:\dev\repos\xo\bin\xo-install-skills.cmd                 # Claude Code (default)
C:\dev\repos\xo\bin\xo-install-skills.cmd --target codex  # Codex Desktop / CLI
C:\dev\repos\xo\bin\xo-install-skills.cmd --target all    # both
```

One skill, `xo-cowork`, is opt-in and is never installed unasked: mention
to the operator once that
`C:\dev\repos\xo\bin\xo-install-skills.cmd --with xo-cowork` adds it (a
power-user extra for Cowork sessions, needing its own dispatcher setup),
that they can come back to it later, and do NOT install it unless they say
so — doctor shows it as `[--] optional` until then, which is not a fault.
If they do want it, the install is only half of it: follow with
`C:\dev\repos\xo\bin\xo.cmd cowork setup`, which provisions the dispatcher,
the "xo dispatcher" scheduled task and the scratch anchor on this machine
(idempotent; `--no-task` prints the two task commands instead of running
them, and `--scratch PATH` puts the anchor repo elsewhere).


The Claude target (`~/.claude/skills`, read for every project by the CLI
and the desktop app) gets `xo` (the operating skill), `xo-handoff`, and
`xo-setup` (this one). The Codex target (`$CODEX_HOME/skills`, default
`~/.codex/skills`) gets `xo` rendered for Codex — same protocol, Codex
routing policy. If the clone is NOT at `C:\dev\repos\xo` the installer
rewrites the skill's `bin\xo.cmd` path to this clone on the way in. It
verifies what it wrote, and honors `CLAUDE_CONFIG_DIR` and `CODEX_HOME`.
**Re-run it after any pull that touches `skill/`** — `xo doctor` reports a
stale install (under `skills (claude)` / `skills (codex)`), and
`xo install-skills --check` reports drift without writing.

It never deletes a skill directory it did not write: a target without the
`.xo-managed` marker is reported as `not managed by xo` and left alone. An
xo install from before 2026-09-03 has no marker; take it over once with
`--replace` (`... --target all --replace`). Anything else at that path is
the operator's — ask before replacing it.

**If the skills were installed some other way** — the desktop app's Skills
UI, or an account-level plugin — that is fine, but it only copies files: it
runs no step of this document. Steps 1–3 and 4b still have to be done, and
`xo doctor` (step 5) is how you find out which were skipped. Note also that
such an install and a `~/.claude/skills` install are separate copies, and
neither tracks this clone; re-install after pulling.

## 4b. Provision the codex role profiles

The shipped roles select codex profiles that must exist as files (a
missing codex profile fails open silently, so xo refuses to dispatch
without the file). The CLI creates them:

```
C:\dev\repos\xo\bin\xo.cmd doctor --fix
```

It creates only what is missing, honors `CODEX_HOME`, and never overwrites
an existing profile — so re-running it cannot destroy a model you pinned.
xo ships no model names; the operator edits these files to pin models.

(This used to be a `Set-Content` one-liner here. It clobbered pinned models,
ignored `CODEX_HOME`, and — the reason it moved into the CLI — only ran if
someone read and executed this section, which an install that copies skill
files without running them never does.)

## 4c. Record the machine identity

Handoffs and multi-machine work need to know which machine this is
("To do on LAPTOP-7...", "Sam's machine"). Record it once, in
`~/.xo/machine.json` — written by YOU, not by any xo command:

1. Get the name: `$env:COMPUTERNAME` (PowerShell) or `hostname`.
2. Ask the operator for a one-line description of this machine — owner
   and what it is, e.g. `Alex's arm64 laptop` or `Sam's desktop`.
   Don't invent one; the description is the operator's words.
3. Write the file (create `~/.xo` if it doesn't exist yet):

```json
{
  "name": "LAPTOP-7",
  "description": "Alex's arm64 laptop"
}
```

If the file already exists, show it to the operator and only rewrite it
if they want it changed. The xo CLI never reads this file; the `xo` and
`xo-handoff` skills do.

## 5. Verify

**Free (no quota):** run the test suite from the repo root — it fakes the
agent with python.exe and spends nothing:

```
python -m unittest discover -s tests -t .
```

All tests pass on a healthy machine. Then, from inside any git repository:

```
C:\dev\repos\xo\bin\xo.cmd init
C:\dev\repos\xo\bin\xo.cmd doctor
```

`doctor` probes every agent binary, the codex profiles, the roles, both
skill installs, and the layout, and the last line must read `healthy`. It
needs ONE working agent, not all of them: `[--]` marks an optional
recipient that is not installed (or codex profiles on a codex-less machine,
or the Codex skill on a Claude-only machine) and does not fail the run. `[!!]` names exactly what to fix (usually a step above); `[fx]` is
what `xo.cmd doctor --fix` repairs — the codex profiles. To insist on one
agent by name, `xo.cmd doctor --agent codex` (or `claude`, `antigravity`).

**End to end (spends ~30k input tokens — far under the xo skill's budget
line, so just run it):** from inside any git repository:

```
C:\dev\repos\xo\bin\xo.cmd init
'Say only the word pong.' | C:\dev\repos\xo\bin\xo.cmd ask codex --kind note --sync
```

Success looks like `turn 1: done`, and `xo.cmd show 1` prints `pong`.
An auth failure here means step 2's login is missing — send the operator
to `codex login` and retry. A `refused` (exit 2) is preflight telling you
exactly what is wrong; read its stderr.

## Not needed (yet)

- (Nothing. agy / Antigravity used to be listed here as a later phase; the
  adapter shipped in Phase 5. Install `agy` if you want that reviewer —
  `xo doctor` probes it either way, and it stays optional.)
- **pip, virtualenvs, node_modules** — never. Stdlib only is a hard
  constraint of this project; if a change seems to need a package, the
  change is wrong.
- Note: `xo doctor` (step 5) is the machine-readable version of this
  skill's checks — when it disagrees with this document, trust doctor and
  fix the document.
