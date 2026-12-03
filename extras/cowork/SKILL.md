---
name: xo-cowork
description: Dispatch prompts to other coding agents (Codex, Claude CLI, Antigravity/Gemini) from a Cowork session and record every exchange as a durable xo turn. Use whenever the operator asks for a code review by another model ("have Codex review this"), a second opinion, a rebuttal round, a cross-model or multi-model exchange, a general question for another model with no repo involved ("ask codex...", "what does gemini think..."), or mentions xo at all. Cowork cannot type into terminals, so this skill runs the xo CLI through a file-based dispatcher under ~/.xo/cowork/ — read this skill BEFORE attempting any xo command or any computer-use workaround.
---

# xo from Cowork — cross-model rounds via the file dispatcher

xo is a local Windows CLI (`C:\dev\repos\xo\bin\xo.cmd`) that dispatches a
prompt to another agent CLI and records the exchange on disk as a **turn**
under `~/.xo` (`meta.json` per turn is the source of truth). The companion
`xo` skill in Claude Code drives it from a shell. Cowork has no shell on the
Windows host — `device_bash` runs in an isolated Linux VM, and computer use
grants terminals click-only — so this skill drives xo through two proven
channels instead:

1. **The connected `~/.xo` folder** (mounted at `$HOME/mnt/.xo` in
   `device_bash`) — read turn results, write prompt files.
2. **The dispatcher** — a small PowerShell tray app
   (`~/.xo/cowork/bin/dispatcher.ps1`, started by the "xo dispatcher"
   Scheduled Task at logon and every 15 minutes) that executes `.cmd` job
   files dropped in `~/.xo/cowork/inbox/` and writes stdout+exit code to
   `outbox/`. It has no console window; the operator sees it as a tray
   icon (green idle, blue running a job, amber paused).

Never try to type or paste into a terminal, the Run dialog, or any other
shell surface via computer use — the platform blocks it, and working around
that block is off-limits. The dispatcher exists precisely so nothing needs it.

## Machine specifics

Two fixed locations, written in by `xo install-skills --with xo-cowork`
(these conventional ones, unless this machine uses others). Treat them as
literal paths, not placeholders — every example below already uses them:

- xo clone (the CLI): `C:\dev\repos\xo`
- scratch project: `C:\dev\scratch`, ledger slug `scratch-3747be8a`

The xo home (all xo state) is deliberately **not** written here. Job files
reach it as `"%XO_HOME%\..."`, and every job sets that variable first (next
section), falling back to `%USERPROFILE%\.xo` — so the same text works for
any Windows username and for a relocated `XO_HOME`. From `device_bash` the
same folder is always `$HOME/mnt/.xo`.

The operator creates all of this with `xo cowork setup`, run in a terminal —
never as a dispatcher job, since it is what builds the dispatcher. That
command writes `dispatcher.ps1`, registers the "xo dispatcher" Scheduled
Task, adds the Start Menu shortcut, and creates the scratch repo. If a job
reports that `xo.cmd` or the scratch directory cannot be found, stop and tell
the operator to re-run `xo install-skills` and `xo cowork setup` rather than
guessing at substitutions.

## Session preflight

Run once per session, before the first round:

1. **Folder**: if `~/.xo` is not among the connected folders, request it —
   `device_request_folder_access` with `["~/.xo"]`.
2. **Heartbeat**: `cat $HOME/mnt/.xo/cowork/heartbeat.txt` and compare to
   `date` (the line starts with the time, then the dispatcher's `pid=`).
   The dispatcher rewrites it every ~10 s (every second during a job);
   treat under 30 s old as alive. If `paused.txt` sits beside it, the
   operator paused the dispatcher from its tray icon: jobs will queue and
   not run — say so and ask them to Resume from the tray; never delete
   `paused.txt` yourself. If the heartbeat is stale or missing, the operator
   may have quit it from the tray; ask them to click **Start → "xo
   dispatcher"** (the Scheduled Task would also bring it back within 15
   minutes), and pause until the heartbeat is fresh. If it never comes back, ask the operator to run
   `C:\dev\repos\xo\bin\xo.cmd cowork setup` in a terminal, then `xo doctor`
   — it has a `cowork` section.
3. **Pending turns**: run a `status` job (next section) in the target
   project. If any turn is `pending`, report it and stop — never dispatch
   over a pending turn without saying so. On a project xo has never seen,
   `status` says "no project … run `xo init` first" — that's not a pending
   turn; run an `init` job and continue.

## Running an xo command (the job pattern)

Write a Windows batch file into the inbox, then read the result from the
outbox. Template (note every detail — each one was learned the hard way):

```bash
cd "$HOME/mnt/.xo/cowork"
printf '@echo off\r\nif not defined XO_HOME set "XO_HOME=%%USERPROFILE%%\\.xo"\r\ncd /d C:\\dev\\repos\\myproject\r\ncall C:\\dev\\repos\\xo\\bin\\xo.cmd status\r\n' \
  > inbox/0007-status.cmd
sleep 10
cat outbox/0007-status.exit.txt outbox/0007-status.out.txt
```

