# xo (crossover)

**Multi-model coding orchestration from your terminal.** No APIs, no
servers, no API keys — just the CLI tools you already have.

Send work to Claude, Codex, or Antigravity from whichever agent you're
already in. **One command, any direction.** The exchange is recorded,
the findings come back summarized, and you never leave your session.

> **Windows only** — process management, path handling, and spawn flags
> are all Windows-native. No Linux or macOS support.
>
> **Novice project** — built by someone learning as they go. The code
> works; it is not a model of efficiency or elegance. Contributions and
> issues welcome, patience appreciated.

---

## Why xo

Coding agents don't make it easy to work with each other. You can get
cross-vendor reviews done, but it usually means copying context around,
managing extra branches, or bolting together one-off scripts.

**xo makes it one command.** Say *"have Codex review this branch"* in Claude Code,
or *"have Claude review this"* in Codex, and the round runs itself —
request written, dispatched, response read, findings summarized. Every
exchange is saved as a durable **turn** with prompt, response, tokens,
timing, and the model that actually answered.

## What you get

- **Cross-vendor dispatch** — send work between Claude Code, Codex, and
  Antigravity in either direction, from whichever side you're on
- **Unattended rounds** — the orchestrator's skill handles the full
  cycle; you get a summary when it's done
- **A permanent ledger** — every turn recorded in `~/.xo/`, indexed in
  SQLite, rebuildable from files, searchable next week
- **Background execution** — fire a long task and check back with
  `xo status`; multiple dispatches can run concurrently
- **A live viewer** — a sidebar-friendly browser page with projects,
  threads, event tails, and token rollups, auto-started by every command
- **No footprint in your project** — all state lives in `~/.xo/`;
  nothing is written into the repos xo orchestrates

## Supported tools

| Role | Tool | Notes |
|------|------|-------|
| **Orchestrator** | **Claude Code** (desktop or CLI) | Drives rounds via the xo skill |
| **Orchestrator** | **Codex** (Desktop or CLI) | Same skill source, rendered for Codex |
| **Recipient** | **Codex CLI** | Live event stream while it runs |
| **Recipient** | **Antigravity (agy) CLI** | Step events; jailed, so requests are self-contained |
| **Recipient** | **Claude CLI** | Streams messages, tool calls, and results |
| **Recipient** | **Copilot CLI** | Coming soon |

Models default to whatever the service configures, or what you set in
`~/.xo/config.json`. Override per-request with `--model`. **The model
that actually answered is always recorded** — the ledger names the real
model, not "the default".

## Use cases

- **Code review with rebuttal** — two reviewers on the same commit,
  rebuttals routed back automatically
- **Blind second opinions** — same request to two models that can't see
  each other
- **Plan-attack-execute** — one model plans, another critiques, a third
  builds
- **Background work** — fire a long task, check on it later with
  `xo status`
- **Cheap routing** — send doc updates to a light model with a fixed role

## Setup

See **[SETUP.md](SETUP.md)** for the full walkthrough — installing
Python, Node, the agent CLIs, authenticating, installing skills, and
verifying. **Takes about 10 minutes.**

**Short version:** Python 3.14, Git, Node/npm, at least one agent CLI
(Codex, agy, or Claude), and Windows. No WSL, no tmux.

## Quickstart

```powershell
# clone once
git clone <this repo> C:/dev/repos/xo

# once per machine: profiles + skills
xo doctor --fix
bin\xo-install-skills.cmd --target all

# in any project (writes nothing into the project)
cd C:/dev/repos/some-project
xo init
xo doctor

# manual use
"Review the diff on this branch for concurrency bugs." | xo ask codex --kind review_request
xo status
xo wait 1
xo show 1

# the intended way: just talk to your orchestrator
> have Codex review this branch        (in Claude Code)
> have Claude review this branch       (in Codex)
```

## Commands

| Command | What it does |
|---------|--------------|
| **`xo init`** | Create `~/.xo` and this project's ledger |
| **`xo ask <agent>`** | Dispatch a prompt — `--kind`, `--role`, `--model`, `--effort`, `--from`, `--parent`, `--pin`, `--sync` (background is the default) |
| **`xo status`** | Pending turns plus the last ten; reconciles dead waiters |
| **`xo wait <id>`** | Block until a background dispatch finishes |
| **`xo tail <id>`** | Follow a running turn's event stream |
| **`xo show <id>`** | Print a turn's response |
| **`xo ctx <id>`** | A turn's context — prompt, captured diff, ancestry |
| **`xo install-skills`** | Install skills: `--target claude` / `codex` / `all`; `--check` for drift |
| **`xo doctor`** | Check agents, profiles, roles, skills, and the `~/.xo` layout; `--fix` to auto-repair |
| **`xo reindex`** | Rebuild the index from turn files — the files are the truth |
| **`xo gc`** | Clean up stale pinned worktrees |
| **`xo update`** | Pull this clone's new commits from GitHub (fast-forward only, never stashes), reinstall skills, run doctor; `--check` only reports |

Every command **auto-starts the viewer** and prints its URL.

## Skills

One source per skill, **rendered per orchestrator** by `xo install-skills`
— host-specific passages live in `host:claude` / `host:codex` blocks, so
the protocol is edited once and both hosts get it.

| Skill | What it does |
|-------|--------------|
| **`xo`** | The operating skill — how an orchestrator runs a round unattended |
| **`xo-handoff`** | Save a turn into `.xo-handoffs/` so it travels by git to another machine |
| **`xo-setup`** | First-time setup on a new Windows machine |

