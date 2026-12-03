# xo — design

A local orchestrator for multi-model coding work. One operator agent (Claude
Code, or Codex Desktop / CLI) dispatches prompts to other agent CLIs (Codex,
Antigravity, Claude), collects the results, and records every exchange as a
durable, queryable turn. It runs on the operator's existing CLI
subscriptions, on Windows, with no services and no dependencies.

This document is self-contained.

## Problem

Cross-model code review by hand looks like this: have one agent write a
review request into a file, open the other agent, point it at the file and
the branch, check it hasn't made its own branch or clone, wait, carry the
review back, and repeat for the rebuttal. In practice the rebuttal gets
skipped, because by then the shuttling costs more than it's worth.

Dispatching to another model isn't hard; `codex exec` is one line. The pain
is that **the operator is the message bus**. Three failures recur:

- **Agents drift off the code under review.** They create branches or
  clones, and two reviewers end up looking at different trees.
- **Handoffs are lossy.** Ad-hoc markdown files; the chain request → review
  → rebuttal can't be recovered a week later.
- **The operator's attention is the bottleneck.** A round that needs three
  prompts from a human eventually gets skipped.

## What xo is for

**Definition of done.** Open Claude Code in any project and say *"have Codex
review this branch."* The full round runs — request written, dispatched,
waited on, response read, findings summarized — with no further operator
input.

The same machinery supports:

- **Adversarial review with a rebuttal round.** Two reviewers on the same
  commit; the operator's agent answers both.
- **Blind second opinions.** The same request to models that can't see each
  other. Agreement is signal; divergence is where to look.
- **Plan → critique → execute**, with the critique pulled by turn id.
- **Unattended long work**, checked on later.
- **Cheap-model admin.** Changelogs, commit messages, doc syncs on a light
  model with a fixed role.
- **Continuity across sessions.** A later session reads a turn and knows
  what was decided and rejected.

## Goals

- One command dispatches, one collects. Background by default.
- Every exchange is a **turn**: who, what kind, in reply to what, against
  which commit, with what sandbox, costing how many tokens.
- Continuity is cheap: a follow-up gets the parent's *artifacts*, not its
  transcript.
- Zero per-project setup; xo writes nothing into the orchestrated project.
- The operator's agent runs a round without being told each step. The skill
  is part of the product, and one source renders for both Claude Code and
  Codex.

## Non-goals

- **Not a platform**: no dashboard, daemon, Docker or message bus. Three
  chosen exceptions, each an operator decision:
  - **The viewer** (`viewer/`, 2026-08-30), a read-only companion page over
    `~/.xo`. Every xo command probes for it, starts it if absent and prints
    the URL. xo never reads from it or waits on it, and works the same with
    it off (`--no-viewer`, `XO_NO_VIEWER=1`, or `viewer_autostart: false`;
    the operator's switches, never an agent's). At most one window:
    `msedge --app=` always creates a new one, so xo finds an existing
    window by its page title (`xo viewer`, kept in step with
    `viewer/index.html` by a test) and focuses it. A server running older
    code than the clone is restarted by the next command: the server
    reports a content hash of the sources it loaded and its own pid, and
    only a server that identifies itself as xo's is ever killed. The one
    write-adjacent feature is the **fix link** beside an error: it opens an
    interactive Claude Code terminal in the xo clone, seeded with a prompt
    about that error. No turn, nothing recorded; gated by same-origin plus
    a per-server token, because any browser tab can POST to localhost. That
    session may repair state under `~/.xo` but never edits source: a code
    fault becomes a `.scratch/FIX-*.md` plan.
  - **Handoff files** (`xo-handoff` skill, alpha). The operator's agent,
    never the xo CLI, writes `.xo-handoffs/` inside the orchestrated repo so
    a turn copy or note travels by git. No xo code knows the folder exists.
  - **The Cowork bridge** (`extras/cowork/`, 2026-09-05). Cowork has no
    Windows shell, so the `xo-cowork` skill drops `.cmd` job files into
    `~/.xo/cowork/inbox/`, a tray dispatcher runs them and writes results to
    `outbox/`. A Scheduled Task starts it at logon and checks every 15
    minutes (on battery allowed, never wakes the machine). **The inbox is
    shell access**, so the bridge is opt-in twice (`--with xo-cowork`, then
    `xo cowork setup` in a terminal the operator started), and only the
    operator and the Cowork session may write there. Repo-less questions
    anchor in a local scratch repo (`cowork_scratch`, default
    `C:\dev\scratch`) because codex refuses to run outside git.
