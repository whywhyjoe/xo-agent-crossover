# xo viewer


A localhost browser page for watching xo activity: live status
of running dispatches, browsing the ledger as threads, token/cost rollups.

**This is a companion product, not an xo feature.** DESIGN.md's non-goals
(no dashboard, no daemon, no message bus) bind xo the tool; the viewer
lives beside it. The dependency arrow points one way where it matters:
the viewer imports xo's modules (`paths`, `meta`, `liveness`, adapters)
and reads the files xo writes; xo never reads from the viewer, never
waits on it, and works identically without it.

*Boundary revision (operator decision, 2026-08-30; originally xo did not
know the viewer existed at all):* every xo command now auto-starts the
viewer if nothing is listening on its port, and prints the URL to stderr.
That is the full extent of xo's knowledge — an offer, not a dependency.

## Run

The sidebar way (ensures the server, then opens a chromeless Edge
app-mode window — no tabs, no address bar, docks as narrow as the feed):

```
bin\xo-viewer.cmd
```

Any xo command does the same on its own: when its autostart spawns a
fresh server it also opens the app window — once per server lifetime,
and never a second window when one is already showing the viewer (Edge
always creates a NEW window on `--app=`, so xo checks what is on screen
first and brings the existing one to the front instead), so repeated
commands print the URL instead of multiplying windows
(`viewer_open: false` in config keeps autostart server-only; closed the
window mid-session? `bin\xo-viewer.cmd` reopens it). A plain foreground
server with no window is `python viewer\server.py`.

A freshly opened window goes back where it last was. The page tells the
server its bounds on every poll (an `X-XO-Window` header, only from an
`--app=` window -- a tabbed browser window says nothing), the server
keeps the latest in memory and repeats it on `/api/me`, and the
launcher writes it to `~/.xo/viewer-window.json` whenever it talks to
the server (every xo command's autostart probe does). Delete the file
to start over. With no saved placement, or one that is off every
monitor (an unplugged display), the window is docked as a sidebar:
right edge of the primary work area, full height,
`viewer_window_width` pixels wide (480 by default; 0 leaves placement
to Edge entirely, saved or not). Edge's own `--window-size` /
`--window-position` switches cannot do this -- Chromium honours them
only for a brand-new browser process, and with startup boost there
almost never is one (`--app=` goes to the running Edge over IPC and the
switches are dropped), so the window is placed with `SetWindowPos`
after it appears. A window that is already open is only brought
forward: wherever you dragged it is where it stays.

Default port is **12111** — "xo" in ASCII (x=120, o=111), on no known
service list and below the Windows ephemeral range, so collisions are
genuinely unlikely. If something else ever does sit there, xo says so
and leaves it alone; move with `viewer_port` in `~/.xo/config.json`.
Binds 127.0.0.1 only. `viewer_autostart: false`, `--no-viewer`, or
`XO_NO_VIEWER=1` skip the autostart. Auto-started servers log to
`~/.xo/viewer.log`. It is a stateless file-reader — kill it whenever,
nothing is lost — and xo does exactly that when the server is older
than the code (operator decision, 2026-09-04, after a server from Aug
30 was still serving on Sep 4 and rejecting every newer turn): the
server reports the content hash of the viewer and xo sources it loaded
(`code_build`, on `/api/me` and in the `Server` header), every autostart
compares it with the clone's, and on a mismatch stops that server
(`taskkill` by its own reported pid) and starts a fresh one, saying
`xo: viewer restarted: server was <old>, code is <new>` on stderr. Only
a server that identifies itself as xo's is ever restarted; a foreign
process on the port is left alone as before, and one whose pid cannot
be learned is reported for a by-hand stop.

## What it shows

- **Projects** (`#/`): every project under `~/.xo/projects/`, with an
  uptime-style 14-day activity strip, running/stale dispatches (live ones
  tinted green with a ticking elapsed), log-scale token bars, last
  activity. Each row has an **archive** button: after a confirm, the
  project is hidden from this list — and that is all archiving is. The
  hidden set lives in the browser's localStorage (per browser, so the
  read-only pledge below is untouched and the turn record on disk never
  moves); a footnote counts what's hidden. No unarchive UI yet (operator
  decision, 2026-08-30) — clear the `xo-archived-projects` localStorage
  key to bring one back.