Each installed skill carries a **build id**; `xo install-skills --check`
and `xo doctor` report drift between the clone and what's installed.

**Staying current:** the `xo` skill runs `xo update --check --daily` on its
first action in a conversation. Once a day it fetches from GitHub; when new
commits are waiting it lists them and asks you whether to update. It only
pulls when nothing local is in the way (no uncommitted changes to tracked
files, no unpushed commits, on the default branch), then reinstalls the
skills and runs `xo doctor`. The day's result lives in
`~/.xo/update-check.json`.

### Extra: Cowork skill

**`xo-cowork`** lets Claude run xo rounds from a
[Cowork](https://docs.anthropic.com/en/docs/agents-and-tools/claude-code/cowork)
session. In Cowork, Claude has a sandboxed Linux VM but no access to your
Windows shell — so it can't call `xo ask` directly. This skill bridges
that gap: Claude drops `.cmd` job files into `~/.xo/cowork/inbox/`, a
small **tray-icon dispatcher** on your Windows machine runs them (no
console window; pause or quit it from the tray; fine on battery), and
Claude reads the results from `outbox/`. From Claude's side it works
like the regular xo skill — dispatch a review, poll the turn, summarize
the findings — it just uses files instead of a shell.

This is a **power-user extra**, not a core skill — it lives in
`extras/cowork/`, next to the repo's other companions rather than in
`skill/`, which holds the core skill sources. It requires a one-time
dispatcher setup (a scheduled task and a Start Menu shortcut) — the
installer renders this machine's paths into the skill and `xo cowork
setup` does the rest, per machine — and hasn't been tested beyond the
machine it was written on. So it is **optional**: a plain
`install-skills` never installs it. Opt in when you want it —

```powershell
C:\dev\repos\xo\bin\xo-install-skills.cmd --with xo-cowork
```

— then `bin\xo.cmd cowork setup` provisions the bridge on this machine
(the `~/.xo/cowork/` folders, the dispatcher, its scheduled task and Start
Menu shortcut, and the scratch anchor repo); it is idempotent, `--scratch`
moves the anchor, `--no-task` leaves the task to you, and `xo doctor` then
reports the whole bridge under `cowork`. Cowork loads skills from your
Claude account, so also upload `extras/cowork/SKILL.md` through Customize →
Skills, and again after any pull that changes it (see
[extras/README.md](extras/README.md)). And there's no hurry; you can come
back to it later. Until you do,
`xo doctor` and the installer show it as `[--] optional` with that command
in the line, and it never counts as drift. Once installed, plain runs keep
it current like any other skill. Treat it as beta.

## Viewer

**A read-only sidebar for your coding session.** Projects, threads, live
event tails, turn details — all from a localhost browser page over
`~/.xo/`. Auto-started by every xo command; `bin\xo-viewer.cmd` opens it
as a **chromeless Edge app window** narrow enough to dock beside your
editor.

- **Ordered by last activity**, so the freshest work is always on top
- **Names agents by the model that answered** (Gemini, ChatGPT, Claude),
  not the CLI that carried it
- **Collapses repeating events** into dot-counted rows, so a spinning
  agent doesn't flood your feed
- **Turns read as a conversation** — a turn page shows its whole thread:
  each ask and answer as a full-width row with the model's avatar, a thread
  outline, and a record pane (agent, model, sandbox, tokens, files);
  *Copy as context* and *Turn folder* are one click
- **Self-updating** — an autostarted server older than the code is
  stopped and replaced after `git pull`

The viewer is a companion product, not an xo feature — xo works without
it. See [viewer/README.md](viewer/README.md).


## Project layout

```
xo/          Python package (stdlib only, no pip — ever)
bin/         launchers: xo.cmd, xo-viewer.cmd, xo-install-skills.cmd
templates/   per-kind request templates
roles/       per-role preambles and posture
skill/       skill sources, rendered per orchestrator on install
viewer/      the companion page and its server
tests/       the suite — no quota spent (the fake agent is python.exe)
```

**All runtime state lives in `~/.xo/`.** Nothing is written into the
repos xo orchestrates — the sole exception is `.xo-handoffs/`, written by
the *agent* when you ask for a handoff.

Tests: `python -m unittest discover -s tests -t .`

## Status

**Current version: 0.4.0a1 (alpha)** — see [CHANGELOG.md](CHANGELOG.md) for what
shipped. All planned phases (v1–v3) plus the post-v3 cross-model gateway
that made Codex a second orchestrator.

## Roadmap

- **Reliability foundations** — Job Object containment so an agent
  process tree dies with its waiter; doctor checks for the Windows
  process controls xo depends on; an adapter compatibility contract
- **Bounded stateful continuation** — stateful roles (executor, admin)
  resume their vendor session for follow-ups; reviewers stay stateless
- **Model configuration UX** — a single view of what will run per
  agent+role, and a doctor warning for unpinned profiles
- **First-class review rounds** and structured findings, budget and
  concurrency guardrails, ledger search


## Docs

| | |
|-|-|
| **[CHANGELOG.md](CHANGELOG.md)** | What shipped in each version |
| **[SETUP.md](SETUP.md)** | Full setup walkthrough for new machines |
| **[DESIGN.md](DESIGN.md)** | Architecture, constraints, and rationale |
| **[viewer/README.md](viewer/README.md)** | The companion viewer and its rules |