- **Not a memory system.** Agents keep their own context; xo keeps
  handoffs.
- **Not a test runner.** Test output is text in the request.
- **Not for quick questions.** A throwaway question belongs in a terminal,
  not in the ledger.

## Constraints

- **Windows-native**, PowerShell 7; machines are x64 and ARM64. No WSL,
  tmux or `nohup`.
- **Python 3.14, standard library only.** No pip.
- **Subscription auth, not API keys.** xo shells out to vendor CLIs and
  inherits their logins. It never holds a credential.
- **npm-installed CLIs are shims.** `codex` and `claude` resolve to
  `.cmd`/`.ps1` in `%APPDATA%\npm`, which `subprocess` can't spawn by bare
  name. xo resolves the full path against PATH and PATHEXT by hand
  (`spawn.candidates`) and keeps argv a list. Not `shutil.which`: on
  Windows it searches cwd first even with an explicit `path=`, so an
  untrusted repo could supply the "agent". System tools and git go through
  `spawn.system_exe` / `spawn.git_exe` for the same reason.
- **`agy` is a real `.exe`** at `%LOCALAPPDATA%\agy\bin\agy.exe`.
- **Windows caps a command line at 32767 characters.** Prompts go on stdin.

## Layout

Source lives in the repo. State never does.

```
C:/dev/repos/xo/              # this repo
  xo/                         # package
  templates/  roles/          # defaults, copied to ~/.xo on init
  skill/                      # core skill sources (xo, xo-handoff, xo-setup),
                              #   rendered per orchestrator by install-skills
  extras/cowork/              # opt-in Cowork bridge (ships with xo, is not xo)
  viewer/                     # companion page (see its README)
  tests/

~/.xo/                        # all runtime state (override: XO_HOME)
  config.json
  templates/  roles/          # user copies; win over repo defaults
  cowork/                     # the Cowork bridge, if set up
    inbox/ outbox/ running/   #   jobs in, results out, live job identities
    requests/ bin/            #   prompt files, dispatcher.ps1
    heartbeat.txt             #   rewritten every ~10 s while it runs
    paused.txt                #   present while paused from the tray
  projects/<key>/
    ledger.db                 # rebuildable index
    turns/0001-codex-review_request/
      meta.json               # the record of truth for this turn
      prompt.md  response.md  raw.jsonl
      diff.patch              # parented turns: the diff inherited at dispatch
      stderr.log              # the agent's stderr, plus [xo] notes
      xo.log                  # durable copy of the [xo] notes
      waiter.log              # the background waiter's own output
    wt/<sha>/                 # detached worktrees for --pin
```

`<key>` is `<folder-name>-<8 hex of sha1(abs path)>`, where the path is the
git toplevel or, outside a repo, cwd (with a warning). Two clones of one
repo get separate ledgers; that's intended.

## The ledger

**`meta.json` is the truth; SQLite is an index.** Every database field is in
the JSON. `xo reindex` rebuilds `ledger.db` from `turns/*/meta.json`, so
deleting the database loses nothing and any model can read a turn with a
file read. The schema is `xo/db.py` (`SCHEMA`); open with WAL and
`busy_timeout=5000`, because waiters finish concurrently.

**Kinds** are exchange types: `plan_request`, `plan`, `review_request`,
`review`, `rebuttal`, `followup`, `note`. Direction is already in the files.
Extend sparingly.

**Why the less obvious columns:**

- `sandbox`, `profile`, `agent_version`, `model`, `effort`, `author` record
  what *actually ran* and who asked. A missing codex profile fails open
  silently and CLIs change mid-week; without these a row can look right and
  be wrong.
