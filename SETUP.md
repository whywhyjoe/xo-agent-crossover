# Setup

> **Windows only.** xo is built for Windows — its process management and
> spawn flags are Windows-native. There is no Linux or macOS support.

Step-by-step instructions to get xo running. Assumes a Windows machine, a
terminal (PowerShell or cmd), and that you've never done multi-agent
orchestration before.

The whole process takes about 10 minutes. The only step that costs any
model quota is the optional end-to-end test at the very end.

---

## 1. Install the prerequisites

You need three things on PATH before xo itself.

### Git

Any modern version. Check with `git --version`. If missing, install
[Git for Windows](https://gitforwindows.org) — defaults are fine.

### Python 3.14+

```powershell
python -c "import sys; print(sys.version_info[:3])"
```

If this opens the Microsoft Store or prints nothing, disable the Store
alias: Settings > Apps > Advanced app settings > App execution aliases,
toggle off "python.exe". Then install from [python.org](https://python.org)
with **"Add python.exe to PATH"** checked.

xo uses only the standard library — you will never run `pip install`.

### Node.js + npm

```powershell
node --version
npm --version
```

Needed only because Codex ships as an npm package. Install any current LTS
from [nodejs.org](https://nodejs.org). On x64 machines, make sure you grab
the x64 build.

---

## 2. Install at least one agent CLI

xo dispatches to agent CLIs using your existing logins — no API keys.
You need at least one.

### Codex (OpenAI)

```powershell
npm install -g @openai/codex
codex --version
```

Then log in — **you must do this yourself** (xo never sees your credentials):

```powershell
codex login
```

This opens a browser flow against your ChatGPT/OpenAI account. Once done,
xo inherits the cached login automatically.

### Antigravity / agy (Google)

Follow Google's installer for the `agy` CLI. Auth it with whatever flow
Google provides. xo's antigravity adapter picks it up from PATH.

### Claude CLI

If you want Claude as a *recipient* (not just as the orchestrator), install
the Claude CLI. xo's claude adapter dispatches to it in headless mode.

### Copilot CLI (coming soon)

Not yet supported. The adapter is planned.

---

## 3. Clone xo

```powershell
git clone https://github.com/whywhyjoe/xo-agent-crossover C:\dev\repos\xo
```

Any path works — `C:\dev\repos\xo` is what the examples and skill assume.
If you pick a different path, substitute it throughout; step 5 fixes up the
skill's copy of the path for you.

There is no build step.

---

## 4. Set up Codex profiles

xo's roles reference Codex profile files. They must exist even if empty — a
missing Codex profile fails open silently in Codex, so xo refuses to dispatch
without one. The CLI creates them:

```powershell
C:\dev\repos\xo\bin\xo.cmd doctor --fix
```

It creates only what's missing, honors `CODEX_HOME`, and never overwrites an
existing profile — so re-running it can't destroy a model you pinned.

By default, Codex uses whatever model it's configured to use. To pin a
specific model for a role, edit the profile file:

```toml
# ~/.codex/xo-reviewer.config.toml
model = "o3"
```

---

## 5. Install the skill for your orchestrator

The skill is what lets your orchestrator drive xo hands-free ("have Codex
review this branch" in Claude Code; "have Claude review this" in Codex).
One source, rendered per orchestrator; pick the install you want:

```powershell
# Claude Code only (the default; ~/.claude/skills)
C:\dev\repos\xo\bin\xo-install-skills.cmd

# Codex Desktop / CLI only ($CODEX_HOME/skills, default ~/.codex/skills)
C:\dev\repos\xo\bin\xo-install-skills.cmd --target codex

# both
C:\dev\repos\xo\bin\xo-install-skills.cmd --target all
```

The Claude install lands three skills — **xo** (the operating skill),
**xo-handoff** (handoff files that travel by git) and **xo-setup** (this
process, as a skill for future machines) — and Claude Code reads them for
every project, desktop app and CLI alike. The Codex install lands **xo**,
rendered for Codex: the same protocol, plus a routing policy that keeps
Codex's native tasks for Codex-only work and sends Claude Code and
Antigravity work through xo. Codex Desktop picks it up from
`~/.codex/skills/xo/` with no further configuration.

One more ships with the repo and is **not** installed unless you ask:
`bin\xo-install-skills.cmd --with xo-cowork` adds **xo-cowork**, the
power-user extra for Cowork sessions. It lives in `extras/cowork/` rather
than `skill/` — a companion that travels with the repo, not part of xo —
and `extras/README.md` (and the README) has the details. You can add
it later, and until you do it shows as `[--] optional`, never as drift.

If your clone is NOT at `C:\dev\repos\xo`, the installer rewrites the path
inside the skill for you. There is nothing to edit by hand.

**Re-run it after any pull that touches `skill/`.** An installed skill that
has fallen behind the clone describes a CLI you no longer have, which is a
genuinely confusing way to fail. `xo doctor` reports a stale install, and
`xo install-skills --check` (with the same `--target`) reports drift
without writing anything.

**Every installed skill carries a build id.** The installer stamps a line
under the skill's frontmatter, `> xo skill build \`a1b2c3d4\` ...`, a hash
of the skill's content — the same on every machine for the same source,
different the moment the text changes. `xo doctor` and
`xo install-skills --check` print the build id the clone renders. To know
whether an agent is running with the current skill, ask it *"which build
of the xo skill do you have?"* and compare with what `--check` prints.
Agents load skills when a session starts, so after a reinstall the new
build shows up only in a fresh session — which is exactly what the stamp
lets you see.

**The installer never deletes a skill it did not write.** Every install
carries a `.xo-managed` marker. A directory at the target without one —
somebody else's `xo` skill, or an xo install from before the marker existed
(before 2026-09-03) — is reported as `not managed by xo` and left alone.
If it is an old xo install, take it over once:

```powershell
C:\dev\repos\xo\bin\xo-install-skills.cmd --target all --replace
```

**Codex and the `codex` recipient.** From Codex, xo is for reaching Claude
and Antigravity. A dispatch that says `--from codex…` and targets the
`codex` recipient is refused unless it also passes `--self-review`, which
the skill passes only when you asked for a Codex-through-xo round. That is
deliberate: on its first real run the Codex skill sent "have Claude review"
to codex anyway.

**Codex Desktop and `~/.xo`.** xo writes only under `~/.xo`. Codex's
sandbox reads that directory by default but a sandboxed task may ask for
approval before writing there; approve the xo launcher command narrowly.
Do not move `XO_HOME` into the repository to avoid the prompt — state
inside an orchestrated project is exactly what xo promises never to create.

> **Don't install xo through an app's Skills UI.** That uploads a
> point-in-time snapshot to your account which never tracks your clone — and
> the skill hardcodes this machine's `bin\xo.cmd` path, so an account-synced
> copy points at a binary the reading machine may not have. xo drives a local
> CLI or it drives nothing.
>
> The one exception is **xo-cowork**, for Cowork only. Cowork loads skills
> from your Claude account, not from `~/.claude/skills`, so uploading
> `extras/cowork/SKILL.md` (Customize → Skills) is how it gets there. It names
> no user, and on a machine using `C:\dev\repos\xo` and `C:\dev\scratch` no
> machine-specific path either. It is still a snapshot: upload it again after
> any pull that changes `extras/cowork/SKILL.md`.

### Cowork (optional)

Skip this unless you run xo from a [Cowork](https://claude.com/product/cowork)
session. Cowork has no access to your Windows shell, so the `xo-cowork`
skill drives xo through files instead: it drops `.cmd` job files into
`~/.xo/cowork/inbox/`, a PowerShell dispatcher on your machine runs them,
and the results come back in `outbox/`. Two steps, in this order:

```powershell
C:\dev\repos\xo\bin\xo-install-skills.cmd --with xo-cowork
C:\dev\repos\xo\bin\xo.cmd cowork setup
```

`cowork setup` is idempotent — run it again after any pull — and prints one
line per item. It creates `~/.xo/cowork/` (`inbox`, `outbox`, `requests`,
`bin`), copies `dispatcher.ps1` out of the clone (overwriting an older copy,
which is how a pull reaches the dispatcher), creates the **scratch anchor**
— a local-only git repo with a single empty commit, used for cross-model
questions that have no project, because the codex CLI refuses to run outside
a git directory — then registers the Scheduled Task **"xo dispatcher"**
(at logon and every 15 minutes; allowed to start and keep running on
battery; never wakes the machine) and a Start Menu shortcut of the same
name, restarts a running dispatcher so it runs the new copy, and finally
re-renders the installed skill so it carries this machine's clone and
scratch paths. No home directory is ever written into it: job files reach
the xo home through `%XO_HOME%`, so the skill text is the same for every
username.

- `--scratch <PATH>` puts the anchor repo somewhere other than the default
  `C:\dev\scratch` (which files scratch turns under the same ledger slug on
  every machine) and writes
  `cowork_scratch` into `~/.xo/config.json`. This is the **only** time xo
  writes your config; other keys in the file are preserved.
- `--no-task` does everything except the task and the shortcut, and prints
  those commands for you to run yourself. Worth knowing what you are
  agreeing to either way: the dispatcher executes whatever lands in its
  inbox, so **treat inbox write access as shell access** — only you and your
  Cowork session should ever write there.

Once the skill is installed, `xo doctor` grows a `cowork` section — layout,
dispatcher, scheduled task, heartbeat, scratch — and `xo doctor --fix`
repairs everything in it except the task, which stays with `cowork setup`.

---

## 6. Initialize and verify

### Run the test suite (free — no quota spent)

```powershell
cd C:\dev\repos\xo
python -m unittest discover -s tests -t .
```

All tests should pass. They use a fake agent (python.exe) and never call a
real model. A couple may report as *skipped* on a machine that hasn't
finished setup — they say which step is missing rather than failing.

### Initialize xo in a project

From inside any git repository you want to use xo with:

```powershell
C:\dev\repos\xo\bin\xo.cmd init
C:\dev\repos\xo\bin\xo.cmd doctor
```

`doctor` checks everything — agent binaries, Codex profiles, roles, the
installed skills (a `skills (claude)` and a `skills (codex)` section),
layout, and the ledger — and only reads: it never creates or touches the
ledger it inspects. Each line carries one of four markers:

| Marker | Meaning |
|--------|---------|
| `[ok]` | fine |
| `[--]` | optional and not installed — an agent CLI you skipped, Codex profiles on a machine without Codex, or the skills of an orchestrator you do not use (one complete, current install is enough); nothing to do unless you want it |
| `[!!]` | required and failing; the line says what to fix |
| `[fx]` | failing, and `xo.cmd doctor --fix` repairs it |

The last line says `healthy` as long as **one** agent works and nothing is
`[!!]` or `[fx]` — you do not need every CLI. To insist on a particular
agent, name it: `xo.cmd doctor --agent codex` fails unless Codex itself is
ready.

### End-to-end test (optional — spends ~30k input tokens)

```powershell
'Say only the word pong.' | C:\dev\repos\xo\bin\xo.cmd ask codex --kind note --sync
```

Success looks like `turn 1: done`. Then `xo.cmd show 1` should print
`pong`. If it fails with an auth error, go back to `codex login`.

---

## 7. Use it

### From Claude Code (the intended way)

Open Claude Code in any project where you've run `xo init` and say:

> have Codex review this branch

Claude reads the xo skill, writes the request, dispatches it, waits for
the response, and summarizes the findings — no further input needed.

### From Codex Desktop or the codex CLI

With the Codex skill installed (step 5, `--target codex` or `all`), open
the project in Codex and say:

> have Claude review this branch

Codex reads its rendering of the same skill and runs the same round with
mirrored defaults: where Claude Code defaults to the `codex` recipient,
Codex defaults to `claude`; `antigravity` is named from either side. Ordinary Codex-only
work stays in Codex's own tasks; xo is for reaching the other vendors and
for rounds you want recorded. Every dispatch Codex makes carries `--from`
so the turn says who asked — Codex sets no environment marker xo could
read, so without the flag the author is honestly unrecorded, never
mislabelled.

### From the command line

```powershell
# Send a review request
"Review the diff on this branch for bugs." | xo ask codex --kind review_request

# Check on it
xo status

# Wait for it to finish
xo wait 1

# Read the response
xo show 1
```

---

## What lives where

| Path | What's in it |
|------|-------------|
| `~/.xo/` | All runtime state — turns, ledger, config |
| `~/.xo/config.json` | Defaults (agent, sandbox, timeout, models, viewer settings) |
| `~/.codex/*.config.toml` | Per-profile model settings for Codex |
| `~/.claude/skills/xo/` | The skill, rendered for Claude Code (plus `xo-handoff`, `xo-setup`) |
| `~/.codex/skills/xo/` | The same skill, rendered for Codex (only if installed with `--target codex`/`all`) |
| `C:\dev\repos\xo\` | Source code (nothing written here at runtime) |
| Your project directories | Nothing — xo never writes into the projects it orchestrates |

---

## Troubleshooting

**`codex` not found** — `npm install -g @openai/codex`, then open a new
terminal so PATH picks it up.

**`python` opens the Microsoft Store** — disable the Store alias in
Settings > Apps > Advanced app settings > App execution aliases.

**`doctor` says `[fx]` for a profile** — run `xo.cmd doctor --fix`. It
creates the missing `~/.codex/<profile>.config.toml` files and never
overwrites one that already exists.

**`doctor` says `[--]` for an agent** — that CLI is not installed. Fine if
you never dispatch to it; install it (step 2) if you do. `xo.cmd doctor
--agent <name>` turns that line into a hard requirement.

**A turn came back `timeout` saying the agent "may still be running"** —
xo could not confirm the kill. The recorded line names the pid; check Task
Manager (or `tasklist /FI "PID eq <pid>"`) and end it by hand, because it
may still be spending quota. The same line shows in `xo status`, `xo show`,
and the viewer.

**`doctor` says `[!!]` for a skill** — your installed skill has drifted from
the clone, usually after a `git pull`. Run `bin\xo-install-skills.cmd`
(add `--target codex` when the line is under `skills (codex)`).

**`doctor` or the installer says `not managed by xo`** — a skill directory
sits at the target without xo's `.xo-managed` marker: an install from
before 2026-09-03, or a skill you put there yourself. xo will not delete
it on its own. If it is an old xo install, `bin\xo-install-skills.cmd
--target all --replace` takes it over; if it is yours, move it first.

**`doctor` says the ledger has a stale schema** — a field was added to the
turn record (most recently `cached_input_tokens`, 2026-09-04) and the
index in this project predates it. Run `xo.cmd reindex` inside the project once;
it rebuilds `ledger.db` from `meta.json` and loses nothing.

**`doctor` says `[--] xo` under `skills (codex)`** — the Codex rendering
of the skill is not installed. Fine if you orchestrate from Claude Code
only; `bin\xo-install-skills.cmd --target codex` installs it.

**`doctor` says `[--] xo-cowork optional; not installed`** — nothing is
wrong. `xo-cowork` is opt-in and is never installed unasked; the line is
there so you know it exists. Its source is `extras/cowork/`, and
`bin\xo-install-skills.cmd --with xo-cowork` installs it from there
whenever you want it. It is never counted as drift.

**`doctor` says `[--] heartbeat  dispatcher not running`** — never counted
against health; most often it was quit from its tray icon. The Scheduled
Task starts it again at the next logon or 15-minute check, or click
**Start → "xo dispatcher"** to start it now. If it stays down, check the
`scheduled task` line above it — a `[!!]` there means the task is not
registered, runs another dispatcher, or is out of date (for example it
starts only on AC power, so an unplugged laptop never runs it, or it opens
a console window), and `xo.cmd cowork setup` fixes all of them.

**The tray icon.** While the Cowork dispatcher runs it shows a dot in the
notification area: green idle, blue running a job, amber paused. Windows 11
hides new icons behind the ^ overflow; pin it under Settings → Personalization
→ Taskbar → Other system tray icons. Right-click for the outbox, the last
job's output, Pause/Resume and Quit. Pause keeps it running but leaves jobs
queued (it writes `~/.xo/cowork/paused.txt`, so the pause survives a restart
and a Cowork session can see it); Quit stops it until the next logon or
15-minute check.

**Power.** The task never wakes a sleeping machine, and a check that falls
due during sleep is skipped rather than caught up. Awake and idle, the
dispatcher waits on a change notification for its inbox; every 10 seconds it
writes one small heartbeat file and re-lists the inbox as a backstop, and
nothing else runs on a timer.

**Codex asks for approval every time xo runs** — the sandbox needs write
access to `~/.xo`; approve the launcher command narrowly. Never point
`XO_HOME` at the repository to avoid the prompt.

**A turn came back `failed`** — `xo show <id>` prints the recorded reason,
and `xo status` shows it under the row. For the raw evidence behind it, look
in `~/.xo/projects/<key>/turns/<NNNN-...>/` at `stderr.log`, `raw.jsonl`, and
`waiter.log`.

**Auth failures on dispatch** — run `codex login` again. xo inherits the
CLI's cached credentials; it never stores them itself.

**Wrong model running** — check `~/.codex/<profile>.config.toml` for the
role, or pass `--model <name>` on the `xo ask` command.

**`refused: ... already encodes effort`** — with `agy`, reasoning effort is
part of the model id, so `--effort` can't ride alongside `--model`. Pick the
variant instead: `--model gemini-3.7-flash-low`. Nothing was recorded; just
retry.