- **CRLF line endings** (`\r\n` in printf) — cmd.exe misparses bare LF.
- **`XO_HOME` on the line after `@echo off`, in every job** —
  `if not defined XO_HOME set "XO_HOME=%USERPROFILE%\.xo"`. Every path under
  the xo home is then written `"%XO_HOME%\..."`, quoted (a user profile path
  can contain a space), never as a literal user-profile path. Inside `printf`
  double each percent sign (`%%USERPROFILE%%`) and each backslash
  (`\\cowork\\requests`): printf takes a single `%` for a format directive,
  and a single `\r` (as in `\requests`) or `\b` (as in `\bin`) for a control
  character.
- **`call` before `xo.cmd`** — without it, control transfers to the batch
  file and never returns, silently dropping every later line of the job.
- **`cd /d <project>` first** — xo keys the ledger off the current
  directory (git toplevel). Running from the wrong cwd records the round
  against the wrong project.
- **Unique, sortable names** (`NNNN-verb.cmd`, incrementing) — the
  dispatcher runs jobs oldest-first by name and results are keyed by name;
  check the outbox before reusing a number.
- The job file moves to `outbox/<name>.cmd` when done; `<name>.out.txt`
  holds stdout+stderr (UTF-8), `<name>.exit.txt` the exit code, and is
  written last — once it exists, everything else is in place. A job
  usually starts within a second of landing in the inbox. No `exit.txt`
  after generous waiting = the job is still running or the dispatcher died
  mid-job; re-check the heartbeat before concluding.