- **Turn** (`#/p/<key>/t/<id>`): the turn's whole thread as a conversation
  between models: each turn is one full-width block, the ask as a row from
  its author and the answer as a row with the model's avatar and vendor badge
  and one footer (tokens, duration, diff and events chips). Rows, not chat
  bubbles: asks and answers here are long documents. A Thread pane lists
  every turn (branches indented); a Turn record pane shows agent, model,
  sandbox, timing, a cached/fresh/out token bar, workspace and files. **Turn
  folder** opens the folder in Explorer (`POST /api/reveal {project, turn}`,
  same Origin + token gate as fix; the server resolves the folder). **Copy as
  context** puts the thread's prompts and responses on the clipboard as
  markdown.
- **Project list** (`#/`, wide): a readable name (the key without its hash)
  over the working folder, the 14-day heat strip, a health column (running,
  stale, failed, timeout, unreadable as chips; empty when all is well), the
  last turn (avatar, kind, status, a summary on very wide screens), turns,
  tokens and last activity. Filters: All / Active · 14d / Has problems.
- **Project turns table** (`#/p/<key>`, wide): status counts as chips, and
  filters (All / Running / Problems, and by model family) that hold across
  polls for the page's life. Rows: status dot, avatar + model, kind chip,
  "↳ #N" linking to the parent turn, tokens, took, and one activity column
  (hover for started vs last activity). Error reasons sit under their row as
  a quiet note with fix / dismiss.
- **Turns** (`#/p/<key>`): one project's turns — a sortable table on wide
  windows (with a "newest first" reset whenever sorted away), and below
  720px a **sidebar feed** built for docking beside a code session:
  always newest-first, grouped by day, one compact card per turn with
  one-line prompt/response previews, the latest turn expanded, running
  turns green-framed with their last live event inline.
- **Thread** (`#/p/<key>/t/<id>`): the ancestor chain root-first, each
  turn as a card (prompt / response / diff, collapsible with content
  previews and sticky section headers), replies below. A
  GitHub-PR-discussion feel on purpose: turns take minutes, events are
  step-granular, agents are stateless per turn. Pending turns show a live
  event tail (the same `raw.jsonl` incremental read `xo tail` does,
  humanized by each agent's `format_event`) and a ticking elapsed. The
  tail collapses what `xo tail` deliberately does not (operator decision,
  2026-09-04): a line repeated back to back, or a repeating cycle of two
  or three lines, becomes one row growing a dot per repetition, ten
  occurrences per row before a fresh one starts, the true count in the
  row's title; and claude's `[thinking_tokens]` pulse becomes one row
  per thinking block, growing in place and starting a new row when the
  counter restarts. Exact text only -- two agent messages with different
  prose are two events. The lines themselves are kept and the box is
  rendered from them on every poll, so the replay that follows a pruned
  `raw.jsonl` collapses the same way. `raw.jsonl` and `xo tail` stay one
  line per event: those are the record and the greppable stream; the
  dots are decoration.
- **Identity is model-family-first**: the primary name is what the
  recorded model proves (Gemini, ChatGPT, Claude), the CLI is
  supplemental; prompts carry their author (`--from`), responses the
  model that answered.
- **Chrome**: a poll heartbeat in the header (grey outline pulsing blue;
  red when polling stops; click to reload) and a light/dark toggle
  behind the "xo" wordmark. The browser's prefers-color-scheme rules
  until the first click; from then on the choice is remembered in this
  browser's localStorage (`xo-theme`; remove the key to follow the
  browser again). Like the archive list, nothing on disk changes.

## Ledger API (read-only JSON)

