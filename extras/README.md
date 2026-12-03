# xo-cowork

A bridge that lets Claude run xo rounds from a **Cowork** session. In
Cowork, Claude works in a sandboxed Linux VM with no access to your Windows
shell, so it cannot call `xo ask` the way Claude Code does. This skill
routes the call through files instead: Claude writes a `.cmd` job into
`~/.xo/cowork/inbox/`, a scheduled task on the Windows machine picks it up
and runs the real xo CLI, and Claude reads the result back out of
`~/.xo/cowork/outbox/`. From Claude's side the protocol is the ordinary one
— dispatch, poll the turn, summarize the findings — with a file drop where
the shell would be. `SKILL.md` next to this file is the whole skill.

It ships with the repo but is **not** part of xo, which is why it lives
under `extras/` rather than `skill/`, and why a plain install never
installs it. Opt in, then set the Windows side up — two commands, once:

```powershell
C:\dev\repos\xo\bin\xo-install-skills.cmd --with xo-cowork
C:\dev\repos\xo\bin\xo.cmd cowork setup
```

The first renders the skill with **this machine's** clone path and scratch
project (the `cowork_scratch` key in `~/.xo/config.json`, default
`C:\dev\scratch`) written in. The source is written against those
conventional paths and rewritten at install only where a machine differs,
so on a conventional machine the installed skill is the source byte for
byte. No home directory is ever written in: job files reach the xo home
through `%XO_HOME%`, which each job sets from `%USERPROFILE%` when it is
unset. The build id is hashed before any rewrite, so it stays the same
everywhere. The second installs `dispatcher.ps1` under
`<xo home>\cowork\bin\`, registers the "xo dispatcher" Scheduled Task and
its Start Menu shortcut, and creates the scratch repo. Change
`cowork_scratch` later and re-run the installer to re-render the skill
against the new value.

**For Cowork, also upload the skill.** Cowork loads skills from your Claude
account, not from `~/.claude/skills`, so the installer alone never reaches
it: upload `extras/cowork/SKILL.md` through Customize → Skills. `cowork
setup` is still what provisions the Windows side. The upload is a snapshot
with no build stamp — upload it again after any pull that changes the skill.

Once installed, plain `install-skills` runs keep it current like any other
skill — the choice is made once, not repeated on every command. Until then
`xo doctor` and the installer print one `[--] xo-cowork optional; not
installed` line with that command in it, and a machine without it is still
healthy: a skill you deliberately declined is not something to fix. Once it
IS installed, `xo doctor` grows a `cowork` section reporting the dispatcher,
the task and the scratch repo.

**Beta.** The bridge has been exercised on one machine; the paths are no
longer hardcoded to it, but the second-machine path is still young. DESIGN.md
("Non-goals" and "The Cowork dispatcher") has what it grants and how it
works.