- **When `device_bash` cannot mount the folder** (it reports the connected
  folders "failed to mount"), the same pattern works through the file
  tools: write the job with CRLF line endings into the session's outputs
  directory, `device_commit_files` it to `<xo home>\cowork\inbox\`, then
  `device_stage_files` the `outbox` files to read them (`device_list_dir`
  first, to see whether `exit.txt` exists yet). Those tools take the
  folder's Windows path, exactly as `device_list_dir` reports the connected
  `.xo` folder -- never a path typed from memory.

**Never submit blocking verbs as jobs**: no `xo wait`, no `--sync`, no
`tail --follow`. The dispatcher runs one job at a time, so a blocking job
jams the whole queue for the duration of the turn. `ask` returns
immediately and turns run detached — poll files instead (next section).

Read-only `git` commands are fine as jobs when a round needs context the
files can't give (diff, rev-parse, merge-base, log). Redirect their output
into the outbox yourself: `git diff main..HEAD > "%XO_HOME%\cowork\outbox\diff-0008.txt"`.
Never run state-changing git through the dispatcher.

Every xo command prints `xo: viewer at <url>` on stderr — it lands in
`out.txt`. Include that URL (clickable) once in your summary so the operator
can watch; never pass `--no-viewer` unless the operator asked in this
conversation.

## Waiting on a turn

`ask` output names the turn and its directory:
`turn 50: pending  (turns/0050-codex-note)`. From there everything is file
reads — no more jobs:

```bash
D="$HOME/mnt/.xo/projects/<project-slug>/turns/0050-codex-note"
grep -o '"status": "[a-z]*"' "$D/meta.json"   # pending → done|failed|timeout
cat "$D/response.md"
```

Find the project slug with `ls $HOME/mnt/.xo/projects` (it's
`<reponame>-<hash>`; confirm via `work_dir` in any of its turns' meta.json).
Reviews legitimately take minutes: poll every 30–60 s inside a `sleep` loop
in `device_bash` (calls cap at ~2 min each, so chain a few), against the
900 s default agent timeout. Token cost comes straight from `meta.json`
(`input_tokens` / `output_tokens`, plus `model`) — report it in the summary;
there is no need for a `show --meta` job.

On `failed`/`timeout` or an empty response, the recorded reason is in
`meta.json` (`error`); raw evidence is beside it (`stderr.log`, `raw.jsonl`,
`waiter.log`). Read those before concluding anything, and report rather than
silently retrying. A `refused` (exit 2 in the job's exit.txt) means
preflight said no and nothing was recorded — read stderr in `out.txt`, fix
the request, retry. In a fan-out, stderr lists turn ids already dispatched
and standing — retry only the refused agent.

## Prompt files

Requests go in `~/.xo/cowork/requests/` (write via `device_bash`, LF is
fine) and are passed as `--prompt-file "%XO_HOME%\cowork\requests\<name>.md"`.
Never write requests — or anything else — into the project tree; xo state
stays under `~/.xo`. Fill xo's own templates: read
`$HOME/mnt/.xo/templates/review_request.md` (or `plan_request.md`), fill
every section, delete the comment blocks — xo refuses an empty or
template-identical prompt.

## Questions from anywhere (no repo)

The operator often wants a plain cross-model question with no project
involved. The home for those is the **scratch project**: `C:\dev\scratch`,
recorded in the ledger as `scratch-3747be8a`. It exists only as an anchor —
a local-only git repo containing a single empty commit, never published —
because the Codex CLI refuses to run outside a git directory ("Not inside a
trusted directory"); xo itself would happily key off any plain cwd. Turns
recorded there show up in the viewer like any other project.

Pattern: write the question to `requests/`, then a job that cds to scratch:

```
@echo off
if not defined XO_HOME set "XO_HOME=%USERPROFILE%\.xo"
cd /d C:\dev\scratch
call C:\dev\repos\xo\bin\xo.cmd ask codex --kind note --prompt-file "%XO_HOME%\cowork\requests\<name>.md" --from <your-own-model-id>
```

Use `--kind note` and no role for plain questions (a role preamble would
frame the answer as a code review). Tell the agent in the prompt that there
is no repository context, so it answers instead of exploring an empty tree.
Poll and read the turn as usual. If scratch is missing, `xo cowork setup`
creates it (the operator, in a terminal) — say so rather than building a
repo from jobs.

## The review round

When the operator says "have Codex review this" (or equivalent), run the
whole procedure to the findings summary without asking anything in between;
pick sensible defaults and state them in the summary.

1. Preflight (above), including the `status` job in the target project.
2. `init` job — idempotent; just run it.
3. Fill `review_request.md` into `requests/`. Diff range explicit
   (`main..HEAD`; or "uncommitted working-tree changes vs HEAD"). What the
   request carries is agent-specific: **codex** runs `git diff` itself, so
   name the range only; **claude** reads files but can't run commands —
   inline the diff (get it via a git job); **antigravity** sees nothing —
   inline the diff AND any needed excerpts, and never pass `--effort`
   (pick the model variant instead).
4. Ask job:
   `call C:\dev\repos\xo\bin\xo.cmd ask codex --role reviewer --kind review_request --prompt-file <winpath> --from <your-own-model-id>`
   — always pass your actual model id via `--from`. Note the turn id from
   `out.txt`. If preflight refuses because a codex profile is missing, run a
   `doctor --fix` job and retry.
5. Poll the turn; read `response.md` in full.
6. **Summarize**: what the reviewer flagged, severity per finding, which you
   agree with, which you'd push back on and why — referencing specific
   findings — plus token cost and the viewer URL. **Fix nothing yet.**
7. Offer the next round: fix-and-re-review, or a rebuttal.

**Parallel (blind) round**: make the request fully self-contained (inline
the diff for everyone — identical packets keep the comparison clean), then
one ask job with a comma list:
`ask codex,claude,antigravity --role reviewer --pin <sha> --kind review_request --prompt-file <winpath> --from <id>`
(`<sha>` from a `git rev-parse HEAD` job; drop the pin for uncommitted-change
reviews). Poll every printed turn id. Present results side by side: findings
all flagged (strong signal), findings only one flagged (take a position),
direct contradictions (name them; never average). Report each reviewer's
token cost.

**Rebuttal round**: `ask codex --role reviewer --kind rebuttal --parent <id>
--prompt-file <winpath>`. Assemble the prompt from artifacts only — the
parent's `response.md` (read it from its turn dir) plus
`git diff <parent_sha>..HEAD` (a git job; `parent_sha` is in the parent's
meta.json) — then your point-by-point response. Same discipline after: poll,
read, summarize, offer the next round.

## Rules (unchanged from the terminal-side xo skill)

- **Round budgets.** A single round can cost upward of 1M input tokens of
  the operator's subscription. Multi-round loops require an operator-stated
  budget (round count, token ceiling, or "run to convergence"); absent one,
  run ONE round, summarize with its token cost, and ask before the next.
- **Read-only always.** Never pass `--write` on your own initiative; same
  standing for `--no-viewer`.
- **Never create branches, worktrees, or clones** for a round; never touch
  project files. The one operator-decided exception is `.xo-handoffs/`
  (see the `xo-handoff` skill), written by you, never by the CLI.
- General questions are welcome — route them through the scratch project
  (above) so the ledger stays organized. Only skip xo when the operator
  clearly wants an unrecorded aside, since recording the exchange is the
  reason to involve xo at all.

## Dispatcher recovery and re-setup

Restart cleanly (e.g. after the operator edits dispatcher.ps1): write
`$HOME/mnt/.xo/cowork/stop.txt` (any content); the running instance exits
at once (after the job it is running, if any) and the Scheduled Task
starts a fresh one within 15 minutes — or the operator clicks Start → "xo
dispatcher". `xo cowork setup` does this restart by itself after a pull.
Never kill it via a job that is itself still in the inbox — the next
instance would re-run the kill.

If the heartbeat never comes back — or the dispatcher is missing entirely on
a fresh machine — ask the operator to run
`C:\dev\repos\xo\bin\xo.cmd cowork setup` in a terminal, then `xo doctor` —
it has a `cowork` section. That is the whole repair path: it installs the
dispatcher script, the Scheduled Task, the Start Menu shortcut and the
scratch repo. Do not try to recreate any of them from a job.

The dispatcher runs whatever lands in its inbox, so treat inbox write
access as shell access: only this session and the operator should ever
write there, and keep jobs to xo commands and read-only git.