- `model_confirmed`. Three answers exist for "which model ran": what the
  config files suggest, what xo asked for, and what the vendor's own record
  of the run says (claude's and antigravity's init event, codex's session
  log; never the model's answer about itself, which is just "Codex").
  `true`: the vendor's record named the model in `model`. `false`: it named
  another one; `model` keeps the request and xo.log says what ran. `null`:
  nothing named a model. A model xo only guessed from codex's config files
  (which Codex Desktop rewrites whenever its picker changes) is replaced by
  the vendor's record. One rule for every way out of a dispatch:
  `waiter.reconcile_model`. Added 2026-10-09.
- `input_tokens`, `output_tokens`, `cached_input_tokens`. Input is
  everything submitted; cached is the part served from the vendor's prompt
  cache. Fresh input is the difference, computed wherever tokens are shown,
  never stored. A review of this repo submits ~2.7M tokens of which ~150k
  are fresh; the rest is an agentic loop re-sending cached context. `None`
  means the vendor reports no split, never zero.
- `waiter_pid`/`waiter_start`, `agent_pid`/`agent_start`. Windows recycles
  pids, so each pid is stored with its process creation time, captured
  while the process was provably ours. A liveness verdict or a kill needs
  the pair to match.
- `error`: why a non-`done` turn ended that way. `self_review`: whether
  `--self-review` authorized a same-vendor round.

Adding a field means appending it to `FIELDS`, the DDL and
`ADDED_FIELDS`. An existing ledger then gains the column in place the next
time any xo command opens it read-write (`db.ensure_schema`, under the
write lock); old rows read NULL, as their meta.json does. Until 2026-10-09
every new field made every ledger refuse every command until `xo reindex`
ran there, on every machine. Any other drift (a column missing in the
middle, a renamed one) still refuses and needs `xo reindex`.

## Context assembly

**Every turn is a fresh session.** `--parent <id>` records lineage and
freezes the inherited diff as `diff.patch`; it never puts the parent's
answer in front of the recipient. A follow-up's prompt carries the parent's
**artifacts**: its `response.md`, the diff since the parent's commit, and
any test output as text. Never the reasoning chain or a transcript.

`xo ctx <id>` prints what follow-up turn `<id>` inherited (parent
response(s) + the captured diff; `--depth N` widens the ancestor chain and
should stay rare). It needs the follow-up to exist already, so it can't
build that turn's prompt; the skill's Follow-ups section says how to.

Why artifacts: token cost stays flat as rounds accumulate, and replaying
transcripts duplicates what the vendor does natively (a one-line codex
resume measured 25k → 56k input tokens on replay alone).

## Roles and templates

Two separate axes.

- **`templates/<kind>.md`**: the shape of a request (`review_request`,
  `plan_request`: goal, constraints, files in scope, acceptance criteria,
  definition of done). xo's only validation is a tripwire: refuse a payload
  that's empty or byte-identical to the template.
- **`roles/<role>.md`**: a preamble prepended to the request, with a small
  frontmatter (`sandbox:`, `profile:`, `model:`) parsed without YAML.
  `--role reviewer` implies read-only and the `xo-reviewer` profile unless
  overridden. Role `model:` keys are antigravity's; roles never supply
  claude a model.

**Profiles, not model names.** xo never hardcodes a model. A role names a
vendor profile; when models change, the vendor config changes and xo
doesn't. Codex profiles are `$CODEX_HOME/<name>.config.toml`, selected
with `-p`. A missing one fails open silently, so xo refuses to dispatch
without the file. A bare antigravity dispatch gets `default_models` from
`~/.xo/config.json`, so the record always names what ran. `--model` /
`--effort` on `ask` override for one dispatch, for every agent; codex takes
them as `-m` / `-c model_reasoning_effort` on top of its profile. A
`default_models.codex` key stays inert: codex's default is a profile
(`default_profiles`).

**A model id is one allowlisted argv word** (`adapters.base.check_model_id`:
letters, digits, `. _ : / @ + [ ] -`, starting with a letter or digit).
claude and codex start through npm `.cmd` shims that hand the command line
to cmd.exe, so `x&calc` would run outside the agent sandbox. `ask` checks
whatever the dispatch would carry (flag, role key, config default) before
anything is written, and every `build_command` checks again. Whether an
id exists stays the vendor's call. The general rule sits under it:
`spawn.launch` refuses ANY argument holding `& | < > ^ %` or a control
character when argv[0] is a `.cmd`/`.bat` shim (`spawn.SHIM_HAZARDS`;
`list2cmdline` quotes only for spaces, and `%VAR%` expands even in
quotes) -- model ids, `--allow-cmd` patterns (also refused early in
`ask`), and paths such as a work dir named `R&D`. No argument xo builds
needs them; refusing beats escaping across cmd.exe's two parse passes.

**Aged pins are doctor's to notice, not xo's to fix.** Models ship
constantly; a codex profile's `model = "…"` line is the whole fix, and
nobody notices it is due. Doctor's `codex profiles` section shows each
profile's pin and adds a `[--]` line when Codex's OWN catalog
(`$CODEX_HOME/models_cache.json`) calls that model older or legacy, hides
it or no longer lists it (naming the current ones), or when a profile pins
nothing and so follows Codex Desktop's picker. xo keeps no model list;
"previous generation" is not flagged (2026-10-09: the newest workhorse
could not run on the PATH CLI).

**Postures.** Stateless roles (reviewer, planner) get a fresh session,
artifacts only, read-only, and ideally a pinned worktree. Stateful roles
(executor, admin) also get a fresh session plus artifacts today; bounded
native resume for them is on the roadmap.

Sandbox defaults to `read-only`; `--write` opts in.

## Worktree discipline

With `--pin <sha>`, reviewers never see the live tree:

```
git worktree add --detach ~/.xo/projects/<key>/wt/<sha> <sha>
```

Two reviewers on one round get the same sha, so disagreement is about the
code, not about what they were looking at. This fixes "the agent made its
own branch" structurally. `--pin` is read-only: worktrees are shared per
sha, so a write-granted turn would contaminate every later pinned
dispatch. `xo gc` removes stale worktrees and never touches turns.

## Dispatch on Windows

A small waiter (`python.exe`, launched with `DETACHED_PROCESS`, safe because
it's a real exe) spawns the agent with `CREATE_NO_WINDOW`, stdin from `NUL`,
stdout/stderr to files in the turn directory, records both pids, waits with
a timeout, and finalizes `meta.json` and the row. `xo wait` polls the row;
`xo status` marks `pending` rows whose waiter is dead as `orphaned`.
`--sync` runs the same tail inline, but it skips the waiter's
meta-rebuilt command, so background dispatch is the real test.

**Never pass `DETACHED_PROCESS` to a shim-backed CLI.** The npm `.cmd` shim
needs a console; without one, redirected handles never reach the node
child, the process exits 0, and the output files are empty.

**Kill the tree, not the process.** `Popen.kill()` on a shim orphans the
node child, which keeps burning quota. Use `taskkill /PID <pid> /T /F`;
`Popen.kill()` is only the last resort after that fails, and a turn ended
that way is recorded as unconfirmed. Descendants that re-parented beyond
the recorded tree stay out of reach (see antigravity below).

**Decode git and agent output as UTF-8** (`encoding="utf-8",
errors="replace"`), never the locale code page: under cp1252 a non-ASCII
diff killed the reader thread and crashed `ask --parent`. `tasklist`,
`schtasks` and PowerShell are the exception: they write the Windows code
page, so they keep the locale decoding with `errors="replace"`. Note that
`tests/test_phase2.py::AskFlow` diffs this clone's own working tree, so a
red AskFlow run can be your own uncommitted edits, not the code.

### The Cowork dispatcher (`extras/cowork/dispatcher.ps1`)

A Windows Forms tray app launched through `conhost --headless` (no window),
picking jobs up with a FileSystemWatcher, heartbeat every 10 s, no idle
exit. The task is registered from XML (`cowork_cmd.task_definition`). Traps
found building it:

- **`conhost --headless` is undocumented** (Windows 10 1809+). If a build
  drops it, the task and shortcut launch nothing and doctor still says ok.
  The fallback is `powershell -WindowStyle Hidden` (a brief flash); change
  `launch_arguments`, `conhost_exe` and `task_problems`' "shows a console
  window" check together.
- **Everything runs on the one UI thread**: the timer, both watchers
  (through `SynchronizingObject`) and menu clicks all call `Invoke-Tick`.
  Never move work to another thread (it has no PowerShell runspace), and
  never `Start-Sleep` in a callback (it freezes the tray and every queued
  event).
- **`NotifyIcon.Text` throws past 63 characters.** `Update-Tray` truncates.
- **Process identity is pid + creation time (FILETIME) everywhere**:
  `running/<name>.pid`, the heartbeat, `cowork_cmd.same_start`. .NET
  `StartTime.ToFileTimeUtc()` can be exactly one hour off in the repeated
  DST hour, and `same_start` accepts that one offset. Don't "simplify" it
  to `==`.
- **Completion is ordered; exit.txt lands last and whole.** The exit code
  goes to `.exit.tmp`, stderr is copied, the job moves to `outbox/`,
  `running/<name>.pid` is deleted, and only then is `.exit.tmp` renamed to
  `exit.txt`. A failed step is retried; a stopped dispatcher leaves the
  state in the files and the next start finishes it
  (`Restore-Publications`). Accepted gap: dying mid-stderr-copy can repeat
  a fragment on restart.
- **A failed claim returns; it doesn't retry** (`Start-NextJob`). The writer
  may still hold the file, and retrying spins. The watcher includes
  LastWrite, so the writer closing the file is the retry.
- **IgnoreNew only covers the task's own instance.** A dispatcher started
  from the Start Menu isn't it, so each 15-minute trigger launches a
  PowerShell that finds the mutex held and exits. Harmless.
- **The heartbeat threshold lives in three places**:
  `cowork_cmd.HEARTBEAT_FRESH`, the skill's preflight step and the
  dispatcher's `$IdleTickMs`. Change one, change all three.
- **`XO_DISPATCHER_STOP_GRACE` / `_STARTING_GRACE` / `_STDERR_CHUNK`** exist
  so the suite can exercise those paths in seconds. They aren't operator
  settings.

## Hard rules

1. Stdin from `NUL` on every dispatch. Without it some CLIs abort and some
   hang forever, silently burning quota.
2. Know each CLI's approval model; don't assume a flag. Verify with
   `--help` and stamp the version below.
3. Always set a timeout (default 900 s). On timeout, kill the tree and
   record whether the kill was *confirmed*; a process that may have survived
   is named by pid in `error`, never assumed dead.
4. Reviewers get read-only where the CLI offers it.
5. `xo status` before spawning more. Parallel sessions drain subscription
   quota fast.
6. Record what actually ran: version, profile, model, sandbox, tokens.
7. A recipient never dispatches. The waiter stamps `XO_DISPATCHED_TURN=<id>`
   into every agent's environment and `xo ask` refuses when it finds it.

## Orchestrators

Claude Code was the first orchestrator. Codex Desktop can't send work to
Claude Code or Antigravity at all, so since 2026-09-03 xo fills that gap
from Codex too, with the same commands, ledger and viewer.

- **One skill source, two renderings.** `skill/xo/SKILL.md` carries the
  protocol once; host-specific passages sit in `<!-- host:claude -->` /
  `<!-- host:codex -->` … `<!-- /host -->` blocks resolved at install time
  (`skills_cmd.render_host`). A malformed block is an install error, never
  a half-rendered skill. `install-skills --target claude|codex|all` writes
  to the host's skills directory; each install carries a `.xo-managed`
  marker, and a directory without it is reported, never deleted, unless
  `--replace`. **Only `xo` goes to Codex** (`skills_cmd.CODEX_SKILLS`):
  xo-handoff runs real `git push`/`pull`, unprobed under Codex's sandbox,
  and Codex already shortens skill descriptions when too many are
  installed. `xo-setup` stays Claude-only because it installs xo itself.
- **Routing and defaults mirror.** From Codex, native Codex work stays
  native; Claude and Antigravity recipients and recorded rounds go through
  xo. Where the Claude rendering defaults to the `codex` recipient, the
  Codex rendering defaults to `claude`, and a bare `xo ask` whose `--from`
  names Codex does the same (`ask_cmd.default_agent`). Codex's sandbox may
  need a narrow approval to write `~/.xo`; relocating `XO_HOME` into a repo
  to dodge it is forbidden.
- **Author attribution is honest or absent.** `--from`, else `XO_AUTHOR`,
  else `claude-code` when the `CLAUDECODE` marker is present, else nothing.
  Codex sets no environment marker on Windows (probed with `codex sandbox`)
  and passes through an inherited `CLAUDECODE`, so the Codex skill passes
  `--from` on every dispatch and a forgotten one is recorded as unrecorded.
- **Recursion.** The hard boundary is the sandbox: a read-only codex
  recipient can't write anywhere, a workspace-write one can't reach
  `~/.xo`, claude recipients have no shell, antigravity is jailed. Only
  codex under danger-full-access could dispatch, and that's the operator's
  explicit choice. Two soft guards sit on top: hard rule 7 (the refusal
  deliberately doesn't say how to bypass it; it stops accidental loops, not
  a hostile recipient), and `--self-review`: a `--from codex…` author
  sending to `codex` is refused unless the operator asked for a
  same-vendor round. Codex-only by design; from Claude Code, `ask claude`
  as a blind third reviewer stays free.
- **Progress vocabulary.** xo exposes the recipient's event stream:
  progress events, agent messages, tool activity, and vendor-written
  thinking summaries. Never hidden reasoning, and skills and docs never
  call it that.

## CLI surface

```
xo init                        # ~/.xo layout, project dir, ledger, copy defaults
xo doctor [--fix] [--agent <name>] [--host claude|codex]
                               # agents, versions, profiles, skills, layout, ledger,
                               # cowork; healthy with one working agent and one
                               # complete skill install; --fix creates missing
                               # codex role profiles
xo install-skills [--target claude|codex|all] [--check] [--replace]
                  [--with <name>|all]
                               # render skill/ per orchestrator; --with installs an
                               # optional skill (xo-cowork), kept current afterwards
xo cowork setup [--scratch PATH] [--no-task]
                               # provision the Cowork bridge: folders, dispatcher,
                               # task + Start Menu shortcut, scratch repo; upgrades
                               # an outdated task in place; --no-task prints the
                               # commands instead
xo ask <agent>[,<agent>]       # prompt on stdin or --prompt-file; prints ids
      --kind --parent --role --profile --model --effort --sandbox|--write
      --work-dir --pin <sha> --timeout --sync --template
      --from <who> --self-review
xo wait <id> [--timeout]
xo tail <id> [--follow]        # humanized agent event stream
xo show <id> [--meta]
xo ctx <id> [--depth N]        # what follow-up <id> inherited
xo status
xo reindex
xo gc [--days N]
```

## Agent adapters

One module per agent: `build_command(spec) -> list[str]` and
`parse_result(turn_dir) -> Result` (it needs the final message, the JSONL
and stderr together). Vendor quirks stay inside the adapter.

An adapter may provide `format_event(event) -> str | None`, one human line
per raw.jsonl event for `xo tail` and the viewer. The codex renderer shows
agent messages up to 2000 chars and steps as one-liners; command lines lose
their shell wrapper, are middle-elided when long, and are prefixed `!` when
a read-only heuristic can't vouch for them. The `!` is a skim aid, not a
security boundary; the sandbox is the boundary. It's allowlist-based and
deliberately paranoid; false positives are fine.

Every fact below was confirmed by running the CLI, not from docs.
Re-verify after upgrading a CLI; if a parser breaks, start here.

### codex — verified against codex-cli 0.147.0 and 0.151.0 (2026-08-29)

- `codex exec --json -s <mode> -C <dir> -o <abs path>`, prompt on stdin;
  `-p <profile>` selects a profile. No auto-approve flag: `-s` *is* the
  approval policy.
- JSONL: `thread.started{thread_id}` → `turn.started` → `item.completed`* →
  `turn.completed{usage}`. Session id is `thread_id`. `item.type ==
  "error"` appears on successful runs and isn't fatal.
- `-o` resolves relative to the child's cwd; pass it absolute.
- A failed run (bad model): exit 1; `thread.started` still arrives, then a
  top-level `{"type":"error"}` and `turn.failed{error.message}` holding the
  API error as a string. No `turn.completed`; `-o` writes nothing.
- `codex exec resume <id>` rejects `-s`, `-C`, `-p` and `--add-dir`.
- `-m <model>` and `-c model_reasoning_effort="<low|medium|high>"`
  override the profile and config.toml (0.156.1, 2026-10-09: `-p xo-admin
  -m gpt-6-sol -c model_reasoning_effort="low"`, profile pinning
  gpt-5.6-terra, ran gpt-6-sol at low). xo puts them after `-p`.
- The stream never names the model, so at dispatch xo records it from the
  config files (`resolved_model`), per field, for whatever was not passed.
  The waiter rebuilds argv from `model_flags.json` (the values ask PASSED),
  never from `meta.model`, which may be a toml read.
- Codex's session log names what ran:
  `$CODEX_HOME/sessions/YYYY/MM/DD/rollout-<ts>-<thread_id>.jsonl`, first
  `turn_context.model` / `.effort` (matched the flags in the probe).
  `early_model` reads it after the run, trusting it only when
  `session_meta.payload.id` is the stream's `thread_id` and `originator` is
  `codex_exec`; it searches the newest 7 day folders only (the viewer calls
  it on every poll for a model-less turn).

### antigravity — verified against agy 1.1.22 (2026-08-29)

- A real exe, not a shim, but it spawns tool children, so kill with
  `taskkill /T`.
- **`-p -` doesn't read stdin**; `-p` takes the prompt as argv, which hits
  the 32767-char cap. The stdin mechanism is `--input-format stream-json
  --output-format stream-json`: one NDJSON message per line,
  `{"event":"user","message":{"role":"user","content":[{"type":"text","text":"…"}]}}`.
  The session exits 0 on stdin EOF after its `result`.
- Events: `init{conversation_id, cwd, tools, permission_mode}` →
  `step_update{step_index, state, step_type, text_delta, usage?}` →
  `result{conversation_id, status, response, error?, duration_seconds,
  num_turns, usage{input_tokens, output_tokens, thinking_tokens,
  cache_read_tokens, total_tokens}}`. The response text rides `result`;
  the adapter writes `response.md`. Session id is `conversation_id`.
- **Headless agy is jailed from the real tree.** By default reads don't see
  cwd, writes are silently redirected to agy's own scratch and reported as
  success, and `run_command` is denied. `--dangerously-skip-permissions`
  runs commands, but inside agy's workspace. `--add-dir <dir>` is the only
  door, and it opens read and write together. When its tools are denied,
  agy returns `SUCCESS` with an empty response; the adapter records that
  as `failed`. So: read-only → the bare invocation, and the request must be
  self-contained (diff and excerpts inlined); workspace-write and
  danger-full-access → `--add-dir <work_dir>
  --dangerously-skip-permissions`.
- **The agy runtime can outlive the dispatch.** A child that re-parented
  past `taskkill /T` was still running 20+ minutes later. The orphan sweep
  can't reach it (its pid was never recorded), so xo launches agy with cwd
  = the turn directory (`launch_cwd`): anything a leftover does lands
  somewhere harmless and visible.
- `--print-timeout` takes a Go duration (`15m`) and defaults to 5m; xo's
  timeout accounts for it.
- **`--effort` can't ride with `--model`**: effort is part of the model id
  (`gemini-3.7-flash-high`), and agy rejects the pair at 0 tokens. xo
  always resolves a model for agy, so preflight refuses `--effort`
  (`effort_conflict`).
- A bad `--model`: exit 1, `result.status:"ERROR"` with an error listing the
  available models. `agy models` lists them.
- `--disable-slash-commands` is always passed, so `/`-prefixed lines in a
  prompt never expand agy skills.

### claude — verified against Claude Code CLI 2.1.220 (2026-08-30), stream 2.1.259 (2026-09-04)

The middle tier: a reviewer that READS the repo but has no shell.

- npm shim trio; the `.cmd` execs a bundled native `claude.exe`. Shim spawn
  discipline applies.
- Prompt on stdin with bare `-p`; `--output-format stream-json --verbose`
  emits `system/init{session_id, model, tools}`, `rate_limit_event`s,
  `assistant{message.content: [text|tool_use]}`,
  `user{message.content: [tool_result]}`, and exactly one
  `result{subtype, is_error, result, session_id, usage{input_tokens,
  output_tokens, cache_creation_input_tokens, cache_read_input_tokens}}`.
  The response is `result.result`; the adapter writes `response.md`.
  Reported `input_tokens` excludes cache traffic, so xo records the sum of
  all three input components as submitted.
- While the model deliberates the CLI emits
  `system/thinking_tokens{estimated_tokens, estimated_tokens_delta}` about
  every 100 tokens; the total restarts at each thinking block (the delta
  equals the total on a block's first event). `format_event` renders
  `[thinking_tokens] <n> +<delta>`, a contract the viewer's `PULSE_RE`
  depends on (pinned by a test). `--thinking-display summarized` (a hidden
  flag) makes thinking blocks carry vendor-written summaries, rendered as
  `[thinking]`. The counters and rate-limit events are pruned from
  `raw.jsonl` after the run (`keep_event`); everything else is kept
  verbatim. `--forward-subagent-text` brings subagent messages in as
  events with `parent_tool_use_id` (not yet seen live).
- Flags on every dispatch: `--strict-mcp-config` with no `--mcp-config`
  (the operator's MCP servers never reach a recipient: 386 tools became 24
  built-ins) and `--no-session-persistence`. `--bare` is unusable: it
  disables OAuth.
- **The environment is scrubbed** (`launch_env`): with a parent Claude
  Code session's `CLAUDE*` variables inherited, the child intermittently
  dies with 0xC0000005.
- **Sandbox mapping.** Reads are allowed without prompts; writes are denied
  cleanly (`permission_denials`); an un-allowlisted Bash approval path
  crashes the CLI. So read-only → `--disallowedTools
  "Bash,Write,Edit,NotebookEdit"` (the request must inline its diff);
  workspace-write → `--permission-mode acceptEdits --disallowedTools
  "Bash"`; danger-full-access → refused (`--dangerously-skip-permissions`
  crashed on Bash).
- **Re-probed 2026-10-08 on 2.1.280 (arm64 dev machine): the crash is
  gone.** Headless with the env scrubbed: an `--allowedTools
  "Bash(python --version)"` command ran; an unlisted `git --version` was
  denied cleanly ("This command requires approval", recorded in
  `permission_denials`, no crash); acceptEdits + a wildcard
  `Bash(python -m unittest:*)` wrote a file and ran its test. Hence the beta
  `--allow-cmd PATTERN` (claude only, repeatable): it keeps Bash enabled
  but pre-approves only the given patterns, and is saved to the turn's
  `allow_cmds.json` so the waiter rebuilds the same argv.
  `--dangerously-skip-permissions` stays refused (not re-probed).
- **Hooks still reach recipients.** The denylist covers claude's built-in
  tools only. A `hooks` block in the operator's settings executes during a
  headless dispatch (probed); xo warns at dispatch when reachable settings
  configure hooks. Both isolation levers, `--settings <file>` and
  `CLAUDE_CODE_SIMPLE=1`, crashed claude.exe 2.1.220 deterministically on
  the ARM64 dev machine; it has not been re-tried on x64.
- `--model` / `--effort` are flag-selected; a role's model key leaking to
  claude was observed to fail the run, so roles never supply one.

## Open questions

- Cleanup policy for turn directories after months of use. Turns are the
  record and are never auto-deleted.
- Whether a global cross-project view is ever needed. If so, it's a query
  across per-project DBs, not a shared ledger.