`/api/projects` · `/api/projects/<key>/turns[?previews=1]` (heads only
on request — the feed asks, the table doesn't) ·
`/api/projects/<key>/turns/<id>` · `.../turns/<id>/events?offset=N`
(incremental, humanized) · `/api/me` (serving pid and `code_build`, for
the launcher's bind-race check and its older-than-the-code restart).
Every listed turn and project carries `last_activity_ts` (max of
creation, last event while pending, finish once done -- stats only),
which is the default and reset order of every view (operator decision,
2026-09-04; `last_ts` stays the newest turn's creation time for
compatibility). A turn whose record has no model carries `model_seen`,
the model named by the adapter's first init event in `raw.jsonl`
(stat-cached), so "Claude default" gives way to the real model -- shown
as "chose <model>" -- as soon as it is known, without waiting for the
waiter to finalize and without writing anything. Listings are cached on (mtime, size, inode) per file;
finished turns cost a stat, not a parse, per 2s poll.

## Rules it lives by

- **Ledger routes never write into `~/.xo`.** They read `meta.json`
  tolerantly (unreadable turns are listed, not fatal; a `turn_dir` that
  does not name its own directory is refused, never resolved), never
  opens `ledger.db` (meta.json is the truth; a viewer needs no index),
  never call `liveness.sweep`. Ledger data has no write API; crew
  mutations (where the crew is installed) use only the separate
  controller boundary in `viewer/crew.py`.
  The launcher (`xo/viewer_launch.py`) writes the server diagnostics to
  `~/.xo/viewer.log`.
- **Liveness honesty:** a `pending` turn whose waiter is provably dead
  renders as **stale**, with a pointer to `xo status` — the reconciler.
  The viewer only uses `liveness.waiter_is_alive`, a read-only judgment.
- **Polling, not streaming:** the page refreshes every 2s, matching what
  `xo wait`/`xo tail` do. There is nothing to stream — no vendor CLI
  emits tokens.
- **Ledger write-side dispatch is absent.** No viewer route runs `xo ask`
  (crew messages, where the crew is installed, submit durable room
  commands within an explicit budget).
- **Ledger's one action endpoint (operator decision, 2026-09-04; `viewer/fix.py`;
  its plan file was retired once built).** A `fix` link beside
  every error the page shows — the `unreadable turns` problems line, a
  turn's recorded `error`, a `stale` status, and the header tick's
  `error: …` after a failed poll (the server keeps its last exception
  and traceback in memory and hands those over; a server that is not
  answering at all has nothing to hand) — POSTs identifiers only to
  `/api/fix`, and the server opens a console window running Claude Code
  interactively in the xo clone, seeded with a prompt it composed itself
  from disk (written to `%TEMP%`, never the project). This is not
  write-side dispatch: no turn, no recipient, nothing recorded, and the
  fix path still writes nothing under `~/.xo` or the project. It is
  a shortcut to a terminal window the operator, who is sitting there,
  could have opened by hand — and what that session then does is an
  ordinary interactive Claude Code session's business, at its own
  prompts. Its mandate (operator, 2026-09-04): triage first, and say if the
  error is nothing; fix STATE freely (a turn's files, `meta.json`, the
  ledger, then `xo reindex`; ask before deleting a turn directory);
  never edit SOURCE — if the fault is in xo or viewer code, write a
  plan to `.scratch/FIX-<date>-<key>-<turn>.md` (gitignored) and print the one-line
  prompt for a real session to run; never `xo ask`. Because anything in
  any browser tab can POST to localhost, the endpoint requires BOTH the
  request `Origin` to equal the server's own and a per-server random
  token embedded in the served page (the server sends no CORS header,
  ever, which is what keeps the token unreadable cross-origin);
  everything else is 403, the body is two identifier fields or 400, and
  launches are rate-limited (one per item per minute, one per ten
  seconds overall). The worst case after both checks is "a page this
  server served made Claude look at an xo turn", visibly. Beside each
  `fix` is a ✕ that hides that exact error text in this browser only
  (localStorage, `xo-dismissed-errors`) until the text changes — a
  transient error can be waved away once; a recurring one is seen
  again.

## Data facts (inherited from the handoff, kept here on purpose)

- State root `~/.xo` (`XO_HOME` overrides); projects at
  `~/.xo/projects/<folder>-<8hex>/`; a global view is a query across
  per-project trees, not a shared ledger.
- Per turn: `meta.json` (THE record), `prompt.md`, `response.md`,
  `raw.jsonl` (live agent event stream; Windows file sharing permits
  concurrent reads — proven, `xo tail` is built on it), `stderr.log`,
  `waiter.log`, `xo.log`, sometimes `stdin.jsonl` (agy) and `diff.patch`
  (parented turns).
- Event shapes are vendor-specific: codex keys by `"type"`, antigravity
  by `"event"`, claude emits one JSON result object. The viewer imports
  `format_event` from `xo/adapters/*` rather than porting them.
- `input_tokens` is everything submitted; `cached_input_tokens`
  (2026-09-04) is the part the vendor served from its prompt cache, so
  the page shows `2.7M (155k fresh)` wherever it shows tokens and the
  bars stay on the total. Null means no split was reported (antigravity)
  or the turn predates the field; never zero.
- Token spreads are genuinely interesting: reviews have ranged 15k to
  4.9M input tokens. That is why the rollups exist (and why the token
  bars are log-scale).
