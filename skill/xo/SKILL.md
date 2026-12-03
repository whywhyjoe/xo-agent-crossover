---
name: xo
description: Dispatch prompts to other coding agents (Codex, Claude Code, Antigravity) and record every exchange as a durable turn. Use when the operator asks for a code review by another model ("have Codex review this branch", "have Claude review this"), a second opinion, a rebuttal round, or any cross-model exchange worth recording. Runs the full review round unattended — request written, dispatched, response read, findings summarized — with no operator input between ask and summary. Not for ordinary single-model work or throwaway questions.
---

# xo — orchestrate multi-model rounds

xo is a local CLI that dispatches a prompt to another agent CLI (codex,
claude, or antigravity) and records the exchange on disk as a **turn**:
who asked, what kind, against which commit, with what result. `meta.json`
per turn is the source of truth; `ledger.db` is a rebuildable index. State
lives in `~/.xo`, never in the project (sole exception: operator-requested
handoff files — see the `xo-handoff` skill and the Rules below).

**Use xo** when a round should be recorded or involves another model: reviews,
plans, rebuttals, second opinions. **Do not use xo** for quick throwaway
questions — a one-off "is this idiomatic?" doesn't belong in the ledger.

<!-- host:codex -->
## You are Codex — when xo applies

You are running in Codex (Desktop or CLI). Codex has its own tasks,
worktrees and history for its own work; xo exists for the work Codex
cannot do natively: sending a prompt to **Claude Code** or **Antigravity**
and keeping a durable, cross-vendor record. Route like this:

- Ordinary work in the current task — normal local Codex work. Not xo.
- The operator wants a separate native Codex task and the runtime offers
  one — prefer the native Codex task controls. Not xo.
- The recipient is Claude or Antigravity — **xo**.
- The operator wants a recorded cross-model review, a blind multi-model
  comparison, a formal rebuttal round, or durable cross-vendor
  accounting — **xo**.
- A quick throwaway Codex-only question — not xo; do not route it through
  xo merely to create a ledger entry.
- The operator explicitly asks to use xo for Codex too (a Codex profile
  reviewing blind, say) — honour that: pass `--self-review` on that
  dispatch, which is the CLI's way of recording that the operator chose
  it. Without the flag a codex-authored `ask codex` is refused.

## Codex Desktop permissions

xo writes only under `~/.xo` (`XO_HOME` overrides). The Codex sandbox
already reads that directory; **writing** to it from a sandboxed task may
need an approval. Request the narrow approval to run the xo launcher
(`C:\dev\repos\xo\bin\xo.cmd ...`) — nothing broader. Never ask for
blanket shell access to get past it, and **never relocate `XO_HOME` into
the working repository** to dodge the prompt: state inside an orchestrated
project is a hard-constraint violation, not a workaround.

## If you are the recipient, not the orchestrator

A headless `codex exec` session that receives a prompt shaped like a
review request or rebuttal, in a read-only sandbox, with
`XO_DISPATCHED_TURN` set in its environment, IS an xo turn in progress.
Then you are the reviewer: do the review, write the response, and never
run xo yourself. The CLI refuses to dispatch from inside a dispatch
anyway; the rule is here so you do not try.
<!-- /host -->

## Which version of this skill you have

The blockquote line right under this file's frontmatter is the **build
id** — a content hash the installer stamped when it rendered this skill.
Quote it verbatim when the operator asks which version you have, and put
it once in a round's summary next to the viewer URL. Skills are loaded
when a session starts: if the operator says they just reinstalled and
your build id has not changed, say so — a fresh session is needed, and
no amount of re-reading will refresh it.

## Machine identity

On the first xo action in a conversation, read `~/.xo/machine.json` —
`{"name": ..., "description": ...}`, e.g. name `LAPTOP-7`,
description `Alex's arm64 laptop`. That is which machine you are on;
use it whenever machine identity matters (handoffs addressed to a
machine or person, "on Sam's machine" phrasing, naming this machine in
summaries). Missing file: not an error — fall back to
`$env:COMPUTERNAME` and suggest the operator run xo-setup's machine
identity step when the description would have helped. Don't write or
invent the file yourself; setup owns it.

## Daily update check

On your first xo action in a conversation (right after reading the machine
identity), run:

```
C:\dev\repos\xo\bin\xo.cmd update --check --daily
```

