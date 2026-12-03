# Changelog

## 0.4.0a1 — 2026-10-14 (alpha)

An alpha release: the redesigned viewer is new and still changing, so
expect rough edges there.

**Viewer**

- **Turns read as a conversation** — a turn page shows its whole thread
  between models: each turn one full-width block (the ask, then the answer
  with the model's avatar and vendor badge, one footer with diff/events
  chips), with a Thread outline and a Turn record pane, "Turn folder"
  (opens Explorer) and "Copy as context". Model names read "Opus 5.5"
- **Ledger tables** — the project list shows readable names, health, the
  last turn and filters; a project's turns table gets stat chips, status and
  model-family filters, status dots, linked parents and quieter error notes
- **Scrollbars follow the theme** — thin and graphite, instead of the
  browser's light default on the dark theme


**Dispatch and models**

- **Codex takes `--model` / `--effort`** — on top of the profile (the flags
  win, probed on codex 0.156.1)
- **Model ids are checked** — a model id must be one plain word, and every
  argument handed to a `.cmd` shim is guarded, so an id like `x&calc` can no
  longer run a command outside the sandbox
- **`model_confirmed` on every turn** — xo reads the vendor's own log after
  a run and records whether it named the model on the turn, correcting a
  guessed codex model to what actually ran
- **`xo doctor` notices aged codex models** — shows each profile's pinned
  model and says when Codex calls it older, no longer offers it, or when a
  profile pins nothing
- **`ask claude --allow-cmd PATTERN` (beta)** — a dispatched claude can run
  pre-approved shell commands and nothing else
- **`ask --trail` (beta)** — a follow-up can read the earlier turns of its
  exchange from disk instead of having them pasted in (codex and claude,
  read-only, needs `--parent`)
- **`default_profiles` in `~/.xo/config.json`** — a codex dispatch with no
  `--profile` or role uses this profile, pinning xo's model when Codex
  Desktop moves the global default
- **Non-ASCII diffs no longer crash `ask --parent` on Windows** — git and
  agent output is decoded as UTF-8

**Upkeep**

- **Daily update check** — the `xo` skill runs `xo update --check --daily`
  on its first action each conversation (GitHub is fetched at most once a
  day) and asks before updating. `xo update` pulls
  fast-forward only (never stashes or resets), reinstalls skills for every
  orchestrator and runs `xo doctor`
- **New ledger columns migrate in place** — no `xo reindex` needed after an
  upgrade

**Upgrading:** run `xo update` (or pull, then
`bin\xo-install-skills.cmd --target all`), then `xo doctor` and update any
codex profile it flags.

## 0.3.0 — 2026-09-22

- **Cowork dispatcher is a tray app** — no console window; a tray icon
  shows idle, running or paused, with Pause/Resume and Quit. It picks up
  jobs the moment they land instead of polling, starts at logon, runs on
  battery, and no longer stops after 8 hours. Job results are written
  crash-safely
- **`xo cowork setup` upgrades in place** — re-registers an outdated task,
  updates the Start Menu shortcut, restarts the dispatcher and confirms
  the new one is alive; `xo doctor` flags an outdated or AC-only task
- **xo-cowork is portable** — names no user, so the same skill works on
  any machine; the scratch project defaults to `C:\dev\scratch`. It is
  opt-in (`install-skills --with xo-cowork`), lives in `extras/cowork/`,
  and reaches Cowork by uploading it to your Claude account
- **Claude recipients start clean** — they no longer inherit the
  operator's MCP servers
- **Viewer "fix" link** — opens Claude Code in the xo clone, pointed at
  the error; errors can be dismissed
- **Viewer app window** — docks as a sidebar and remembers its position
  and theme
- **Follow-ups spelled out** — the xo skill states that every turn is a
  fresh session: `--parent` records lineage only, so the follow-up prompt
  must carry the parent's answer

**Upgrading:** pull, run `bin\xo.cmd cowork setup` on each machine that
uses Cowork, and re-upload xo-cowork to your Claude account.

## 0.2.0 — 2026-09-05

- **Codex as a second orchestrator** — same skill source, rendered per
  host with `xo install-skills --target codex` (or `all`)
- **Claude as a recipient** — streams step events in `xo tail` and the
  viewer, with thinking-token progress
- **Viewer** — ordered by last activity, names agents by model family,
  collapses repeating events, auto-restarts stale servers, single window
- **Model identity on failed turns** — a timed-out or killed dispatch
  still records which model answered
- **Cached input tokens** tracked and shown separately
- **xo-cowork skill** (beta) — drive xo from a Claude Cowork session
  via a file-based dispatcher
- Skill build ids, recursion guard, hardened executable discovery

## 0.1.0 — 2026-08-29

Initial release — turn ledger, synchronous and background dispatch,
Codex and Antigravity adapters, roles, templates, worktrees, the viewer,
and the xo/xo-handoff/xo-setup skills.