It fetches from GitHub at most once per day per machine; any other time it
just repeats today's answer, so running it every conversation is cheap. Act
on the last line:

- `status: current`, `checked-today`, `skipped` — say nothing; carry on.
- `status: offline` — the fetch failed (no network, sandboxed). Mention it
  in one line at most and carry on; never retry in a loop.
- `status: available` — new commits are waiting and nothing local is in the
  way. **Ask the operator** whether to update xo now, quoting the listed
  commit subjects (a short list; don't paraphrase it into a changelog).
  Updating is their call: on a clear yes, run `xo update`; on anything else,
  carry on with the task and don't ask again today (the daily check won't
  prompt again).
- `status: blocked` — new commits exist but the clone has uncommitted
  changes to tracked files (pulling would need a stash), local commits that
  origin lacks, or is on a branch other than the default. Tell the operator
  that, with the reason the check printed, and that you did not pull. Never
  stash, commit, reset, switch branches or force anything to get past it
  unless they explicitly ask for that exact step.

`xo update` pulls fast-forward only, then reinstalls the skills for every
orchestrator and runs `xo doctor` — both as fresh processes, so they run the
new code. Report its outcome plainly: the commit range it pulled and whether
doctor passed (any `[!!]` line, quote it). Its last line is
`status: updated` (or `blocked` / `error` / `current`). Skills load when a
session starts, so after an update tell the operator this conversation is
still on the old skill and a new session picks up the new one.

Never run the update check or `xo update` when you are the recipient of a
dispatched turn; the CLI refuses inside one anyway.

## Invocation

```
C:\dev\repos\xo\bin\xo.cmd <verb> ...
```

Works from any directory and any shell (in Git Bash use
`C:/dev/repos/xo/bin/xo.cmd`). **Always run it with the current directory
inside the project being orchestrated** — the project's ledger is keyed off
cwd (git toplevel). Pass flag arguments as Windows-style paths; MSYS path
translation mangles leading-slash arguments.

Verbs:

| Verb | Does |
|---|---|
| `init` | create `~/.xo` layout + this project's ledger; idempotent |
| `ask <agent>` | dispatch a prompt (stdin or `--prompt-file`) in the background; prints `turn <id>: pending` and returns immediately |
| `wait <id>` | block until a dispatch finishes; prints `turn <id>: <status>`; `--timeout <s>` bounds the watching only |
| `tail <id>` | the turn's agent event stream, humanized; snapshot by default, `--follow` streams until the turn finishes. Codex command lines show the inner command (shell wrapper stripped); a `!` prefix flags a command the read-only heuristic can't vouch for — a skim aid, not a verdict |
| `ctx <id>` | what follow-up turn `<id>` inherited: its parent response(s) + the diff xo captured when it was dispatched; `--depth N` widens the ancestor chain. `<id>` is the follow-up, not the parent, and it must already exist with a `--parent` — so `ctx` checks a dispatched follow-up; it cannot build the prompt for one (see Follow-ups) |
| `show <id>` | print the turn's `response.md`; `--meta` prints `meta.json` |
| `status` | pending turns plus the last ten; also reconciles dead dispatches (marks them `orphaned`) |
| `reindex` | rebuild `ledger.db` from `turns/*/meta.json` |
| `doctor` | agents, profiles, roles, skills, layout, ledger — all checked by probing; exit 0 = ready. Healthy with ONE working agent: `[--]` lines are optional recipients (or the optional Codex skill) that aren't installed, `[!!]` must be fixed, `[fx]` is repaired by `--fix` (creates missing codex role profiles, never overwrites one). A `[--] xo-<role> pins <model>: …` or `pins no model` line means that codex profile's model has aged or follows Codex Desktop's picker: tell the operator and offer to change the one `model = "…"` line in `~/.codex/<profile>.config.toml` to a model doctor lists as current (let them pick; keep a `.bak` copy). `--agent <name>` requires that agent specifically |
| `gc` | remove stale pinned worktrees (`--days N`, default 7); never touches turns |
| `update` | `--check [--daily]` reports whether GitHub has new xo commits and whether pulling is safe (changes nothing; `--daily` fetches at most once a day). Bare `update` pulls them fast-forward only — never stashes, resets or merges — then reinstalls skills for every orchestrator and runs `doctor`. Last line is `status: <word>`. See **Daily update check** |
| `install-skills` | render this clone's `skill/` for an orchestrator: `~/.claude/skills` by default, `--target codex` for `$CODEX_HOME/skills`, `--target all` for both; rewrites the clone path; `--check` reports drift without writing; a skill directory xo did not write is reported, never deleted, unless `--replace` |

Agents, what each can see under read-only, and what `tail` shows while
it runs (xo exposes **progress events, agent messages and tool
activity** — the vendor's event stream, never hidden reasoning):

- `codex` — full read access AND runs commands in the repo; a request
  names the diff range and codex runs `git diff` itself. Rich JSONL event
  progress: agent messages, each command, tool activity, live.
- `claude` — READS repo files (Read/Glob/Grep) but cannot run commands;
  inline the diff in the request, and it will pull surrounding files for
  context on its own. danger-full-access is refused for claude (see
  DESIGN.md). Streams step events like codex (agent messages, each tool
  call and its result, thinking summaries the CLI provides — a summary,
  never the chain of thought — plus a token tick while it deliberates,
  and the final result), so `tail` and the viewer show it working.
- `antigravity` (agy / Gemini) — structurally jailed: cannot see or touch
  the tree at all. The request must be fully self-contained — diff AND any
  needed excerpts inlined. A too-thin request fails with "empty response"
  rather than producing a hollow review. Step events while it runs. Never
  pass `--effort` here: effort is part of the agy model id, so pick the
  variant instead (`--model gemini-3.7-flash-low`). xo refuses the
  combination in preflight.

**Roles** bundle the dispatch settings: `--role reviewer` implies
read-only, the codex `xo-reviewer` profile, and (for antigravity) the
reviewer model, plus a role preamble prepended to the prompt — use it on
every review dispatch instead of hand-setting flags. `--role admin` is the
cheap-chore lane (changelog entries, commit-message drafts, doc syncs;
Gemini Flash via antigravity). Role model keys are antigravity-specific;
`--model`/`--effort` override the model for one dispatch on any agent
(codex included: they ride on top of its profile). Pass an exact id the
operator gave you or one you know for certain; never guess one. A bare antigravity
dispatch (no role, no flag) gets the config default model
(`default_models` in `~/.xo/config.json`, shipped as
`gemini-3.7-flash-high`) so the record always names what ran. When you
report which model answered, read `model` with `model_confirmed` from
`show <id> --meta`: `true` means the vendor's own record of the run named
that model; `false` means it named a different one (the record keeps what
was asked; xo.log says what ran); `null` means nothing confirmed it. Never
ask a model what it is -- codex just says "Codex". Roles live in
`~/.xo/roles/<name>.md` (user copies win over shipped defaults).
`xo ask <agent> --kind <kind> --template` prints a temp copy of the kind's
template to fill in. `ask` flags: `--kind` (`plan_request`, `plan`,
`review_request`, `review`, `rebuttal`, `followup`, `note`),
`--parent <id>`, `--prompt-file <path>`, `--timeout <s>` (agent runtime
cap, default 900), `--work-dir <dir>`, `--pin <sha>` (run against a
detached worktree of exactly that commit), `--sandbox` / `--write`,
`--profile` (codex only), `--sync` (wait inline instead of backgrounding;
single agent only), `--from <who>` (who is asking, for the record —
<!-- host:claude -->
**always pass your own model id**, e.g. `--from claude-fable-5`; without
it xo records only a generic `claude-code` marker from the environment).
<!-- /host -->
<!-- host:codex -->
**always pass it, on every dispatch.** Use the exact current Codex model
identifier if the runtime exposes it reliably; otherwise an honest
fallback, `codex-desktop` or `codex-cli`. Never identify Codex as Claude,
and never invent a model name. Without `--from` the turn's author is
recorded as unrecorded — Codex sets no environment marker xo can read, and
xo records nothing rather than guessing).
<!-- /host -->
The agent argument takes a comma list —
`ask codex,claude,antigravity ...` fans out one turn per agent, all
sharing the same pin. Exit codes: `ask` exits 0 when the dispatch launched
(background) or finished `done` (`--sync`); `wait` exits 0 on `done`, 1
otherwise; 2 means preflight refused and nothing was recorded. A dispatch
runs detached — it survives the shell that launched it.

**THE VIEWER IS ALWAYS ON. `--no-viewer` IS NOT YOURS TO PASS.** Every
xo command auto-starts the companion viewer and prints `xo: viewer at
<url>` on stderr — include that URL (as a clickable link) once in your
summary so the operator can watch. Note what that line does and does
not mean: it means a SERVER is listening. A window opens only when a
fresh server was just started (the line then says `Edge app window` or
`browser`); otherwise it says `no window opened` and the operator is
looking at nothing until `bin\xo-viewer.cmd` runs — step 5 of the
review round. The ONLY thing that authorizes
`--no-viewer` or `XO_NO_VIEWER` is the operator saying so in THIS
conversation, in those words or plainly equivalent ones ("don't start
the viewer", "no viewer", "skip the viewer"). Nothing else does. In
particular, none of these are reasons, and each has been used as one by
mistake:

- "the viewer is already running, so the flag changes nothing" — pass it
  anyway and you have trained yourself to pass it; don't.
- "this is a background task / `tail --follow` / a long-running command
  and I want its output quiet" — the viewer line is one line; leave it.
- "this is scripted / chained / headless / a test run / a doctor check" —
  still no.
- "it feels tidier" — it is not a tidiness default. There is no tidiness
  default.

If you notice you have typed `--no-viewer` and cannot point to the
operator's words asking for it, delete it before running the command.
Passing it anyway is a rule violation the operator will see and ask
about, not a style choice.

## The review round

When the operator says "have Codex review this branch" (or equivalent —
"have Claude review this", "get a second opinion from Antigravity"), run
the whole procedure to the findings summary **without asking the operator
anything in between**. Pick sensible defaults yourself; state them in the
summary.
<!-- host:claude -->
The recipient is whoever the operator named; the default is `codex`.
<!-- /host -->
<!-- host:codex -->
The recipient is whoever the operator named; the default is `claude`.
(`antigravity` when named, exactly as from any orchestrator; `codex` only
when the operator asked for it, with `--self-review` — see "when xo
applies" above.)
<!-- /host -->

1. `xo.cmd status` — if any turn is `pending`, report it to the operator and
   stop. Do not dispatch over a pending turn without saying so. (On a project
   xo has never seen, `status` exits with "no project … run `xo init` first" —
   that is not a pending turn; continue to step 2.)
2. `xo.cmd init` — idempotent; just run it.
3. Write the review request by filling `~/.xo/templates/review_request.md`
   (every section: Goal, Diff range, Files in scope, Constraints, Acceptance
   criteria, Definition of done for this review). Delete the template's
   comment blocks. xo refuses a prompt that is empty or byte-identical to the
   template, so it must actually be filled in.
   - **Diff range:** explicit, e.g. `main..HEAD` — base is the default branch
     (or `git merge-base` with it). If the change is uncommitted, say so:
     "uncommitted working-tree changes vs HEAD". What the request carries
     is AGENT-SPECIFIC: for **codex**, name the range only — it runs
     `git diff` itself; for **claude**, inline the diff (it reads files
     but cannot run git); for **antigravity**, inline the diff AND any
     needed excerpts (it can read nothing).
   - **Do not run the test suite for a review, and do not ask the reviewer
     to.** A review is source reading; the round exists to shunt work
     away from the operator, not to hold it up for minutes of tests. A
     reviewer runs read-only and cannot execute a suite anyway (codex
     read-only has no writable temp directory, claude has no shell,
     antigravity sees nothing), so a request that says "run relevant
     tests" only sets it up to report its sandbox. If a suite result is
     already at hand from this conversation, paste the result line; if
     not, write "tests: not run for this review" and tell the reviewer
     to read, not run.
   - Dispatch review rounds with `--role reviewer`.
   - **Save the filled request to a temp file OUTSIDE the project** (session
     scratchpad or `%TEMP%`). Never write xo artifacts into the project tree.
4. `xo.cmd ask <recipient> --role reviewer --kind review_request
   --from <you> --prompt-file <tmpfile>` — from inside the project,
   defaults otherwise (read-only sandbox, 900s timeout). Returns
   immediately; note the id from `turn <id>: pending`. If preflight
   refuses because the `xo-reviewer` codex profile is missing, run
   `xo.cmd doctor --fix` (it creates them and never overwrites one that
   exists), then retry.
<!-- host:codex -->
   **`<recipient>` is the vendor the operator named, literally.** "Have
   Claude review" is `ask claude`; "Antigravity" is `ask antigravity`.
   `ask codex` from here is refused by the CLI unless you pass
   `--self-review`, and you pass that ONLY when the operator asked, in
   this conversation, for Codex to review through xo. On the first real
   run of this skill, "have Claude review" was sent to codex with the
   excuse that codex was the previously working lane. None of these are
   reasons to send to codex: it is the config default agent; earlier
   turns in the ledger used it; the `xo-reviewer` profile already exists;
   the request is easier to write because codex runs git itself. If you
   catch yourself typing `ask codex` for a request that named another
   model, fix the recipient — never add the flag to make the refusal go
   away.
<!-- /host -->
5. **Put the viewer in front of the operator.** Autostart opens an Edge
   app window only when it starts a FRESH server; when the server was
   already running (the common case after the first command of the day)
   the stderr line says `server already running; no window opened` and
   the operator sees nothing. So, once per conversation, right after the
   first dispatch, run `C:\dev\repos\xo\bin\xo-viewer.cmd` (it
   ensures the server and opens the window; idempotent on the server,
   one window per call — so once). Skip only if the dispatch's own
   stderr said `(Edge app window)` or `(browser)`, meaning a window just
   opened, or the operator asked for no viewer. Say in the summary that
   the window is open, with the URL.
6. `xo.cmd wait <id>` — blocks until the review finishes (minutes is
   normal), then `xo.cmd show <id>` — read the full response.
<!-- host:claude -->
   To give the operator a live progress view, launch `xo.cmd tail <id>
   --follow` as a BACKGROUND task right after the dispatch — its output
   streams into the task pane and it exits by itself when the turn
   finishes. A plain `tail <id>` snapshot is also how to answer "what is
   it doing?" while a run is in flight.
<!-- /host -->
<!-- host:codex -->
   While it runs, a plain `xo.cmd tail <id>` snapshot is how to answer
   "what is it doing?" — relay what it shows (progress events, agent
   messages, tool activity) in your normal running commentary; use
   `tail <id> --follow` only if the runtime lets a long-lived command run
   alongside your other work.
<!-- /host -->
7. **Summarize to the operator:** what the reviewer flagged, severity per
   finding, which findings you agree with, which you'd push back on and why.
   Reference specific findings from the response. **Do not fix anything yet.**
8. Offer the next round: fix-and-re-review, or a rebuttal.

## The parallel review round (blind reviewers)

When the operator asks for multiple reviewers (or a "second opinion" on
the same round): make the request SELF-CONTAINED (inline the diff —
required for antigravity and claude, and giving every reviewer the
identical packet keeps the comparison clean), then dispatch ALL of them
in one command — `xo.cmd ask codex,claude,antigravity --role reviewer
--pin $(git rev-parse HEAD) --kind review_request --from <you>
--prompt-file <tmp>` — and `wait` each printed id. The `--pin` puts every
reviewer in the same detached worktree of the same commit, so
disagreement is about the code, never about what they were looking at.
(Pin the commit the diff was made against; uncommitted changes are not
in a pinned tree, so for uncommitted-change reviews drop the pin and rely
on the inlined diff.) Run `xo.cmd gc` occasionally to clear old
worktrees. The reviewers cannot see each other; that blindness is the
point. Present the result sets side by side, leading with agreement and
divergence: findings all flagged (strong signal), findings only one
flagged (read them yourself and take a position), and direct
contradictions (name them; do not silently average). Then the usual:
severities, what you agree with, what you would push back on, no fixes
yet, offer the next round. Token costs come per reviewer from
`show <id> --meta`; report each.

## Follow-ups

**Every turn is a fresh session: `--parent` records lineage and never puts
the parent's response in front of the agent — whatever the follow-up needs,
you paste into its prompt.**

To write a follow-up (any `--kind` with `--parent <id>`, rebuttals
included), start the prompt file with:

1. the parent's response — `xo.cmd show <id>`;
2. for code work, `git diff <sha>..HEAD`, where `<sha>` is the `sha` field
   of `xo.cmd show <id> --meta` (the commit the parent looked at);

then your question, and dispatch with `--parent <id>`. Afterward,
`xo.cmd ctx <new id>` prints what the follow-up inherited — the parent
response(s) and the diff xo captured at dispatch. It refuses a turn with
no parent, so it cannot run before the follow-up exists.

To test whether a recipient used the context, ask about something that is
in the parent's response and NOT restated in your question. A follow-up
that quotes the parent tests nothing: the recipient answers the quote.

**`--trail` (beta, operator opt-in only).** Instead of pasting, `ask
<codex|claude> --parent <id> --trail` lets the recipient read the earlier
turns itself: xo prepends a header naming this project's turns directory
and the parent turn, and the agent follows `parent_id` back through
`prompt.md`/`response.md`. Read-only only; requires `--parent`;
antigravity is refused (its only directory grant is a write grant). It
shares prompts and responses, not the other side's reasoning. Never use it
for blind parallel reviews — reviewers could read each other's turns. An
`XO_HOME` on a UNC share may not work for claude.

## The rebuttal round

`xo.cmd ask <recipient> --role reviewer --kind rebuttal --parent <id>
--from <you> --prompt-file <tmpfile>`, the prompt assembled as in
Follow-ups from **artifacts only, never the reasoning chain**: the parent's
response, the diff since the review (inlined — it shows what changed), then
your point-by-point response to the findings. Same discipline afterward:
wait, show, summarize, offer the next round.

## Setting up a new project

When the operator says to set a project up for xo (or before the first
round in an unfamiliar repo): run `xo.cmd init` (idempotent), then
`xo.cmd doctor` and show its output — no `[!!]` or `[fx]` lines before
dispatching (`[--]` is an optional recipient or skill that isn't
installed; fine unless the round needs it — then `xo.cmd doctor --agent
<name>`). Confirm `git status` in the project is unchanged (it always
is; xo writes nothing into projects — treat any deviation as a bug worth
reporting). That is the whole procedure; there is no per-project
configuration.

## Rules

- **Budgets are about millions, not hundreds of thousands.** Do not
  ask about, estimate, or even mention a budget for work expected under
  about 1M input tokens — a review round, a rebuttal, a note, a fan-out
  over a small diff. Just run it, and afterwards report the actual cost
  as one number from `show <id> --meta`, nothing more. Never spend tokens
  working out an estimate in advance; the last round's actual cost IS
  the estimate. Ask before continuing only when the next round is
  expected to run into the millions — the last round did (one review of
  this repo's own code costs about 2.7M), or the operator opened a loop
  (fix-and-re-review chains, rebuttal ping-pong, "run to convergence") —
  and no round count or ceiling was stated. Then run ONE round,
  summarize it with its cost, and ask before the next.
- **Read-only always**, unless the operator explicitly says otherwise. Never
  pass `--write` on your own initiative.
- **Never suppress the viewer on your own initiative.** `--no-viewer` /
  `XO_NO_VIEWER=1` are operator-only, same standing as `--write`: use
  them solely when the operator asked, in this conversation. Every other
  run — review, rebuttal, fan-out, `status`, `show`, `tail --follow` in
  a background task, a chained one-liner, a doctor check — starts the
  viewer and reports its URL. "It was already running" is not an
  exception; see the Invocation section.
- **Never create branches, worktrees, or clones** for a round. The reviewer
  sees the tree as it stands; that is the point.
- **Never touch project files.** Requests go to temp files outside the
  project; xo writes only under `~/.xo`. One operator-decided exception:
  `.xo-handoffs/` in the repo, written by YOU (never by the xo CLI) when
  the operator asks for a handoff — see the `xo-handoff` skill.
- A `refused` (exit 2) means preflight said no and nothing NEW was
  recorded — read the stderr reason, fix the request, retry. One nuance
  in a fan-out: if a later agent refuses after earlier ones launched,
  stderr lists the turn ids that were already dispatched and stand —
  retry only the refused agent, never the listed ones. A `failed` or
  `timeout` turn IS recorded; report it rather than silently retrying.
  A `timeout` whose recorded reason says the agent "may still be running"
  means xo could not confirm the kill: tell the operator the pid from that
  line so they can end it by hand — it may still be spending quota.
- If the turn fails or the response is empty, `xo show <id>` now prints the
  recorded reason, and `xo status` shows it under the row — start there. The
  same text is on the record (`show <id> --meta`, field `error`). For the raw
  evidence behind it, inspect
  `~/.xo/projects/<key>/turns/<NNNN-...>/stderr.log`, `raw.jsonl`, and
  `waiter.log` (the background waiter's own output) before concluding
  anything.
